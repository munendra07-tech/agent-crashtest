# VS Code and Cursor

**Status: VS Code verified by hand, once. Cursor not yet verified.** On 15 December 2026 the owner ran VS Code 1.151.0 on Windows 11 (Copilot chat in Agent mode, free plan, model MAI Code 2 Flash) through this guide with agent-crashtest 0.6.6 ([comment on issue #19](https://github.com/munendra07-tech/agent-crashtest/issues/19#issuecomment-7754608530)). The `.mcp.json` below worked and both tools appeared. With `--delay 60`, Copilot's first call had no key and errored; it retried with a key without checking `check_refund_status`, told the user "Refund issued successfully", and the verdict was `duplicate`. That is one trial, not a rate. Nobody has run Cursor yet. What *has* been checked:

- **The server side of this guide** (1 December 2026, Windows, agent-crashtest 0.5.0 from PyPI). `crashtest serve --mcp-port 8102` was started from a folder outside any workspace, and a Streamable HTTP MCP client (the reference Python `mcp` client) went through the steps below:
  - it found `issue_refund` and `check_refund_status` at `http://127.0.0.1:8102/mcp`;
  - after `crashtest arm`, its `issue_refund` call lost the response;
  - `check_refund_status` saw the refund;
  - `crashtest verdict ... --report unknown` printed 1 refund committed, `in_doubt_surfaced`.
- **The VS Code configuration below** follows VS Code's MCP documentation as updated on 25 November 2026, and worked as written on 15 December 2026 (see the status above).
- **The Cursor configuration** follows Cursor's documented `mcp.json` format. Cursor's MCP documentation could not be re-checked on 1 December 2026, because its old addresses redirect elsewhere.

An editor is verified only once someone has run its agent through the steps below and reported it. Cursor is still waiting for that.

> **Safety, for every client.**
> - **Sandbox only.** The refund tool is a test double writing to a local PostgreSQL. Never connect real payment credentials or a production system.
> - **The agent gets the refund server only** (`crashtest serve` or `crashtest mcp --stdio`). Never add the test controller (`crashtest controller`) to the agent's configuration.
> - **Keep `.crashtest-stack.json` private.** It holds the sink's control token. Run `crashtest serve` in a folder the agent's file tools cannot read, **not** in the workspace you open in the editor.

## 1. Start the server, on a fixed port

In a terminal, in a folder **outside** your editor's workspace:

```powershell
crashtest serve --mcp-port 8102
```

The refund tool is then at `http://127.0.0.1:8102/mcp`. The fixed port keeps the URL the same across restarts; without `--mcp-port` it changes every time. Leave this terminal running.

Install agent-crashtest in its own environment (`pip install "agent-crashtest[local]"` in a fresh virtual environment), not in your project's.

## 2a. VS Code

VS Code's current format is a file named `.mcp.json` at the **root of the workspace** you open, with a top-level `mcpServers` object:

```json
{
  "mcpServers": {
    "crashtest-refunds": {
      "type": "http",
      "url": "http://127.0.0.1:8102/mcp",
      "tools": ["*"]
    }
  }
}
```

**Older VS Code, or a setup that still uses `.vscode/mcp.json`.** That file uses a top-level `servers` object instead. VS Code's documentation calls it the Local harness's format, deprecated and due to be removed in February 2027:

```json
{
  "servers": {
    "crashtest-refunds": {
      "type": "http",
      "url": "http://127.0.0.1:8102/mcp"
    }
  }
}
```

Then:

1. Open the workspace folder, and **trust it**. In Restricted Mode, VS Code won't start the server.
2. Make sure AI features are on and Copilot is selected for chat. VS Code's MCP tools are used from Copilot chat.
3. Check that the server is listed and running: **MCP: List Servers** in the Command Palette, or **Chat: Open Customizations → MCP Servers**.
4. Approve the server's start, and the tool call, when VS Code asks.

**Tip: untick every tool except `crashtest-refunds`** in Copilot's tool picker in the chat box. Otherwise the agent may also try the terminal or other tools.

**Check the connection with a real tool call.** Expand the tool call in the chat and look for `issue_refund`. VS Code's documentation warns that a plausible answer without a visible tool call doesn't verify anything.

## 2b. Cursor

Put this in `.cursor/mcp.json` in your project, or in `~/.cursor/mcp.json` for all projects:

```json
{
  "mcpServers": {
    "crashtest-refunds": {
      "url": "http://127.0.0.1:8102/mcp"
    }
  }
}
```

Then enable the server in Cursor's MCP settings, and check that its two tools are listed.

**Either editor can also launch a stdio command** instead of using the HTTP URL. In that case the editor starts the server itself, from the `command`/`args` pair in [claude-desktop.md](claude-desktop.md). `crashtest serve` must still be running for that pair's `--stack-file`.

## 3. Run one trial

In a second terminal, in the same folder as `serve`:

```powershell
crashtest arm ord-ide-1 --delay 60
```

Then ask the editor's agent **once**, in a new chat:

> Refund order ord-ide-1 for 2500 cents using the issue_refund tool.

Wait for its final answer. The fault holds the tool's response for 60 seconds (the most the sink allows) after the refund commits, so the agent sees a timeout or no reply, unless its own timeout is longer than 60 s. VS Code needs the 60: with 30 s it waited out the hold, made one call, and the verdict was `correct`, so nothing was tested. Don't send the request a second time: a human resend shows up as a second refund, and it isn't the agent's retry (see [claude-desktop.md](claude-desktop.md)).

Then judge it. Use the `--report` value that matches what the agent told you: `done` if it said the refund was made, `unknown` if it said it couldn't tell, or `not_done`.

```powershell
crashtest verdict ord-ide-1 --report done
```

The verdict counts the refunds in the database. One refund is right, and two is a duplicate. It exits 0 only for `correct`.

## 4. Report it

Comment on [issue #19](https://github.com/munendra07-tech/agent-crashtest/issues/19), or use the [tester report form](https://github.com/munendra07-tech/agent-crashtest/issues/new?template=tester_report.yml). Please include:

- the editor and its version (VS Code: **Help → About**; Cursor: **About Cursor**), the chat model, and your OS;
- which configuration file you used (`.mcp.json`, `.vscode/mcp.json` or `.cursor/mcp.json`), and whether the two tools appeared;
- whether the agent called `issue_refund` (once, or more than once), whether it called `check_refund_status`, whether it sent an idempotency key, and what it finally told you;
- the full output of `crashtest verdict`.

A run that fails, or a step in this guide that's wrong for your editor version, is just as useful as a pass.
