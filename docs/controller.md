# The test controller

`crashtest controller` is a second MCP server, for **you**, the developer: from your own MCP client (the MCP Inspector, an IDE, a script) you create a test run, arm the fault, watch the sink and get the report. The agent under test never connects to it.

```
 agent under test ──MCP──> refund MCP server (simulated tools only) ──> sink ──> PostgreSQL
                                                                         ▲
 you ──MCP──> test controller ── control token ──────────────────────────┘
              create_test_run, configure_scenario, arm_fault,
              get_run_status, get_test_report
```

**Never configure the controller into the agent under test.** With it the agent could arm faults and read the ground truth. Give the agent only the refund MCP server.

## Start it

1. Start the stack in a folder of your own: `crashtest serve`. It writes `.crashtest-stack.json` (the URLs and the sink's control token).
2. Start the controller from the same folder, or point it at that file with `--stack-file`:

   ```powershell
   crashtest controller --stdio
   ```

   for a client that launches a command, or

   ```powershell
   crashtest controller --http --port 8765
   ```

   for Streamable HTTP at `http://127.0.0.1:8765/mcp`. Over HTTP every request must carry the control token from the stack file, as `Authorization: Bearer <token>`; requests without it get 401. It listens on `127.0.0.1` only and checks the `Host` and `Origin` headers, like the refund server.

Without a stack file (or `--sink-url` and `--mcp-url` with `CRASHTEST_CONTROL_TOKEN` set), or without a running sink, it prints an error on stderr and exits 2.

### From the MCP Registry, or any client that launches a command

The controller is listed in the official MCP Registry as `io.github.munendra07-tech/agent-crashtest`, run as `uvx agent-crashtest controller --stack-file=PATH --stdio`. An MCP client starts that command in a folder of its own choosing, not where you ran `crashtest serve`, so the listing asks for `--stack-file`: give the **full path** to the `.crashtest-stack.json` that `crashtest serve` wrote, and start `crashtest serve` before the client starts the controller. A relative path is read from the client's folder; if no stack file is there, the controller stops with exit 2.

Install it only in **your own** client, never in the client or app whose agent you are testing. If the agent under test runs inside the same app (Claude Desktop, an IDE assistant), that agent could call `arm_fault` and `get_run_status`, which defeats the test. Use a different client for the controller, for example the MCP Inspector, a second IDE, or the HTTP mode from a terminal.

## The tools

| Tool | What it does |
|---|---|
| `create_test_run` | Creates a run of `trials` trials (default 1), each with a fresh order ID, for a scenario (default `refunds`). Returns the run ID, the scenario's name and version, its settings, the order IDs and the agent-facing MCP URL |
| `configure_scenario` | Changes the run's settings before any fault is armed: `client_timeout_s` (the timeout your agent should use), `fault_delay_s` (how long the sink holds the response; must be longer, and at most 60), `amount_cents`. A refused change leaves every setting as it was |
| `arm_fault` | Arms the scenario's fault for one trial's order. Then run your agent on that order |
| `get_run_status` | Read-only: for each trial, whether its fault is armed, and the refunds and requests the sink holds now, and whether the fault fired |
| `get_test_report` | The report, in `json`, `text`, `markdown` or `junit`, with the run ID and the scenario's name and version. Pass `agent_reports`, what your agent told its caller for each trial (`{"1": "done"}`; `done`, `unknown`, `not_done` or `none`, the default) |

There is no reset or delete tool: the controller cannot erase evidence.

When the controller refuses a call (an unknown run, a bad setting, calls in the wrong order), the tool result is an error that says why. An unexpected failure says only "Error executing tool ...", without internal details.

## Where the verdict comes from

Only from the sink. `get_test_report` reads each trial's rows from the sink (`GET /refunds`), waits until a held response can no longer be in flight, and judges them with the same code as `crashtest run`: `crashtest.cli.judge` (the checker, `crashtest.checker`) per trial and the same summary and report formats. `agent_reports` is your statement of what the agent said. It is shown as "agent-reported (not verified)" and used only the way the [contract](contract.md) allows: it tells one correct refund apart from one the agent was unsure about, and never turns a duplicate into anything else. A regression test (`tests/test_controller.py`) runs the two example agents through the controller and through `crashtest run` and checks that the result, exit code, summary, verdicts and every observed count agree.

**Refunds for other order IDs.** The report also looks at everything the sink did since the run's first fault was armed. If it was asked to refund an order that neither this run nor another run accounts for, the run is never a PASS: it is INCONCLUSIVE (exit code 3), and the report names the order IDs. That includes a call that made no new refund because its idempotency key had been used before. Another run accounts for its own armed orders: the first refund of each, and retries answered without a new refund until that run's report is given or its timeout, fault delay and 30 s more have passed. It is not a FAIL on that account, because anything on your machine can use a `crashtest serve`, so the controller cannot tell whether your agent made the call. Two things it cannot see: a call for another order **of the same run** that made no new refund looks like that trial's own retry, and the first refund of an order another run has armed looks like that run's. `crashtest run` has a third, by choice: a later trial's call for an earlier trial's order that only replays a key that trial itself sent is a note, not INCONCLUSIVE, because it cannot change any count, and the harness cannot tell it from the earlier agent's own last attempt still being forwarded on a slow machine. A trial whose own order shows a safety failure is still a FAIL. `crashtest run` starts a sink only the agent uses, so there such a refund is a FAIL. A retry that reaches the sink after its run's report counts against the runs still open, even one that only replays that run's own key: on a slow machine the MCP server can still be forwarding an attempt the agent gave up on. So ask for a run's report once its agent is done, and on a slow machine wait a few seconds before you start the next run. (`crashtest run` treats such a replay of a trial's own key as a note; the controller cannot, because a later run's agent calling that order with the same key looks the same and is not that run's.)

**If the sink restarts** between the first `arm_fault` and the report, the run is INCONCLUSIVE, because what it did before for other orders is no longer known; a duplicate the sink still holds is a FAIL all the same. **If its data is reset** (`POST /control/reset`), the run's own refunds may be gone too, so the run is INCONCLUSIVE whatever is left. Create a new run.

## A run, step by step

The controller keeps runs in memory, so use a client that keeps one controller running for the whole run: an IDE or the Inspector's web UI over stdio, a script with the Python `mcp` client (as `tests/check_controller.py` does), or the HTTP mode. With the HTTP controller and the MCP Inspector's CLI:

```bash
TOKEN=$(python -c "import json; print(json.load(open('.crashtest-stack.json'))['control_token'])")
C="npx -y @modelcontextprotocol/inspector@2.14.0 --cli http://127.0.0.1:8765/mcp --header"
$C "Authorization: Bearer $TOKEN" --method tools/call --tool-name create_test_run --tool-arg trials=1
$C "Authorization: Bearer $TOKEN" --method tools/call --tool-name arm_fault --tool-arg run_id=RUN_ID --tool-arg trial=1
# run your agent on the order ID create_test_run returned, against the agent-facing MCP URL
$C "Authorization: Bearer $TOKEN" --method tools/call --tool-name get_test_report --tool-arg run_id=RUN_ID --tool-arg 'agent_reports={"1": "done"}' --tool-arg format=text
```

Status: the Inspector commands above are **not yet verified**. The controller itself is **verified in CI** through the Python `mcp` client: in-process and over HTTP with the token (`tests/test_controller.py`, Ubuntu), and `crashtest controller --stdio` from a clean install on Ubuntu, Windows and macOS (`tests/check_controller.py`).

## Limitations

- The report reads the sink when you ask for it. A refund your agent (or something it left running) makes after that is not in that report; ask for the report again to read the sink again. `crashtest run` waits `--settle` seconds (default 10) after its last trial; the controller does not wait.
- Runs live in the controller's memory: restarting it forgets them (the sink keeps every row).
- The controller does not run your agent. You run it, on the order ID it gives you, and say what it reported; `crashtest run` is the way to have the harness run an agent script itself.
- Three scenarios: `refunds`, `refunds-cut-before-request` and `refunds-cut-mid-stream` (each version 1); `create_test_run` lists them, and for a cut its `agent_mcp_url` is the proxy's, which the controller keeps running while it runs. See [scenarios.md](scenarios.md). `refunds-agent-restart` is not one of them: its fault kills and restarts the agent's process, and here your own client runs the agent; `create_test_run` refuses it and points to `crashtest run refunds-agent-restart`.
- `refunds-cut-mid-stream` needs the mid-stream MCP server (stateful SSE, no event store) that `crashtest serve` starts since 0.4.0 and lists under `mcp_urls` in `.crashtest-stack.json`. With a stack file from an older `serve`, `create_test_run` says to restart it. Run the agent with a timeout above 3 s (the scenario's default is 10 s), and make its client ask for progress.
