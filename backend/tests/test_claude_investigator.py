"""The Claude investigator with a scripted client. No network, no API key, no cost."""

from __future__ import annotations

import re
import threading
from types import SimpleNamespace as NS

import pytest

from backend.agent import queries
from backend.agent.claude_investigator import (
    MAX_REJECTIONS, TOOLS, BudgetExceeded, ClaudeInvestigator, Spend, _unsupported_figures,
)
from backend.agent.investigator import Investigator
from backend.compare import neutral_question, run_one, summarise
from backend.eval import _load_ground_truth
from backend.gateway.blind import blinded_gateway
from backend.gateway.local import GatewayError, LocalDuckDBGateway
from data.generate import generate

DAY = "2026-10-21"


@pytest.fixture(scope="module")
def data_dir(tmp_path_factory):
    path = tmp_path_factory.mktemp("claude") / "sources"
    generate(path)
    return path


@pytest.fixture()
def gateway(data_dir):
    gw = blinded_gateway(data_dir)
    yield gw
    gw.close()


def sql(text, purpose="look"):
    return ("run_sql", {"purpose": purpose, "sql": text})


def cause(code, evidence, column, check, summary="What happened.", note="It held."):
    return {
        "code": code, "evidence_id": evidence, "amount_column": column,
        "check_evidence_id": check, "summary": summary, "check_note": note,
    }


def report(*causes, ruled_out=()):
    return ("submit_report", {"causes": list(causes), "ruled_out": list(ruled_out)})


class FakeClient:
    """Plays back turns. A turn is a list of tool calls, a string, or a stop reason in <brackets>."""

    def __init__(self, *turns, model="claude-opus-5-5"):
        self.turns, self.model, self.requests = list(turns), model, []
        self.beta = NS(messages=NS(create=self._create))

    def _create(self, **request):
        self.requests.append({**request, "messages": list(request["messages"])})
        turn = self.turns.pop(0)
        stop, content = "end_turn", []
        if isinstance(turn, str):
            if turn.startswith("<"):
                stop = turn.strip("<>")
            content = [NS(type="text", text=turn)]
        else:
            stop = "tool_use"
            content = [
                NS(type="tool_use", id=f"t{len(self.requests)}_{i}", name=name, input=data)
                for i, (name, data) in enumerate(turn)
            ]
        usage = NS(input_tokens=1000, cache_creation_input_tokens=2000, cache_read_input_tokens=10_000, output_tokens=500)
        return NS(content=content, stop_reason=stop, usage=usage, model=self.model)

    def last_results(self):
        return self.requests[-1]["messages"][-1]["content"]


PARTIAL = [sql(queries.partial_settlements(DAY)), sql(queries.falsify_partial([180_000_000]))]


def test_full_investigation_matches_ground_truth(gateway):
    found = [
        sql(queries.partial_settlements(DAY)), sql(queries.cutoff_violations(DAY)),
        sql(queries.duplicate_webhooks(DAY)), sql(queries.fee_mismatches(DAY)),
    ]
    checks = [sql("SELECT COUNT(*) AS n FROM events.webhook_events")]
    client = FakeClient(found, checks, [report(
        cause("partial_settlement", "E2", "gap_kobo", "E6"),
        cause("cutoff_timezone", "E3", "net_kobo", "E6"),
        cause("duplicate_webhook", "E4", "gap_kobo", "E6"),
        cause("fee_mismatch", "E5", "gap_kobo", "E6"),
    )])
    inv = ClaudeInvestigator(gateway, client=client)
    events = list(inv.stream("q", DAY))
    result = inv.last_investigation
    assert {c.code: c.amount_kobo for c in result.root_causes} == {
        "partial_settlement": 180_000_000, "cutoff_timezone": 150_000_000,
        "duplicate_webhook": 70_000_000, "fee_mismatch": 20_000_000,
    }
    assert result.unexplained_kobo == 0
    assert inv.last_stats.outcome == "submitted"
    assert [e.seq for e in events] == sorted(e.seq for e in events)
    assert events[-1].type == "investigation_finished"
    assert client.requests[0]["messages"][0]["content"].startswith("Question: q")


def test_unexplained_money_is_kept(gateway):
    client = FakeClient(PARTIAL, [report(cause("partial_settlement", "E2", "gap_kobo", "E3"))])
    result = ClaudeInvestigator(gateway, client=client).investigate("q", DAY)
    assert result.unexplained_kobo == 240_000_000
    assert result.root_causes[0].confidence == "medium"


def test_write_is_blocked_and_reported_back(gateway):
    client = FakeClient([sql("DELETE FROM processor.transactions")], [report()])
    inv = ClaudeInvestigator(gateway, client=client)
    inv.investigate("q", DAY)
    blocked = client.last_results()[0]
    assert blocked["is_error"] and "SELECT" in blocked["content"]
    assert inv.last_stats.sql_errors == 1
    assert gateway.query("SELECT COUNT(*) AS n FROM processor.transactions").rows[0]["n"] > 0


