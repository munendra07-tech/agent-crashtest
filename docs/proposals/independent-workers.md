# Proposal: independent workers and partial refunds (not implemented)

**Status: a design, not a feature.** Nothing here exists in `crashtest` yet. Proposed by Sai, an independent tester, on 1 December 2026, after his retest of the 0.5.0 fixes (#22). It also covers the partial-refund scenario on the roadmap.

## The question

Today's scenarios check what *one* agent process does when a call breaks or the process restarts. They don't check whether two **independent workers** handling the same refund job choose the same idempotency key. Examples are a queue that redelivers a job (at-least-once delivery), or two replicas that pick up the same task.

The 1 December report's concurrency check sent five requests that already carried the same key, so it tested only that the sink deduplicates matching keys. It did not test that independent workers *derive* matching keys.

## Cases

| Case | Expected sink result | Verdict |
|---|---|---|
| Two workers process the same job and both use its refund-operation ID as the key | 1 refund | correct |
| Two workers generate their own keys for the same job (random, or per attempt) | 2 refunds | duplicate: FAIL |
| Two legitimate partial refunds on one order (for example 200 and 100 cents), each with its own refund-operation ID, each retried | 2 refunds, 300 cents in total; a retry of either adds nothing | correct |

The third case is the partial-refund scenario: `refund-<order_id>` is right only when an order has exactly one intended refund.

## A possible design

1. **The job.** The harness gives each worker the same job: `--order-id`, `--amount-cents` and a new `--refund-id` (the refund operation's own ID). For the partial-refund case, there are two jobs on one order, each with its own `--refund-id` and amount.
2. **Two workers.** The harness starts two copies of the agent with the same arguments, as separate processes with no shared memory. It starts them together, or starts the second while the first's response is held (the lost-response fault). That way neither worker can see the other's result before deciding its key.
3. **Ground truth.** As in every scenario, the sink's rows decide. Refunds are counted per refund operation, and the order's total amount is also checked.
4. **Report.** The usual three parts. The keys each worker sent are listed side by side, so a "different key per worker" duplicate is obvious.

## Decisions needed before building it (the owner's)

- **A new agent argument.** `--refund-id` extends the agent contract. Agents that ignore it must still be judged correctly, so it is optional, and a worker that never uses it shows up as the second case.
- **A checker change.** Today the checker expects one intended refund per order. Partial refunds need "the intended refunds are the distinct refund operations, each exactly once, with the intended total". That changes the contract (`docs/contract.md`), so it needs the owner's approval and a contract version.
- **Timing.** Starting both workers together makes the race real but less repeatable. Holding the first response makes it repeatable, but then it's closer to the existing lost-response scenario. The pilot should run both and report repeatability per cell, as the experiments do.

## Not claimed

No result exists for these cases from `crashtest`. Sai's direct check of the sink (two distinct keys on one order: 200 and 100 cents, with a retry leaving the total at 300) shows that the sink already supports the partial-refund case. It doesn't show any agent passing or failing it.
