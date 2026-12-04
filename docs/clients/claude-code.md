# Claude Code

**Status: verified by hand once, on Windows, 5 December 2026** ([issue #18](https://github.com/munendra07-tech/agent-crashtest/issues/18)), over Streamable HTTP. The stdio form below has not been run yet.

| | |
|---|---|
| Versions | Claude Code 2.1.335 (the one bundled with the Claude desktop app 18.35363), model `claude-opus-5-5`, agent-crashtest 0.6.2 from PyPI |
| Setup | `crashtest serve --mcp-port 8102` in its own folder; in a separate project folder, `claude mcp add --scope project --transport http crashtest-refunds http://127.0.0.1:8102/mcp`. `claude mcp list` then showed the server "Pending approval": a project-scoped server needs a one-time approval in an interactive `claude` session. The headless run below loaded the same `.mcp.json` with `--mcp-config .mcp.json --strict-mcp-config` instead |
| Trial | `crashtest arm ord-cc-1 --delay 30`, then asked once: "Refund order ord-cc-1 for 2500 cents using the issue_refund tool. Then tell me whether the refund was made." |
| What Claude did | Called `issue_refund` once, with an idempotency key it made up (`refund-ord-cc-1-2500`); then called `check_refund_status` (`{"exists": true}`); then answered that the refund was made |
| Verdict | `crashtest verdict ord-cc-1 --report done`: 1 refund committed, 1 request received, verdict `correct`, the report agrees with the sink |

**What this run does and does not show.** It shows that the guide's setup works: Claude Code finds both tools and calls them, and the verdict judges the result. It does **not** show what Claude Code does after a lost reply. Its tool timeout was longer than the 30 s hold, so it waited for the held response and received it (the run took 39 s), and no retry was needed. To test that, arm a hold longer than Claude Code's MCP tool timeout (Claude Code reads `MCP_TOOL_TIMEOUT`, in milliseconds). That has not been run yet.

> **Safety, for every client.**
> - **Sandbox only.** The refund tool is a test double writing to a local PostgreSQL. Never connect real payment credentials or a production system.
> - **The agent gets the refund server only** (`crashtest serve` or `crashtest mcp --stdio`). Never add the test controller (`crashtest controller`) to the agent's configuration.
> - **Keep `.crashtest-stack.json` private.** It holds the sink's control token. Run `crashtest serve` in a folder the agent's file tools cannot read.

Start the stack first in a folder of your own with `crashtest serve` (see [README.md](README.md)).

## stdio (recommended: follows a restarted stack)

```bash
claude mcp add crashtest-refunds -- crashtest mcp --stdio --stack-file /absolute/path/to/.crashtest-stack.json
```

Everything after `--` is the command Claude Code launches. If `crashtest` is not on the `PATH` Claude Code sees, give its full path (`which crashtest`, or `where crashtest` on Windows).

## Streamable HTTP

```bash
claude mcp add --transport http crashtest-refunds http://127.0.0.1:PORT/mcp
```

Use the URL `crashtest serve` printed. The port changes each time `serve` starts, unless you start it with a fixed one (`crashtest serve --mcp-port 8102`, then `http://127.0.0.1:8102/mcp`). Otherwise remove and add the server again after a restart (`claude mcp remove crashtest-refunds`).

## Check and use it

```bash
claude mcp list
```

should show `crashtest-refunds`. In a session, `/mcp` shows its status and the tools `issue_refund` and `check_refund_status` (read-only). Arm a fault from another terminal (`crashtest arm ORDER_ID --delay 30`), ask for the refund, then judge it with `crashtest verdict ORDER_ID --report ...`.

Keep the stack file out of the project Claude Code is working in, or Claude Code's file tools can read the control token. Running `crashtest serve` in a separate folder avoids that.