@pytest.mark.parametrize(
    ("bad", "reason"),
    [
        (cause("partial_settlement", "E9", "gap_kobo", "E3"), "no such evidence E9"),
        (cause("partial_settlement", "E2", "gap_kobo", "E2"), "different query"),
        (cause("partial_settlement", "E2", "nope", "E3"), "no column nope"),
        (cause("partial_settlement", "E2", "matched_reference", "E3"), "not whole kobo"),
        (cause("partial_settlement", "E1", "expected_kobo", "E3"), "more than the gap"),
        (cause("partial_settlement", "E2", "gap_kobo", "E3", summary="Lost 999,999,999 kobo."), "999,999,999"),
    ],
)
def test_bad_report_is_rejected_then_fixed(gateway, bad, reason):
    good = cause("partial_settlement", "E2", "gap_kobo", "E3")
    client = FakeClient(PARTIAL, [report(bad)], [report(good)])
    inv = ClaudeInvestigator(gateway, client=client)
    result = inv.investigate("q", DAY)
    assert reason in client.last_results()[0]["content"]
    assert inv.last_stats.rejections == 1
    assert [c.amount_kobo for c in result.root_causes] == [180_000_000]


def test_failed_runs_never_score(gateway):
    red_herring = next(s for s in _load_ground_truth() if s["id"] == "red-herring-2026-10-20")
    bad = [report(cause("fee_mismatch", "E9", "x", "E8"))]
    for outcome, turns in {
        "refusal": ["<refusal>"],
        "max_tokens": ["<max_tokens>"],
        "no_report": ["I think it is fine.", "Really."],
        "rejected": [bad] * MAX_REJECTIONS,
    }.items():
        row = run_one(red_herring, ClaudeInvestigator(gateway, client=FakeClient(*turns)))
        assert (row["claude"]["outcome"], row["score"]) == (outcome, 0)


def test_spend_is_counted_and_capped(gateway):
    spend = Spend(max_usd=0.02)
    client = FakeClient(PARTIAL, PARTIAL, PARTIAL)
    inv = ClaudeInvestigator(gateway, client=client, spend=spend)
    with pytest.raises(BudgetExceeded):
        inv.investigate("q", DAY)
    # 1000 x $4 + 2000 x $5 + 10000 x $0.20 + 500 x $20, per million
    assert inv.last_stats.usd == pytest.approx(0.026)
    assert len(client.requests) == 1
    row = run_one(_load_ground_truth()[0], ClaudeInvestigator(gateway, client=client, spend=spend))
    assert row == {"scenario_id": _load_ground_truth()[0]["id"], "status": "not_run"}
    assert summarise([row])["scored"] == 0


def test_request_shape_and_skill_switch(gateway):
    for skill in (True, False):
        client = FakeClient([report()])
        ClaudeInvestigator(gateway, client=client, skill=skill).investigate("q", DAY)
        request = client.requests[0]
        assert ("Try to disprove each cause" in request["system"]) is skill
        assert request["cache_control"] == {"type": "ephemeral"}
        assert "tool_choice" not in request  # forcing a tool is a 400 on this model
    assert all(tool["strict"] for tool in TOOLS)


def test_blinding_hides_fault_names_and_changes_no_answer(data_dir, gateway):
    leak = re.compile(r"LW-\d{8}-(?!\d{4}\b)|_inject", re.IGNORECASE)
    for table, column in [
        ("processor.transactions", "reference"), ("bank.settlement_lines", "matched_reference"),
        ("bank.settlement_lines", "narration"), ("events.webhook_events", "transaction_reference"),
        ("support.tickets", "transaction_reference"), ("support.tickets", "body"), ("support.tickets", "id"),
    ]:
        values = [str(r[column]) for r in gateway.query(f"SELECT DISTINCT {column} FROM {table}").rows]
        assert values and not [v for v in values if leak.search(v)]
    raw = LocalDuckDBGateway(data_dir)
    try:
        for scenario in _load_ground_truth():
            before = Investigator(raw).investigate("q", scenario["business_date"])
            after = Investigator(gateway).investigate("q", scenario["business_date"])
            assert [(c.code, c.amount_kobo) for c in before.root_causes] == [(c.code, c.amount_kobo) for c in after.root_causes]
            assert before.unexplained_kobo == after.unexplained_kobo
    finally:
        raw.close()


def test_neutral_question_carries_no_hint():
    text = neutral_question(DAY).lower()
    assert not [w for w in ("short", "pending", "missing", "never", "header", "fee", "reversal") if w in text]


def test_figures_ignore_references_and_dates():
    text = "LW-20261021-0004 settled 2026-10-22 at 20:00, 3 lines, 100 basis points, 45000000 kobo."
    assert _unsupported_figures(text, set()) == ["45000000"]
    assert _unsupported_figures(text, {45_000_000}) == []


def test_runaway_query_stops_off_the_main_thread(data_dir):
    gw = LocalDuckDBGateway(data_dir, timeout_seconds=1)
    caught = []

    def work():
        try:
            gw.query(
                "SELECT COUNT(*) AS n FROM processor.ledger_entries a, processor.ledger_entries b, "
                "processor.ledger_entries c, processor.ledger_entries d WHERE a.amount_kobo + b.amount_kobo "
                "+ c.amount_kobo > d.amount_kobo"
            )
        except GatewayError as error:
            caught.append(error)

    thread = threading.Thread(target=work)
    thread.start()
    thread.join(timeout=20)
    gw.close()
    assert caught


def test_app_defaults_to_rules(gateway, monkeypatch):
    from backend.app.main import build_investigator

    monkeypatch.delenv("LEDGERWISE_INVESTIGATOR", raising=False)
    assert isinstance(build_investigator(gateway), Investigator)
    monkeypatch.setenv("LEDGERWISE_INVESTIGATOR", "gpt")
    with pytest.raises(ValueError):
        build_investigator(gateway)
