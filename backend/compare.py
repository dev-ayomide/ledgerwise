"""Compare the rule-based investigator with Claude on the same blinded scenarios.

    python -m backend.compare --rules-only          # free, no API calls
    python -m backend.compare --limit 3             # small paid pilot
    python -m backend.compare --max-usd 10          # all scenarios
    python -m backend.compare --no-skill            # the same without the Skill

Claude runs cost money. `--max-usd` stops new calls once the cap is reached.
Two leaks in the original eval are closed here: references named after their
fault (see backend/gateway/blind.py) and questions that hint at the answer.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import statistics
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from backend.agent.claude_investigator import DEFAULT_MODEL, PRICES, BudgetExceeded, ClaudeInvestigator, Spend
from backend.agent.investigator import Investigator
from backend.eval import ROOT, _load_ground_truth, _score_scenario
from backend.gateway.blind import blinded_gateway
from backend.settings import load_dotenv
from data.generate import generate

OUT = ROOT / "eval" / "results" / "compare"


def neutral_question(business_date: str) -> str:
    return f"Does the settlement for value date {business_date} reconcile? If not, what explains the difference?"


def run_one(scenario: dict[str, Any], investigator: Any) -> dict[str, Any]:
    """Score one scenario. A run without an accepted report scores 0, not a lucky pass."""
    blinded = {**scenario, "question": neutral_question(scenario["business_date"])}
    started = time.perf_counter()
    try:
        row = _score_scenario(blinded, investigator)
    except BudgetExceeded:
        return {"scenario_id": scenario["id"], "status": "not_run"}
    except Exception as error:  # API or network failure: reported, never scored
        return {"scenario_id": scenario["id"], "status": "error", "error": f"{type(error).__name__}: {error}"[:400]}
    row["status"] = "scored"
    row["seconds"] = round(time.perf_counter() - started, 2)
    row["queries"] = investigator.last_run.query_count
    stats = getattr(investigator, "last_stats", None)
    if stats is not None:
        row["claude"] = stats.as_dict()
        if stats.outcome != "submitted":
            row["score"] = 0
        result = investigator.last_investigation
        row["causes"] = [c.model_dump(exclude={"evidence_rows"}) for c in result.root_causes]
        row["ruled_out"] = result.dropped
        row["sql"] = [{"id": e["id"], "purpose": e["purpose"], "sql": e["sql"]} for e in investigator.last_run.evidence.values()]
    return row


def summarise(rows: list[dict[str, Any]]) -> dict[str, Any]:
    scored = [r for r in rows if r["status"] == "scored"]
    held_out = [r for r in scored if r["held_out"]]
    claude = [r["claude"] for r in scored if "claude" in r]
    return {
        "attempted": len(rows),
        "scored": len(scored),
        "not_run": sum(r["status"] == "not_run" for r in rows),
        "errors": sum(r["status"] == "error" for r in rows),
        "fully_correct": sum(r["score"] == 100 for r in scored),
        "score": sum(r["score"] for r in scored),
        "max_score": 100 * len(scored),
        "held_out_fully_correct": f"{sum(r['score'] == 100 for r in held_out)}/{len(held_out)}",
        "median_seconds": round(statistics.median(r["seconds"] for r in scored), 2) if scored else None,
        "median_queries": statistics.median(r["queries"] for r in scored) if scored else None,
        "usd": round(sum(c["usd"] for c in claude), 4),
        "usd_per_investigation": round(sum(c["usd"] for c in claude) / len(claude), 4) if claude else 0.0,
        "output_tokens": sum(c["output_tokens"] for c in claude),
        "cache_read_tokens": sum(c["cache_read_tokens"] for c in claude),
        "served_by": sorted({m for c in claude for m in c["served_by"]}),
    }


def run_rules(scenarios: list[dict[str, Any]], data_dir: Path) -> list[dict[str, Any]]:
    gateway = blinded_gateway(data_dir)
    try:
        investigator = Investigator(gateway)
        return [run_one(scenario, investigator) for scenario in scenarios]
    finally:
        gateway.close()


def run_claude(
    scenarios: list[dict[str, Any]], data_dir: Path, *, runs: int, workers: int, **options: Any
) -> list[dict[str, Any]]:
    jobs = [(run, scenario) for run in range(1, runs + 1) for scenario in scenarios]
    # One gateway per job, opened here: DuckDB connections are not shared between threads.
    gateways = [blinded_gateway(data_dir) for _ in jobs]

    def work(index: int) -> dict[str, Any]:
        run, scenario = jobs[index]
        row = run_one(scenario, ClaudeInvestigator(gateways[index], **options))
        row["run"] = run
        print(f"  run {run} {scenario['id']}: {row.get('score', row['status'])}", flush=True)
        return row

    try:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            return list(pool.map(work, range(len(jobs))))
    finally:
        for gateway in gateways:
            gateway.close()


def to_markdown(payload: dict[str, Any]) -> str:
    lines = [
        f"# Comparison run {payload['run_at']}",
        "",
        "Blinded references, neutral questions, local DuckDB gateway, synthetic data.",
        "",
        "| Investigator | Fully correct | Score | Held out | Median time | Median queries | Cost per investigation |",
        "|---|---|---|---|---|---|---|",
    ]
    for name, side in payload["investigators"].items():
        s = side["summary"]
        lines.append(
            f"| {name} | {s['fully_correct']}/{s['scored']} | {s['score']}/{s['max_score']} | "
            f"{s['held_out_fully_correct']} | {s['median_seconds']} s | {s['median_queries']} | "
            f"${s['usd_per_investigation']:.4f} |"
        )
    for name, side in payload["investigators"].items():
        s = side["summary"]
        if s["not_run"] or s["errors"]:
            lines += ["", f"{name}: {s['not_run']} not run (spending cap), {s['errors']} API errors. Neither is scored."]
        misses = [r for r in side["results"] if r["status"] == "scored" and r["score"] < 100]
        if misses:
            lines += ["", f"## Where {name} was wrong", "", "| Scenario | Score | Expected | Found | Unexplained (expected) |", "|---|---|---|---|---|"]
            for r in misses:
                outcome = r.get("claude", {}).get("outcome", "submitted")
                found = ", ".join(r["found_codes"]) or "none"
                if outcome != "submitted":
                    found = f"no valid report ({outcome})"
                lines.append(
                    f"| {r['scenario_id']} | {r['score']} | {', '.join(r['expected_codes']) or 'none'} | {found} | "
                    f"{r['unexplained_kobo']} ({r['expected_unexplained_kobo']}) |"
                )
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--rules-only", action="store_true")
    parser.add_argument("--model", choices=list(PRICES), default=DEFAULT_MODEL)
    parser.add_argument("--effort", choices=["low", "medium", "high", "xhigh", "max"], default="high")
    parser.add_argument("--no-skill", action="store_true")
    parser.add_argument("--limit", type=int, help="only the first N scenarios")
    parser.add_argument("--scenario", action="append", help="scenario id, repeatable")
    parser.add_argument("--runs", type=int, default=1)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--max-usd", type=float, default=2.0)
    args = parser.parse_args()
    load_dotenv()

    scenarios = _load_ground_truth()
    if args.scenario:
        scenarios = [s for s in scenarios if s["id"] in args.scenario]
    scenarios = scenarios[: args.limit]
    if not scenarios:
        parser.error("no scenario matches")

    sides: dict[str, list[dict[str, Any]]] = {}
    with tempfile.TemporaryDirectory() as tmp:
        data_dir = Path(tmp) / "sources"
        generate(data_dir)
        sides["rules"] = run_rules(scenarios, data_dir)
        if not args.rules_only:
            label = f"{args.model} ({args.effort}{', no Skill' if args.no_skill else ''})"
            sides[label] = run_claude(
                scenarios, data_dir, runs=args.runs, workers=args.workers,
                model=args.model, effort=args.effort, skill=not args.no_skill, spend=Spend(args.max_usd),
            )

    now = dt.datetime.now(dt.timezone.utc)
    payload = {
        "run_at": now.isoformat(timespec="seconds"),
        "options": vars(args),
        "investigators": {name: {"summary": summarise(rows), "results": rows} for name, rows in sides.items()},
    }
    report = to_markdown(payload)
    print(report)
    if not args.rules_only:
        OUT.mkdir(parents=True, exist_ok=True)
        stem = OUT / now.strftime("%Y%m%dT%H%M%SZ")
        stem.with_suffix(".json").write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
        stem.with_suffix(".md").write_text(report, encoding="utf-8")
        print(f"Saved {stem.relative_to(ROOT)}.json and .md")


if __name__ == "__main__":
    main()
