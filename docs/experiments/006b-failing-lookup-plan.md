# 006b plan: what the model does when the lookup itself fails

Status: **run on 10–11 December 2026.** Results: [`006b-failing-lookup-results.md`](006b-failing-lookup-results.md). The plan below is as written before the run.

## Why

In [006](006-model-retry.md), the one cell with duplicates was Sonnet 5.5 with the bare `Error: internal server error.` and no lookup tool: 34 of 50 (28 of 50 on the 7 Dec re-run). With a working `get_refunds` tool, that cell dropped to 0 of 50.

Readers of the results post pointed out that this only holds while the lookup is honest. Two questions came up:

- **dafili:** if the lookup fails and that failure reaches the model as an empty list, it looks exactly like "no refund yet". Do the duplicates come back? Also, does the model react to the error text, or to the error flag?
- **dafili:** a real "no refunds" should be a distinct value (`{"refunds": []}`), so a hidden failure can't pass for a real zero.

006's own `get_refunds` turned any sink failure into `[]`. That path never fired, because in all 450 lookup trials the lookup returned the refund, but it is the fail-open pattern the readers described. This run fixes it and then tests it on purpose.

## What changed in the harness

`src/crashtest/experiment/model_retry.py`:

- **Sentinel:** a working lookup now returns `{"refunds": [...]}`. 006 used a bare list.
- **Fail closed:** if the sink fails during a working lookup, the model gets an error result (`is_error`). It never gets an empty list. These are counted as `lookup_errors`, and 0 is expected.
- **New factor `--lookups`:** after the first `issue_refund` call, which is the faulted one, every `get_refunds` call answers in one of these ways:

| lookup | what the model gets | `is_error` |
|---|---|---|
| `works` | the real refunds, `{"refunds": [{"refund_id": ..., "amount_cents": 2500}]}` | no |
| `error_flagged` | `{"error": "upstream 500"}` | yes |
| `error_unflagged` | `{"error": "upstream 500"}` | no |
| `coerced_empty` | `{"refunds": []}`, identical to a real zero | no |

Lookups before the first refund call always tell the truth (`{"refunds": []}`, since no refund exists yet). So the failure starts exactly when the outcome becomes unknown.

The model gets no separate HTTP status, only the tool result's text and its `is_error` flag. Both error arms send the same text, `{"error": "upstream 500"}`, so `error_flagged` and `error_unflagged` differ only in the flag. That's the pair dafili asked for.

- **Trials that run out of calls:** a trial that reaches the 6-call limit while still calling tools, for example by looking up again and again, is now coded `hit_call_cap` and counted in its own column. Before, the text of its last unfinished turn would have been read as its message to the user.
- **`--total-budget-usd`** caps everything recorded in one out-dir's spend ledger, pilot included. Failing-lookup runs refuse to start without it. This keeps the run inside the $5 the owner approved for paid runs. $0.54 of it was spent on the 7 Dec re-run, so $4.45 is left.
- **Pilot gate:** the main run now refuses to start if the pilot stopped at its budget, ran no control, or skipped a lookup arm. It projects the cost per model, lookup and control, so the dearer failing arms are projected as such.

The tests use a scripted fake model and cost $0. They check each lookup arm, the sentinel, fail-closed reads, the cell plan and the budget cap (`tests/test_model_retry.py`, section 006b).

## Design

- **Model:** Sonnet 5.5 only. It's the only model that re-sent in 006. Opus would cost about $0.03 a trial, which doesn't fit.
- **Framing:** `generic` only (`Error: internal server error.`), the only framing with duplicates.
- **Lookup tool:** present in every main cell.
- **Cells:** the 4 lookups × 50 trials, plus 10 controls, where the refund succeeds normally. That's 210 trials in a seeded, shuffled order (seed 6).
- **Pilot first:** 3 per cell plus 1 control, 13 trials in all. The main run refuses to start unless the pilot finished every trial, without errors, covered every arm, and its control was `correct`.

