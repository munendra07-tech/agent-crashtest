# Worked example: one refund per order, and evidence that cannot tell

**A proposal for discussion.** It applies the idea of constraint observability from [OPBPSPPCDD](https://github.com/vwnb/OPBPSPPCDD) (its [agent observability example](https://github.com/vwnb/OPBPSPPCDD/blob/bcca9a0e/docs/worked-example-agent-observability.md)) to a case measured in this repository. It is not part of that framework and has not been reviewed or endorsed by its author.

## The point

That example asks how an agent could observe that a constraint applied, and when: a **channel** and a **timing**. This case suggests a third attribute, **discrimination**: can the evidence tell a satisfied constraint from a violated one, or an effect that happened from one that did not?

Evidence can arrive on a clear channel, in good time, and still not answer that.

## The case

An agent is asked to refund an order. It calls `issue_refund` over MCP and the connection drops.

| Artifact | Content |
|---|---|
| Constraint | At most one refund is committed per order |
| Dependent artifact | The agent's retry decision (retry decision → depends on → constraint, following the framework's edge direction) |
| Companion requirement | The order does get refunded: never retrying is not a solution |
| Ground truth | Rows in the refund database (here a local PostgreSQL test double) |

## What was measured

[Experiment 008](experiments/008-mcp-cut-points.md), with the reference Python MCP client and server (`mcp` 2.3.0), on Windows and Linux:

| Where the connection was cut | Exception on the first attempt | Refund committed by that attempt | Retry without an idempotency key |
|---|---|---|---|
| After the commit, before any reply | `RemoteProtocolError` | Yes | Refunded twice, 40 of 40 trials per machine |
| Before the request reached the server | `RemoteProtocolError` | No | Refunded once, 40 of 40 trials per machine |

The same exception, opposite truths. These are repeated outcomes under fixed settings, not rates.

## The evidence channels, compared

| What the agent might look at | When it is available | Discriminates? | Basis |
|---|---|---|---|
| The exception | When the call fails | **No** | Measured (008) |
| Time until the failure | When the call fails | Not reliably: it differed only because of how the test tool was built | Measured (008) |
| A progress notification | During the call | It does not show that the refund committed | Measured (008, mid-stream cut) |
| A status lookup | After a failure, if the agent asks | Only once the commit is visible. "Not found" while the first request is still running would not mean "will not happen" | Reasoning, not measured here |
| The database rows | After the commit | Yes, but here only the test harness reads them, not the agent | Harness design |

## A second observation: not every constraint is met by observing

In the same experiment, one idempotency key per order, enforced by the database, gave one refund in 40 of 40 trials per machine at both cut points. The agent learned nothing more about the first attempt before retrying. The design made the retry harmless.

So a graph may need to record two different ways a constraint can hold:

1. **Observed:** the agent can tell whether it holds, and acts on that.
2. **Enforced:** another component keeps it true, whether or not the agent can tell.

An agent that passes because of (2) is not evidence that it observed anything.

## Proposed record

One possible set of fields on the proposed observability edge:

| Field | Value for the exception channel in this case |
|---|---|
| Observation channel | Client exception |
| Timing | After the action, at call failure |
| Discrimination | None between "committed" and "never received" |
| Held by | Nothing; with an enforced key: the database |
| Evidence | Experiment 008 |

## An experiment this suggests (not run)

Keep the model, task and constraint text fixed, and vary only the evidence the agent gets after the failure:

1. the bare exception;
2. the exception plus a status lookup it may call;
3. a lookup that can also answer "still in progress";
4. no extra evidence, but an enforced key.

If agents given (2) or (3) refund twice no less often than agents given (1), that counts against the idea that this evidence works as a control. Condition (4) is the control for enforcement without observation. Running it needs a model in the loop and conditions this tool does not have yet.

## Try the two sides

```powershell
pip install "agent-crashtest[local]"
```

```powershell
crashtest run refunds --agent naive
```

```powershell
crashtest run refunds-cut-before-request --agent naive
```

The first withholds the reply after the commit, and the naive agent refunds twice. The second cuts the connection before the request, and the same agent refunds once. The first uses a timeout rather than a dropped connection; the identical-exception comparison above is from experiment 008.

## Limits

- One simulated tool, one reference client and server, scripted retry strategies. No language model chose anything in these measurements.
- A proxy cut both sides at once. A silent network drop was not tested.
- No ontology grounding is claimed. In the framework's correspondence terms this is `related`, not equivalent, with no OPB class asserted.
- No safety or compliance claim.

Corrections, counterexamples and extensions are welcome: [open an issue](https://github.com/munendra07-tech/agent-crashtest/issues). This repository is MIT licensed.
