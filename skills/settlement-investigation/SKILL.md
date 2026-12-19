---
name: settlement-investigation
description: Explains why a payment processor's expected settlement differs from what the bank paid, using read-only SQL over processor, bank, webhook and support data. Use when a settlement, payout or reconciliation total does not match and someone needs the causes, with evidence, rather than a guess.
---

# Settlement investigation

The goal is an explanation a finance analyst can check. A gap you leave
unexplained is a useful answer. A cause you cannot prove is not.

## Match before you compare

Bank references are messy. The same payment can appear as `LW-1`, `lw-1` or
`REF/LW-1`. Normalise on every join:

`UPPER(REGEXP_REPLACE(matched_reference, '^REF/', ''))`

Compare net with net: the bank pays `amount_kobo - fee_kobo`.

## Work from the direction of the gap

- **Processor expects more than the bank paid.** List the successful payments in
  the window whose bank money is absent, late, short or counted twice. One gap
  often has several causes, so account for every reference that does not match.
- **Bank paid more.** Look for bank lines whose payment is not a success in the
  processor.
- **Totals agree.** Compare the batch header with its own lines. If that agrees
  too, report no cause. Alarming words in narrations or tickets are not money.

## Try to disprove each cause

Run a second, different query that could prove you wrong.

| Cause | What would disprove it |
|---|---|
| Two successes, one bank line | The webhook log shows two separate payments, not retries of one |
| Paid on a later date | The later bank line differs from the processor net |
| Higher bank fee | The short lines do not share one rate, as a share of the payment amount |
| No bank line at all | An unmatched bank line carries the same amount. A line that belongs to another payment is a coincidence |
| Still pending, but paid | The webhook log shows no server errors for the reference |
| Header differs from lines | A recount agrees with the header |

Drop the cause if the check fails, and say so in `ruled_out`.

## Leave the rest unexplained

Count each payment under one cause only. If a line is short and its shortfall
fits no shared rate, nothing in the data explains it: do not stretch a nearby
cause to make the total reach zero.
