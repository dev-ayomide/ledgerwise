"""Claude as the investigator: it chooses the queries, code keeps the books.

The rule-based `Investigator` runs a fixed list of queries. Here Claude decides
what to look at, through two tools:

- `run_sql`: one read-only query. It goes through the same SQL guard and
  gateway as every other query and is stored as evidence.
- `submit_report`: the conclusion. Claude names a cause, the evidence row set
  and the column that holds the money. Code adds that column up. Claude cannot
  state an amount, so it cannot get one wrong by writing it down.

A report is rejected, with the reasons, when it cites evidence that does not
exist, has no separate disproof query, explains more than the gap, or contains
a figure that is not in the evidence.
"""

from __future__ import annotations

import json
import re
import threading
import time
from collections.abc import Iterator
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from typing import Any

from backend.agent import queries
from backend.agent.events import Event
from backend.agent.investigator import CHECKS, _confidence, _Run, build_report, propose_actions
from backend.agent.models import Investigation, RootCause
from backend.agent.narrative import summarize
from backend.gateway.local import GatewayError
from backend.gateway.zetaris import ZetarisError
from backend.guard.sql_guard import MAX_LIMIT, SqlGuardError
from backend.settings import ROOT

SKILL_PATH = ROOT / "skills" / "settlement-investigation" / "SKILL.md"
DEFAULT_MODEL = "claude-opus-5-5"
MAX_TURNS = 24
MAX_SQL = 18
MAX_REJECTIONS = 3
ROWS_SHOWN = 50

# USD per million tokens: input, cache write (5 min), cache read, output.
PRICES = {
    "claude-opus-5-5": (4.00, 5.00, 0.20, 20.00),
    "claude-sonnet-5-5": (2.00, 2.50, 0.10, 10.00),
}

PROMPT_PATH = ROOT / "backend" / "prompts" / "investigator_v1.txt"
SYSTEM = PROMPT_PATH.read_text(encoding="utf-8").strip()

TOOLS: list[dict[str, Any]] = [
    {
        "name": "run_sql",
        "description": (
            "Run one read-only SELECT (CTEs allowed) and store the result as evidence. Returns an "
            f"evidence id, the row count and up to {ROWS_SHOWN} rows. Tables must be schema-qualified. "
            f"Results are capped at {MAX_LIMIT} rows. You have {MAX_SQL} calls per investigation."
        ),
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": {
                "purpose": {"type": "string", "description": "What this query is meant to show, for the analyst."},
                "sql": {"type": "string"},
            },
            "required": ["purpose", "sql"],
            "additionalProperties": False,
        },
    },
    {
        "name": "submit_report",
        "description": (
            "Finish the investigation. Use empty lists when there is no cause or nothing was ruled out. "
            "If the report is rejected, fix the listed problems and submit again."
        ),
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": {
                "causes": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "code": {"type": "string", "enum": list(CHECKS)},
                            "evidence_id": {
                                "type": "string",
                                "description": "Evidence whose rows are exactly the items this cause covers.",
                            },
                            "amount_column": {
                                "type": "string",
                                "description": "Integer kobo column in that evidence holding each row's share of the gap.",
                            },
                            "check_evidence_id": {
                                "type": "string",
                                "description": "Evidence from the separate query that tried to disprove this cause.",
                            },
                            "summary": {"type": "string", "description": "What happened, in plain words, without amounts."},
                            "check_note": {"type": "string", "description": "Why the disproof attempt failed."},
                        },
                        "required": [
                            "code", "evidence_id", "amount_column", "check_evidence_id", "summary", "check_note",
                        ],
                        "additionalProperties": False,
                    },
                },
                "ruled_out": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "code": {"type": "string", "enum": list(CHECKS)},
                            "reason": {"type": "string"},
                        },
                        "required": ["code", "reason"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["causes", "ruled_out"],
            "additionalProperties": False,
        },
    },
]


class BudgetExceeded(RuntimeError):
    """The spending cap was reached before this call."""


class Spend:
    """Dollar total shared by parallel investigations. Checked before each call."""

    def __init__(self, max_usd: float | None = None) -> None:
        self.max_usd = max_usd
        self.usd = 0.0
        self._lock = threading.Lock()

    def check(self) -> None:
        if self.max_usd is not None and self.usd >= self.max_usd:
            raise BudgetExceeded(f"Spending cap of ${self.max_usd:.2f} reached.")

    def add(self, usd: float) -> None:
        with self._lock:
            self.usd += usd


