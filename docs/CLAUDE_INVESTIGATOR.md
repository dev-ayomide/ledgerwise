# Claude as the investigator

Status, 19 December 2026: working live, measured once on all 21 scenarios.

## Results, 19 December 2026

Blinded references, neutral questions, local DuckDB gateway, one run per scenario. Raw output: [`eval/results/compare/20261219T072123Z.json`](../eval/results/compare/20261219T072123Z.json).

| Investigator | Fully correct | Held out | Median time | Cost per investigation |
|---|---|---|---|---|
| Rules | 21/21 | 5/5 | 0.01 s | $0 |
| `claude-opus-5-5`, effort high, with the Skill | 21/21 | 5/5 | 30.8 s | $0.13 |

Total cost $2.69. The report checks sent back two drafts, which Claude then corrected. One query failed and was rewritten. Amounts, causes and unexplained remainders were recomputed from the raw output and match the ground truth.

**What this shows.** Claude reaches the same answers as hand-written rules without being told which queries to run, and leaves money unexplained when the data does not explain it.

**What it does not show.** That Claude is better. On these six known causes the rules are equally accurate, far faster and free, so they are the right tool. Both sides are at the ceiling, so this eval can no longer tell good from better. The useful next test is faults the rules do not cover, such as duplicate bank lines, reversals and rounding.

An earlier three-scenario pilot also scored 300/300 ($0.39): [`20261219T071033Z.json`](../eval/results/compare/20261219T071033Z.json).

## What changes

| | Rules (default) | Claude |
|---|---|---|
| Who picks the queries | A fixed list in code | Claude, through `run_sql` |
| Who checks the SQL | The SQL guard | The same SQL guard |
| Who computes amounts | Code | Code |
| What happens to money nobody can explain | Reported as unexplained | Reported as unexplained |

Claude has two tools. `run_sql` runs one guarded, read-only query and stores it as evidence. `submit_report` names each cause, the evidence rows and the column that holds the money. Code adds up the column.

A report goes back with reasons if it cites evidence that does not exist, has no separate disproof query, explains more than the gap, or contains a figure that is not in the evidence. After three rejections the run counts as failed.

The method is an Agent Skill in [`skills/settlement-investigation`](../skills/settlement-investigation/SKILL.md). The app loads its text into the system prompt. `--no-skill` runs without it, to measure whether it helps.

## Making the comparison fair

The original eval was written for rules that never read names or questions. A model does, and two things would have given it the answer:

1. **Payment references named the fault**: `LW-20261014-DUP`, `LW-20261016-FEE-00`. `backend/gateway/blind.py` replaces every reference and row id, consistently, in all tables.
2. **Questions hinted at the cause**: "a payment our ledger still shows as pending". Every scenario now gets the same neutral question.

The rules score 2100/2100 on the blinded data too, so blinding did not change any answer.

Runs that end without an accepted report score 0. Without that, a refusal would pass the "nothing is wrong" scenarios. API errors and runs stopped by the spending cap are listed separately and not scored.

## Run it

```bash
.venv/bin/pip install -e ".[claude]"
.venv/bin/python -m backend.compare --rules-only        # free
.venv/bin/python -m backend.compare --limit 3           # paid pilot, stops at $2 by default
.venv/bin/python -m backend.compare --max-usd 10        # all 21 scenarios
.venv/bin/python -m backend.compare --max-usd 10 --no-skill
```

Sign in with `ant auth login`, or put `ANTHROPIC_API_KEY` in `.env.local`. The cap is checked before each call, so calls already in flight can take the total slightly over it. Costs use list prices recorded in the code.

## Limits

- The gap itself is computed by code and given to Claude, so "gap correct" is not evidence of skill.
- The prompt names the six causes and the bank's cutoff time. Claude is choosing among known causes, not discovering new kinds.
- Data is synthetic and comes from the same author as the Skill.
- The five held-out scenarios must not be used to tune the prompt or the Skill.
- If a request is declined by a safety classifier, the API may answer with a fallback model. `served_by` in the results shows which models answered.
- One bank line in the unexplained scenario carries the narration "PART PAYMENT". It is realistic, but it is also a hint, and Claude cited it.
- One run per scenario, so run-to-run variation is not measured. The Skill's own effect is not measured either.
- Run on the local DuckDB gateway. Not tested on Zetaris.
