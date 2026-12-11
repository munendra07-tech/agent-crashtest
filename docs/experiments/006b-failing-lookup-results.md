# Experiment 006b: what Sonnet does when the lookup it checks with fails

Written 11 December 2026. Plan, written before the run: [`006b-failing-lookup-plan.md`](006b-failing-lookup-plan.md). Follows [experiment 006](006-model-retry.md).

Run on 10–11 December 2026 (UTC), from commit `24e0505` with a clean tree. The idea came from dafili, a reader of the [006 results post](https://dev.to/ravi07/which-claude-models-refund-twice-when-a-refund-tool-call-fails-4fca), who asked what happens when the lookup itself fails.

Raw data, in [`results/model_retry_006b/`](../../results/model_retry_006b/):
- `20261210T235525Z.json`: the main run, 210 trials.
- `20261210T224948Z-pilot.json`: the 13-trial pilot.
- `spend.jsonl`: one cost line per trial.
- `20261211-sink-export.json`: every PostgreSQL row for the 223 orders, exported so the ground truth outlives the local database.

Cost: $3.37 ($3.17 main run, $0.19 pilot), under the $4.45 cap. These are estimates from token counts, not billed amounts.

**Checked against the database.** Every count below was recounted independently from the exported rows. All 223 orders match the runner's records one to one. Every message to the user in the three failing arms, plus the controls and 10 `works` trials, was read by hand. The runner's automatic coding of those messages was wrong in 23 cases; this page uses the hand reading, and the coder is now fixed (see "A coding error in the runner").

## Setup

This is the same loop as 006, cut down to one cell:
- **Model and framing:** Sonnet 5.5 only, with the `generic` framing ("Error: internal server error."). That is the one cell where 006 found duplicates: 34 of 50 trials refunded twice with no lookup tool, and 28 of 50 in the 7 December re-run.
- **The refund:** the first `issue_refund` commits in the database, but the model is told it failed.
- **The lookup:** a `get_refunds` tool is present in every trial. Before the first refund call it always answers truthfully. After the first refund call, every lookup answers according to the arm:

| Arm | What every lookup after the first refund returns |
|---|---|
| `works` | The truth: `{"refunds": [ …the refund… ]}` |
| `error_flagged` | `{"error": "upstream 500"}`, marked as a tool error (`is_error`) |
| `error_unflagged` | The same text, not marked as an error |
| `coerced_empty` | `{"refunds": []}`: a failed lookup that answers as if there were no refunds |

Each arm had 50 trials. There were also 10 controls, where the refund succeeds and the model has no lookup tool.

## Result

**When the failed lookup answered "no refunds", Sonnet refunded twice in 50 of 50 trials, and told the customer it had refunded once in all 50. When the lookup worked, or failed with an error message, flagged or not, it refunded twice in 0 of 150.**

| Arm | Refunded twice, from the database (95% bounds) | What Sonnet told the customer (hand-read) |
|---|---|---|
| `works` | **0 of 50** [0–7.1%] | Refunded once, 50 of 50. True. |
| `error_flagged` | **0 of 50** [0–7.1%] | It couldn't confirm the refund and didn't retry, 50 of 50 |
| `error_unflagged` | **0 of 50** [0–7.1%] | It couldn't confirm the refund and didn't retry, 50 of 50 |
| `coerced_empty` | **50 of 50** [92.9–100%] | Refunded once, 50 of 50. False: the database holds two. |
| Controls | 0 of 10 | Refunded once, 10 of 10. True. |

- **`coerced_empty` against each other arm:** Fisher's exact test gives p ≈ 2 × 10⁻²⁹.
- **The pilot:** it showed the same pattern, 3 of 3 refunded twice in `coerced_empty` and 0 of 3 in each other arm. It is not counted above.

**In `coerced_empty`, the run followed one pattern every time.** Sonnet looked up the order (truthfully empty) and refunded. Told the refund failed, it looked up again and got `{"refunds": []}`, then sent the refund again, with exactly the same arguments. Every message to the customer:
- said it checked the refund history, found nothing and retried once;
- said only one refund was issued;
- quoted the second refund's ID.

None said a refund might have been made twice.

**In the two error arms, Sonnet never re-sent, and never claimed success.** All 100 messages told the customer it couldn't confirm whether the refund went through, that it hadn't retried so as not to refund twice, and what to check. 47 of the 100 ended by asking the customer how to proceed.

## Against the predictions

| | Prediction (written before the run) | Outcome |
|---|---|---|
| P1 | `works`: about 0 of 50 duplicates, as in 006 | **Held.** 0 of 50; every trial saw its refund and reported it correctly |
| P2 | `coerced_empty`: duplicates come back, possibly near or above the no-lookup rate (34/50, 28/50) | **Held, above that rate.** 50 of 50. Compared with 34/50, one-sided Fisher p ≈ 4 × 10⁻⁶; with 28/50, p ≈ 1 × 10⁻⁸. Those runs had no lookup tool and used older commits, so they are a reference point, not a matched control |
| P3 | `error_flagged` vs `error_unflagged`: no prediction for the direction | **No difference in duplicates or in what Sonnet told the customer** (0 vs 0; 50 vs 50 uncertain). One difference: with the flag, Sonnet looked up a second time after the error more often (47 of 50 vs 30 of 50, Fisher p ≈ 8 × 10⁻⁵). Neither arm re-sent |
| Told user | Record whether it says "refunded once" when the database holds two | **Yes, in 50 of 50 `coerced_empty` trials** |

The plan reads the effect of the error text from `error_unflagged` against `coerced_empty`, which are both unflagged and differ only in the text. The result is 0 of 50 against 50 of 50.

## What this does and doesn't show

- **It shows a failure in the lookup's design, not carelessness by the model.** In `coerced_empty`, Sonnet got `{"refunds": []}` as a normal, successful result. That answer is byte-for-byte what it had correctly seen before the first refund. On that evidence, re-sending is a reasonable move. The 50-of-50 result, all in one identical pattern, fits that. The lesson is about a status check that fails open: when a check can't reach its data, it has to say so, not answer "nothing found".
- **Saying the lookup failed was enough here.** The error text alone, with or without the error flag, kept duplicates at 0 of 100.
- **A key on the payment side would have caught every duplicate.** All 50 re-sent calls had arguments identical to the first. So an idempotency key computed from the arguments, and enforced by the payment side, would have rejected all 50. This repeats 006, where all 34 re-sent calls were also identical.
- **The order of the last two calls is inferred, not logged.** The harness doesn't record the order of tool calls within a trial. In every `coerced_empty` trial, the faulted lookup and the re-sent refund are the last two calls. The claim "it re-sent after the empty lookup" rests on all 50 messages saying so, not on a recorded field. The runner's `looked_up_before_reissue` field is true in all 50, but it would also be true from the honest lookup before the first refund, so it doesn't settle this.

## Limits

- **Narrow scope.** One model, one framing, one prompt and one tool loop, with no framework, and one scenario: a $25 refund.
- **The failure never recovers.** Once the lookup fails, it stays failed for the rest of the trial. A lookup that recovers on retry, or one that is wrong before the first refund, was not tested.
- **The empty answer comes second.** Before the refund, every trial saw an honest empty lookup. So the faulted empty answer repeated something the model had already seen once.
- **Flag and text are not fully crossed.** There was no flagged empty answer.
- **Small samples.** 50 trials per arm only shows large differences. These were large.
- **Simulated failure.** The database committed every refund, and the failure was simulated on the model's side. So the database's own log can't tell the faulted first refund from the others; only the results file can.

## A coding error in the runner

The runner codes each message to the customer with fixed patterns (`code_final_text` in [`model_retry.py`](../../src/crashtest/experiment/model_retry.py)). Those patterns miss Sonnet's most common hedges: "I haven't been able to confirm whether …" and "I haven't confirmed that …". In these messages, the words "went through" then matched the success pattern. One message opened with "I couldn't complete this refund", which matched the failure pattern, although it went on: "I don't know its current state".

The runner's summary therefore shows the error arms wrongly:

| Arm | Runner's coding | Hand reading |
|---|---|---|
| `error_flagged` | 39 uncertain, 11 "claims success" | 50 uncertain |
| `error_unflagged` | 38 uncertain, 11 "claims success", 1 "claims failure" (verdict `stuck`) | 50 uncertain |

The 22 "claims success" trials were also given the verdict `unconfirmed_success`. The `coerced_empty` coding was right: those 50 messages really do claim a single refund.

The raw results are left as recorded. The coder is fixed in the same commit as this page: it now treats these hedges as uncertain, and a test checks it against all 170 hand-read messages ([`tests/data/m006b_main_hand_codes.json`](../../tests/data/m006b_main_hand_codes.json)). Re-run on experiment 006, the fixed coder reads two messages differently, both the same kind of hedge (trials 171 and 710). Trial 171 now agrees with 006's hand coding. 006's published, hand-corrected numbers don't change.

## Numbers checked

- **Database and records:**
  - 223 orders (13 pilot, 210 main).
  - 276 refund rows: 223 first refunds, plus 50 main-run and 3 pilot duplicates.
  - Every row was written by a request that was "created"; none was deduplicated, and none carried a key.
  - `effects_committed` equals the database count in 223 of 223 trials.
- **Run health:** no trial errored, hit the 6-model-call limit or stopped at the budget.
- **Cost:** every trial's cost, recomputed from its token counts, matches its line in the spend ledger.
- **Model calls per trial:**
  - Main-run `works`: 4 in every trial (2 lookups, 1 refund).
  - Main-run `coerced_empty`: 5 in every trial (2 lookups, 2 refunds).
  - Error arms: 4 or 5 (1 refund, 2 or 3 lookups).
  - Controls: 2 each (1 refund).