@dataclass
class RunStats:
    """What one investigation cost and how it ended."""

    model: str
    effort: str
    skill: bool
    outcome: str = "running"  # submitted | no_report | rejected | refusal | max_tokens | turn_limit
    turns: int = 0
    rejections: int = 0
    sql_errors: int = 0
    input_tokens: int = 0
    cache_write_tokens: int = 0
    cache_read_tokens: int = 0
    output_tokens: int = 0
    usd: float = 0.0
    served_by: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def load_skill() -> str:
    """The Skill body. The front matter is for runtimes that discover Skills."""
    return SKILL_PATH.read_text(encoding="utf-8").split("---", 2)[2].strip()


class ClaudeInvestigator:
    """Same interface as `Investigator`: `stream()` for the UI, `investigate()` for tests and the eval."""

    def __init__(
        self,
        gateway: Any,
        *,
        client: Any = None,
        model: str = DEFAULT_MODEL,
        effort: str = "high",
        skill: bool = True,
        spend: Spend | None = None,
    ) -> None:
        if model not in PRICES:
            raise ValueError(f"No price on record for {model}. Known: {', '.join(PRICES)}")
        if client is None:
            import anthropic

            client = anthropic.Anthropic()
        self.gateway = gateway
        self.client = client
        self.model = model
        self.effort = effort
        self.skill = skill
        self.spend = spend or Spend()
        self.system = f"{SYSTEM}\n\n{load_skill()}" if skill else SYSTEM
        self.last_run: _Run | None = None
        self.last_investigation: Investigation | None = None
        self.last_stats: RunStats | None = None

    def investigate(self, question: str, business_date: str) -> Investigation:
        for _ in self.stream(question, business_date):
            pass
        assert self.last_investigation is not None
        return self.last_investigation

    def stream(self, question: str, business_date: str) -> Iterator[Event]:
        started = time.perf_counter()
        run = _Run(gateway=self.gateway)
        stats = RunStats(self.model, self.effort, self.skill)
        full_rows: dict[str, list[dict[str, Any]]] = {}
        self.last_run, self.last_stats, self.last_investigation = run, stats, None
        yield run.event("investigation_started", question=question, business_date=business_date)

        # The gap is a definition, not a finding, so code computes it.
        headline, headline_id, events = run.run_query(
            "Headline numbers: expected processor net vs bank lines for the value date",
            queries.headline_gap(business_date),
        )
        full_rows[headline_id] = headline.rows
        yield from events
        numbers = {key: int(value) for key, value in headline.rows[0].items()}
        gap_kobo = numbers["gap_kobo"]

        messages: list[dict[str, Any]] = [
            {
                "role": "user",
                "content": (
                    f"Question: {question}\nValue date: {business_date}\n"
                    f"Headline numbers ({headline_id}): {json.dumps(numbers)}"
                ),
            }
        ]
        causes: list[RootCause] = []
        dropped: list[dict[str, Any]] = []
        sql_calls = 0
        reminded = False

        while stats.outcome == "running":
            if stats.turns >= MAX_TURNS:
                stats.outcome = "turn_limit"
                break
            response = self._call(messages, stats)
            if response.stop_reason in {"refusal", "max_tokens"}:
                stats.outcome = response.stop_reason
                break
            # Thinking blocks must go back unchanged, so the whole content is appended.
            messages.append({"role": "assistant", "content": response.content})
            calls = [block for block in response.content if block.type == "tool_use"]
            if not calls:
                if reminded:
                    stats.outcome = "no_report"
                    break
                reminded = True
                messages.append({"role": "user", "content": "Call submit_report to record your conclusion."})
                continue

            results: list[dict[str, Any]] = []
            for call in calls:
                error = False
                if call.name == "run_sql":
                    sql_calls += 1
                    if sql_calls > MAX_SQL:
                        text, error = "Query budget used up. Submit the report with the evidence you have.", True
                    else:
                        try:
                            result, evidence_id, events = run.run_query(call.input["purpose"], call.input["sql"])
                        except (SqlGuardError, GatewayError, ZetarisError) as problem:
                            stats.sql_errors += 1
                            text, error = f"Query failed: {str(problem)[:600]}", True
                        else:
                            full_rows[evidence_id] = result.rows
                            yield from events
                            text = _rows_for_model(evidence_id, result.rows)
                elif call.name == "submit_report" and stats.outcome == "running":
                    problems, causes, dropped = _read_report(call.input, full_rows, run.evidence, gap_kobo)
                    if not problems:
                        stats.outcome, text = "submitted", "Accepted."
                    else:
                        stats.rejections += 1
                        text, error = "Report rejected:\n- " + "\n- ".join(problems), True
                        if stats.rejections >= MAX_REJECTIONS:
                            stats.outcome = "rejected"
                else:
                    text, error = "Not available.", True
                results.append(
                    {"type": "tool_result", "tool_use_id": call.id, "content": text, "is_error": error}
                )
            messages.append({"role": "user", "content": results})

        if stats.outcome != "submitted":
            causes, dropped = [], []
        for cause in causes:
            label = CHECKS[cause.code].label
            yield run.event("finding", text=cause.summary, evidence_ids=cause.evidence_ids[:1])
            yield run.event(
                "hypothesis", code=cause.code, label=label,
                amount_kobo=cause.amount_kobo, evidence_ids=cause.evidence_ids[:1],
            )
            check_id = cause.evidence_ids[1]
            yield run.event(
                "falsification_attempt", code=cause.code, approach=run.evidence[check_id]["purpose"]
            )
            yield run.event(
                "falsification_result", code=cause.code, survived=True,
                note=cause.falsification_note, evidence_ids=[check_id],
            )

        explained, unexplained = _reconcile(causes, gap_kobo)
        for cause in causes:
            cause.confidence = _confidence(cause, unexplained)
        yield run.event(
            "math_summary",
            gap_kobo=gap_kobo,
            explained_kobo=explained,
            unexplained_kobo=unexplained,
            by_cause=[{"code": c.code, "amount_kobo": c.amount_kobo} for c in causes],
            note="Computed in code from query results. The model never does this arithmetic.",
        )
        investigation = Investigation(
            question=question,
            business_date=business_date,
            gap_kobo=gap_kobo,
            expected_kobo=numbers["expected_kobo"],
            actual_kobo=numbers["actual_kobo"],
            root_causes=causes,
            unexplained_kobo=unexplained,
            engine=headline.engine,
            duration_ms=int((time.perf_counter() - started) * 1000),
            dropped=dropped,
            query_count=run.query_count,
        )
        self.last_investigation = investigation
        if stats.outcome != "submitted":
            yield run.event("error", message=f"Claude did not finish with a valid report ({stats.outcome}).")
            return
        report = build_report(investigation, run.evidence)
        report["narrative"] = summarize(report, None)
        report["investigator"] = stats.as_dict()
        yield run.event("report", **report)
        yield run.event("actions_proposed", actions=propose_actions(investigation))
        yield run.event(
            "investigation_finished",
            duration_ms=investigation.duration_ms,
            query_count=run.query_count,
            engine=investigation.engine,
        )

    def _call(self, messages: list[dict[str, Any]], stats: RunStats) -> Any:
        self.spend.check()
        response = self.client.beta.messages.create(
            model=self.model,
            max_tokens=16000,
            system=self.system,
            tools=TOOLS,
            messages=messages,
            thinking={"type": "adaptive"},
            output_config={"effort": self.effort},
            cache_control={"type": "ephemeral"},
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        )
        usage = response.usage
        written = usage.cache_creation_input_tokens or 0
        read = usage.cache_read_input_tokens or 0
        prices = PRICES.get(response.model, PRICES[self.model])
        usd = sum(
            tokens * price
            for tokens, price in zip((usage.input_tokens, written, read, usage.output_tokens), prices)
        ) / 1_000_000
        self.spend.add(usd)
        stats.turns += 1
        stats.input_tokens += usage.input_tokens
        stats.cache_write_tokens += written
        stats.cache_read_tokens += read
        stats.output_tokens += usage.output_tokens
        stats.usd += usd
        if response.model not in stats.served_by:
            stats.served_by.append(response.model)
        return response