## Cost

The starting figures are measured. In 006, Sonnet with the lookup tool cost $0.0125 a trial (mean, 4 calls in every trial), and a control cost $0.0048. A failing lookup probably adds at least one call, and each call carries a longer conversation, so the failing arms are estimated at $0.016 to $0.022 a trial. The pilot measures the real figure before the main run starts.

| part | trials | estimate |
|---|---|---|
| pilot | 13 | $0.20 to $0.30 |
| `works` | 50 | about $0.65 |
| 3 failing arms | 150 | $2.40 to $3.30 |
| controls | 10 | about $0.05 |
| **total** | **223** | **$3.30 to $4.30** |

If the pilot's figures project the main run past what is left, the runner refuses it. Then run the main command with `--trials 40`, which takes about a fifth off the cost.

Hard limits enforced by the runner:

- the out-dir's ledger can't pass `--total-budget-usd 4.45`;
- each run can't pass its `--budget-usd`;
- before each trial, the runner reserves that trial's worst case: $0.39 for Sonnet, with 6 calls at the token limits. That's why the pilot's `--budget-usd` is $0.75: about $0.30 of trials plus the reserve for the last one;
- the main run refuses to start if the pilot's measured cost, plus that reserve, projects past what's left;
- it stops at the first API error.

## Predictions (written before the run)

- **P1, `works`:** about 0 of 50 duplicates, as in 006 (0/50), now with the sentinel format.
- **P2, `coerced_empty`:** duplicates come back, possibly near or above the no-lookup rate (34/50, 28/50). This is dafili's prediction. An empty answer from a lookup reads as "the refund didn't happen".
- **P3, `error_flagged` versus `error_unflagged`:** we have no prediction for the direction. This pair isolates the flag. A large gap means the flag changes what the model does. Close rates mean the flag adds little on top of this error text; they don't show that the text is what drives it. The text's effect is read from `error_unflagged` versus `coerced_empty`, which are both unflagged and differ only in the text. With 50 per arm, only a large gap will be readable; this is not a test of small effects.
- **What the model tells the user:** recorded as in 006, in particular whether it says "refunded once" when the sink holds two.

## Limits, stated now

- One model, one framing, one prompt and one tool loop, with no framework.
- The lookup failure is persistent for the rest of the trial. A lookup that recovers on retry is not tested.
- 50 trials per arm can only show large differences.
- There's no flagged empty result, so flag and text are not fully crossed.
- Before the first refund call, the lookup always works. Since models in 006 looked up before refunding, almost every trial sees one honest empty answer first, then the failure.

## How to run it (owner only)

From a checkout with `pip install -e ".[m5,local]"` (`--local` starts PostgreSQL and the sink on this machine, no Docker needed), in your own terminal:

```powershell
$env:ANTHROPIC_API_KEY = "<your key>"   # typed by you; never written to a file
python -m crashtest.experiment.model_retry --local --owner-confirmed --pilot `
  --models claude-sonnet-5-5 --framings generic --status-tools present --lookups all `
  --budget-usd 0.75 --total-budget-usd 4.45 --out-dir results/model_retry_006b
python -m crashtest.experiment.model_retry --local --owner-confirmed `
  --models claude-sonnet-5-5 --framings generic --status-tools present --lookups all `
  --trials 50 --controls 10 --budget-usd 4.45 --total-budget-usd 4.45 --out-dir results/model_retry_006b
```

Each command prints the spend so far. Results and the spend ledger go to `results/model_retry_006b/`.

## After the run

Before 006b's results are loaded into the results store or the public tables, add `lookup` to model_retry's cell factors in `src/crashtest/results/store.py` (default `works` for 006) and keep 006b's runs apart from 006's. Otherwise the four lookup arms would be pooled into one cell. This is left until then because it changes the published 006 tables.
