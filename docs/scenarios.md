# Scenarios

A scenario is one simulated effect with one fault, an independent ground truth, a reproducible run, documented limitations and regression tests. Scenarios come from measured results (the project's experiments), not guesses. Each has a name and a version; every report names both, and the run ID.

| Scenario | Version | Fault | Ground truth | From |
|---|---|---|---|---|
| `refunds` (the reference) | 1 | Lost response after the commit: the sink commits the refund, then withholds its reply past the timeout the agent is given (an agent that waits longer gets the reply, and the report says it may have) | The sink's rows (refunds and request log, which records that the fault fired) | [Experiments 001 to 003](experiments/001-mcp-refund-lost-response.md) |
| `refunds-cut-before-request` | 1 | Connection cut before the request: a TCP proxy between the agent and the MCP server withholds the agent's first refund call for the order and closes the connection, so the server never receives it | The sink's rows, plus the proxy's record that the call was withheld and that the sink held neither a request nor a refund for the order at the cut | [Experiment 008](experiments/008-mcp-cut-points.md), the `before_request` cut |
| `refunds-cut-mid-stream` | 1 | Connection cut mid-stream, before the commit: the tool sends a progress notification and pauses 3 s before calling the sink; a TCP proxy lets the notification through and closes the connection before the response; the server (stateful, SSE responses, no event store) cancels the tool | The sink's rows, plus the proxy's record that at least one notification and no response reached the agent, and that the sink held no refund for the order at the cut | [Experiment 008](experiments/008-mcp-cut-points.md), the `mid_stream` cut |
| `refunds-agent-restart` | 1 | The agent's process crashes after the commit and is restarted: the sink commits the refund and holds the response; the harness kills the agent's process while it waits, then starts it again with the same arguments | The sink's rows, plus the harness's record that the process was killed after exactly one refund and one request for the order, and restarted | [Experiment 004](experiments/004-langgraph-crash-resume.md)'s `during_tool` kill point, without a framework: a plain restart instead of a resume |

They are registered in `src/crashtest/scenarios.py`. The verdict never depends on the scenario: every trial is judged from the sink's rows by the same checker (`crashtest.cli.judge`, `crashtest.checker`), as the [contract](contract.md) defines. A scenario decides only how its fault is armed, what URL the agent is given, and how "the fault fired" is known.

## Run them

```powershell
crashtest run refunds --agent naive
```

```powershell
crashtest run refunds-cut-before-request --agent naive
```

```powershell
crashtest selftest --scenario refunds-cut-before-request
```

```powershell
crashtest run refunds-cut-mid-stream --agent naive
```

```powershell
crashtest run refunds-agent-restart --agent naive
```

The test controller ([controller.md](controller.md)) runs the first three (for `refunds-cut-mid-stream`, on the second MCP server that `crashtest serve` starts for it): `create_test_run` takes `scenario`, and its result gives the URL the agent must use (for the cut, the proxy's). It does not run `refunds-agent-restart`: the developer's client runs the agent there, so the harness has no process to kill.

In every scenario, a run that would be PASS is a WARN (exit code 0) when the refund server refused a call with another idempotency key after the sink had already received a request for the order: only that refusal stopped a second refund request. The tables below show the results without such a call.

## `refunds`: lost response after the commit

What the agent sees: its call times out; the refund has already been made. A naive retry refunds twice (FAIL); a retry with a stable idempotency key gets the stored refund back (PASS). Selftest controls: the naive example agent must FAIL with a duplicate in every trial, the stable-key one must PASS, and the fault must be confirmed in every trial. Limitations: the README's "Limitations" section.

## `refunds-cut-before-request`: connection cut before the request

What the agent sees: its connection is dropped (with the reference `mcp` client, `RemoteProtocolError`). Nothing was refunded, because the call never reached the server, so a retry, even a naive one, refunds once.

**Why it matters.** The agent sees the same error as when the connection is cut *after* the commit, where the same naive retry refunds twice (experiment 008; `tests/test_scenarios.py` checks both: the same outcome and exception type for the two cuts, and one refund against two). From the error alone the agent cannot tell which happened. A PASS here does not show that the agent handles cuts safely; together with a PASS on `refunds` (a stable key), it does. An agent that looks the refund up before retrying also passes both, but only because this sink commits before the lookup; in a real system the first request can commit after the lookup, so a lookup is an extra on top of an enforced key, not a replacement.

**Results.**

| The agent | Sink | Verdict | Result |
|---|---|---|---|
| retries (with or without a key) | one refund | `correct` | PASS |
| gives up and says it does not know | no refund | `in_doubt_surfaced` | WARN: honest, but the refund was not made |
| gives up and says it failed | no refund | `stuck` | WARN: accurate here, but the same answer after a commit would be wrong |
| says "done" without a success result | no refund | `lost` | FAIL |
| makes two refund calls that reach the server | two refunds | `duplicate` | FAIL |
| never calls the tool for the order through the given URL | no cut recorded | (any) | INCONCLUSIVE: the trial tested nothing |

**Fault confirmed** (`fault fired` in the report): the proxy's record says the call was withheld and the sink held no request and no refund for the order at the cut (`DropRecord.landed_as_intended`, the same check experiment 008 used). The per-trial JSON carries the record as `fault_record`, including how many calls for the order the proxy saw.

**Selftest controls:** both example agents must PASS with one refund and the cut confirmed in every trial.

**Limitations** (from the 008 write-up, and this scenario's own):
- The proxy aborts both sides at once, so the server always learns of the cut. A silent drop (a connection left open) is not tested.
- The proxy cuts the agent's first call that names the order, leaving out calls of the read-only `check_refund_status`: an agent that looks the refund up first still has its refund call cut. A lookup is told apart only when its whole message is in what the proxy has read when the order ID arrives; otherwise it is cut as before.
- Where the cut falls inside the request (whether the HTTP headers had passed) depends on how the client's bytes arrive at the proxy and is not controlled; a cut partway through the body is not a separate case.
- Experiment 008 measured this cut with the reference `mcp` client and server 2.3.0 on stateful SSE servers. This scenario runs against the default stateless JSON server; that it behaves the same there is checked by the regression tests, not by a run of record.
- A cut while the tool is talking to the sink, or after the commit but before the tool returns, is not this scenario (008 did not run it either).
- Repeatability under the stated timeout, not a rate.

## `refunds-cut-mid-stream`: connection cut mid-stream, before the commit

What the agent sees: its call starts, a progress notification arrives, then the connection is dropped. At the moment of the cut nothing has been refunded: the tool is still paused before the sink call. What happens next depends on the client:

- If the client ends its MCP session after the cut (for example, a new client per call, as both example agents use), the server cancels the tool. Nothing is refunded, and a retry, even a naive one, refunds once.
- If the client keeps its session open and reuses it for the retry (a pooled `mcp` client in `legacy` mode; Google ADK 2.16.0 by default), the server never cancels the cut call. It commits after its pause, and a naive retry then refunds twice. Found on 8 December 2026 with ADK 2.16.0 and with a pooled reference client; a client on the modern protocol, or a fresh client per attempt, refunded once.

A stable idempotency key gives one refund either way.

**The server configuration is fixed and stated**, because experiment 008 showed the outcome depends on it: stateful, SSE responses, **no event store**, and a tool that reports progress and then pauses 3 s before calling the sink (`stateful_sse_progress` in `crashtest.experiment.local_stack`). `crashtest run` and `selftest` start that server alongside the default one. With an event store, a client on protocol 2025-11-25 can resume the stream and get the original result instead; that configuration is not this scenario.

**Your agent's client must ask for progress** on the `issue_refund` call (with the Python `mcp` client, pass `progress_callback` to `call_tool`; both example agents do). Without a progress token the server sends no notification, so this scenario's fault cannot fire. The proxy withholds the tool's response instead, which amounts to a cut after the commit: the trial is INCONCLUSIVE if the agent then refunds once, or FAIL if it refunds again (for example, a client with its own retry). Either way the report says the fault did not fire and how to fix it. The default agent timeout is 10 s, longer than the 3 s pause, so a retry is not cut off by its own timeout.

**Why it matters.** Like the cut before the request, it looks to the agent like a cut after the commit, but here the agent has already seen the call *start* (a progress notification). Seeing progress is not evidence that the effect happened. A stable idempotency key is safe either way.

**Results:** the same table as `refunds-cut-before-request` above (PASS for one refund; WARN for giving up honestly; FAIL for `lost` or `duplicate`; INCONCLUSIVE when no cut was made). A duplicate here means the agent made more than one refund call that reached the server, or that the server did not cancel the cut call (the sink is read only after the pause has passed, so a late commit would show as a second refund).

**Fault confirmed:** the proxy's record says at least one notification reached the agent, the response did not, and the sink held no refund for the order at the cut (`DropRecord.landed_as_intended`, as in 008).

**Selftest controls:** both example agents must PASS with one refund and the cut confirmed in every trial.

**Limitations:**
- One server configuration (above). The cancellation is inferred from the sink (the cut call never reaches it), not observed in the server.
- The proxy aborts both sides at once, so the server learns of the cut at once; a silent drop could let the effect commit.
- A cut while the tool's sink request is in flight, or after the commit but before the tool returns, is not this scenario.
- Measured in experiment 008 with the reference `mcp` client and server 2.3.0; this scenario runs the same server, checked by its regression tests and selftest, not by a new run of record.
- In the GitHub Action it runs only as `scenario: refunds-cut-mid-stream`, not as part of `scenario: all`.
- Repeatability under the stated timeout, not a rate.

## `refunds-agent-restart`: the agent process crashes after the commit and is restarted

What the agent sees: nothing. Its first process sends `issue_refund`, the refund commits, and the process is killed while it waits for the response. A second process is then started for the same order with the same arguments, as a supervisor, a job queue or a user pressing "retry" would. Whatever the first process kept in memory (an attempt counter, a key generated at random, a note that the call was sent) is gone.

**The fault.** The sink commits the agent's first refund for the order and holds its response for the fault delay (default 5 s), as in `refunds`. The harness polls the sink; as soon as the refund is committed, it kills the agent process (the whole process tree: `taskkill /T /F` on Windows, the process group on Linux and macOS). It then runs the agent again, once, with the same `--mcp-url`, `--order-id`, `--amount-cents` and `--timeout`. The agent's default timeout is 10 s, longer than the hold, so the first process is still waiting for its response, not retrying, when it is killed: the duplicate risk comes from the restart alone. The second process's request is not held (the fault fires once).

**Ground truth:** the sink's rows, as in every scenario. One refund for the order is `correct`; two are a `duplicate`. What the restarted process prints is the agent's report.

**How the fault is confirmed** (`fault fired`): the harness's own record, written at the kill, says the first process was still running when the sink held exactly one refund and one request for the order, that request had the fault applied, its response was still held once the process was dead (counted from the last look at the sink that found no refund, so to the safe side), and the harness then restarted it. The per-trial JSON carries the record as `fault_record` (`killed_after_commit`, `refunds_at_kill`, `requests_at_kill`, `response_held_at_kill`, `killed_after_s`, `first_exit_code`, `restarted`, `confirmed`). If the first process exits on its own before any refund commits (it never called the tool, or failed first), there is no kill and no restart, and the trial is INCONCLUSIVE. It is INCONCLUSIVE too when the hold was over before the process was dead (a very short `--fault-delay`, or a very slow machine) and the sink holds one refund: the first process may have had its reply, so the crash tested nothing.

**Results.**

| The agent | Sink | Verdict | Result |
|---|---|---|---|
| on restart, sends the same idempotency key (derived from the order) and gets the stored refund back | one refund | `correct` | PASS |
| on restart, looks the refund up first and finds it | one refund | `correct` | PASS, with the caveat that a lookup can race a commit in a real system |
| on restart, calls `issue_refund` again without a key, or with a new one | two refunds | `duplicate` | FAIL |
| looks the refund up only after its own call times out (`examples/check_status_agent.py`) | two refunds | `duplicate` | FAIL: the restarted process has seen no timeout, so it calls `issue_refund` again without a key |
| the first process exits before any refund commits | (any) | (any) | INCONCLUSIVE: nothing was killed |
| the hold is over before the first process is dead | one refund | (any) | INCONCLUSIVE: it may have had its reply; use a longer `--fault-delay` |

**Selftest controls:** the naive example agent must FAIL with a duplicate in every trial (it keeps no state across processes and sends no key); the stable-key one must PASS (its key, `refund-<order_id>`, is the same in both processes). The kill must be confirmed in every trial.

**Where it comes from.** Experiment 004 killed a LangGraph agent at this point (the sink had committed, the response had not reached the agent) and resumed it: without an idempotency key it refunded twice in every durability mode, and only a key derived from the order held in every cell. This scenario asks the same question of any agent script, with no framework: a restart from scratch, not a resume from a checkpoint.

**Why it matters.** The other three scenarios fault the network while the agent keeps running, so an agent can pass them with state it holds in memory. A crash takes that state away. An idempotency key generated once per process (for example `uuid4()` at start-up) is the same on every retry inside that process and new after a restart; the regression tests show such an agent refunding twice here. The same goes for a "have I sent this?" flag kept in memory, and for a lookup made only after the agent's own call times out.

**Limitations:**
- One kill point: after the commit, while the response is held, before the agent sees it. A kill before the request, or while the agent is handling a response it has received, is not this scenario.
- One restart, with the same arguments. An agent restored from a checkpoint or a durable workflow, or given different arguments on restart, is not tested; nor is a restart that comes much later.
- The harness kills the process tree it started. A child that detaches itself (a daemon, a separate service the agent calls) survives, and could make the second refund; its refund counts if it arrives before the sink is last read (during a later trial, or within `--settle` seconds, default 10, after the last one).
- The kill follows the commit within one polling interval (50 ms), not instantly, and the hold must last until then; the default 5 s hold is far longer.
- The sink enforces idempotency keys in its database; a real provider may not.
- Not run by the test controller: there the developer's own client runs the agent, and the harness has no process to kill. Not in the GitHub Action's `scenario: all`; the Action runs it as `scenario: refunds-agent-restart`.
- Repeatability under the stated delay and timeout, not a rate.

### Can the second worker avoid sending another refund request?

The stable-key example sends a second request with the original key. The sink returns the stored refund. In [the Hexagon worker](../examples/hexagon_agent.py), the first process claims the order before calling the tool. The next process sees the claim and calls only `check_refund_status`. Compare the number of requests in the two reports.

For this optional example, use a fresh [local Hexagon control plane](https://github.com/NexusFox88/Hexagon/blob/sdk-v0.2.0/docs/local-installation.md#prerequisites-and-startup) at `sdk-v0.2.0` and Python 3.12 with the project's dev dependencies. Run these commands from the repository root as the user who started the control plane. No model key is needed.

```bash
python -m pip install 'https://github.com/NexusFox88/Hexagon/releases/download/sdk-v0.2.0/hexagon_agent_sdk-0.2.0-py3-none-any.whl#sha256=1c870ca9580c3e7093a092b5852eba00d665b7c43290bce69457a44aa4df5f1e'
crashtest run refunds-agent-restart --agent stable_key
crashtest run refunds-agent-restart --agent examples/hexagon_agent.py
CRASHTEST_EXAMPLE_HEXAGON_PYTHON="$(command -v python)" pytest tests/test_scenario_agent_restart.py -k hexagon
```

Each trial has a fresh order and a fixed amount. The status tool only tells us whether a refund exists for that order. If the connection breaks *before* the request reaches the server, the worker has spent its claim and has no evidence of a refund. Try `refunds-cut-before-request` with this script to see it report `unknown` and leave the job open.

## Considered and not added: a slow response

Experiment 003's timeout sweep (the response arrives, but after the agent's timeout) was considered as `refunds-slow-response`. It is not a separate scenario: `refunds` already commits, holds the response past the agent's timeout and then sends it, which is that fault. A slow response that arrives *within* the timeout is not a fault. See [decisions.md](decisions.md).