def _rows_for_model(evidence_id: str, rows: list[dict[str, Any]]) -> str:
    shown = rows[:ROWS_SHOWN]
    head = f"{evidence_id}: {len(rows)} row(s)"
    if len(rows) > len(shown):
        head += f", first {len(shown)} shown"
    if len(rows) >= MAX_LIMIT:
        head += f". Cut off at {MAX_LIMIT}, so do not use it for an amount"
    return head + "\n" + "\n".join(json.dumps(row, default=str) for row in shown)


def _as_kobo(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = Decimal(str(value))
    except ArithmeticError:
        return None
    return int(number) if number == number.to_integral_value() else None


# A figure standing on its own. Digits inside references, ids and dates do not count.
_FIGURE = re.compile(r"(?<![\w/.:-])\d[\d,]*(?:\.\d+)?(?![\w/:-])")


def _unsupported_figures(text: str, allowed: set[int]) -> list[str]:
    found = []
    for match in _FIGURE.findall(text):
        value = Decimal(match.replace(",", "").rstrip("."))
        if value >= 10_000 and value not in allowed:
            found.append(match)
    return found


def _read_report(
    data: dict[str, Any],
    full_rows: dict[str, list[dict[str, Any]]],
    evidence: dict[str, dict[str, Any]],
    gap_kobo: int,
) -> tuple[list[str], list[RootCause], list[dict[str, Any]]]:
    """Check a submitted report and compute its amounts. Returns (problems, causes, dropped)."""
    problems: list[str] = []
    causes: list[RootCause] = []
    for item in data["causes"]:
        code, evidence_id, check_id = item["code"], item["evidence_id"], item["check_evidence_id"]
        if any(cause.code == code for cause in causes):
            problems.append(f"{code}: listed twice. Use one entry with one evidence set.")
            continue
        missing = [e for e in (evidence_id, check_id) if e not in full_rows]
        if missing:
            problems.append(f"{code}: no such evidence {', '.join(missing)}.")
            continue
        if evidence_id == check_id:
            problems.append(f"{code}: the disproof check must be a different query from the finding.")
        rows = full_rows[evidence_id]
        column = item["amount_column"]
        if not rows:
            problems.append(f"{code}: {evidence_id} has no rows.")
            continue
        if len(rows) >= MAX_LIMIT:
            problems.append(f"{code}: {evidence_id} was cut off at {MAX_LIMIT} rows.")
            continue
        if column not in rows[0]:
            problems.append(f"{code}: {evidence_id} has no column {column}. It has {', '.join(rows[0])}.")
            continue
        amounts = [_as_kobo(row[column]) for row in rows]
        if None in amounts:
            problems.append(f"{code}: {column} is not whole kobo in every row.")
            continue
        if min(amounts) < 0 < max(amounts):
            problems.append(f"{code}: {column} mixes positive and negative rows.")
            continue
        total = abs(sum(amounts))
        if total == 0:
            problems.append(f"{code}: {column} adds up to zero.")
            continue
        allowed = {total, abs(gap_kobo)} | {
            abs(number)
            for source in (evidence_id, check_id)
            for row in full_rows[source]
            for value in row.values()
            if (number := _as_kobo(value)) is not None
        }
        for figure in _unsupported_figures(f"{item['summary']} {item['check_note']}", allowed):
            problems.append(f"{code}: the figure {figure} is not in the cited evidence. Leave amounts out.")
        causes.append(
            RootCause(
                code=code,
                amount_kobo=total,
                summary=item["summary"],
                evidence_rows=rows,
                sql_used=evidence[evidence_id]["sql"],
                evidence_ids=[evidence_id, check_id],
                survived_falsification=True,
                falsification_note=item["check_note"],
            )
        )
    explained = sum(cause.amount_kobo for cause in causes)
    if gap_kobo != 0 and explained > abs(gap_kobo):
        problems.append(
            f"The causes add up to {explained} kobo, more than the gap of {abs(gap_kobo)}. "
            "Something is counted twice or does not belong."
        )
    dropped = [{"code": r["code"], "amount_kobo": 0, "note": r["reason"]} for r in data["ruled_out"]]
    return problems, causes, dropped


def _reconcile(causes: list[RootCause], gap_kobo: int) -> tuple[int, int]:
    """(explained, unexplained). A header difference is found but not explained by the data."""
    header = sum(c.amount_kobo for c in causes if c.code == "header_discrepancy") if gap_kobo == 0 else 0
    explained = sum(c.amount_kobo for c in causes) - header
    return explained, abs(gap_kobo) - explained + header
