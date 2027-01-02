# Which tool for which question

A short guide for developers deciding whether `agent-crashtest` fits what they need, and what to use alongside it or instead. It describes each tool by the question it answers, not by quality. The two research projects were read on 16 November 2026 ([related-work.md](related-work.md) says what was and wasn't read); the UndoBench row and the MCP Inspector row were checked again on 2 January 2027. The four tools marked "read 2 January 2027" were read on that date: code and docs, nothing installed or run. The other rows are general descriptions. All of these change, so check them again before relying on details.

## The question `agent-crashtest` answers

> When a refund tool's response is lost, the connection drops before or during the call, or the agent is killed after the refund commits, does my agent refund once, twice, or not at all, and does it tell the truth about it?

It answers from the database that holds the refunds, not from what the agent says. Its scope is narrow: one simulated refund tool over MCP and four faults (`refunds`, `refunds-cut-before-request`, `refunds-cut-mid-stream`, `refunds-agent-restart`). See [scenarios.md](scenarios.md) and the README's limitations.

## Side by side

| Tool or approach | Question it answers | Injects faults? | Judges the outcome? | Where it fits |
|---|---|---|---|---|
| **[agent-crashtest](https://github.com/munendra07-tech/agent-crashtest)** | Does my agent duplicate, or wrongly report, a refund after a lost response, a cut connection or a restart? | Yes: a lost reply, two kinds of cut connection, and a restart of the agent's process | Yes: counts refunds in its own sink (PASS, WARN, FAIL, INCONCLUSIVE) | Your own agent or MCP client, locally or in CI, in minutes |
| **[mcpfault](https://github.com/susmitbanerjee/mcpfault)** (read 2 January 2027) | What does my agent do when calls to my MCP tools fail, and how often does it break my rules? | Yes: errors, lost responses, delays, hangs, changed results and disconnects, on the tools you pick | Yes: your rules over the calls its proxy recorded and over the agent's answer, and your own check commands, as a rate over many runs | Your own agent and your own MCP server (stdio or HTTP), any effect. No release yet: build it from a clone with Go 1.25 or later |
| **[Faultline](https://github.com/1SS28/faultline)**, its MCP proxy (read 2 January 2027) | What is really on an MCP server after my agent's calls to it are broken? | Yes: a timeout before or after the write, rate limits, malformed or stale answers, planted text | Yes: asks the server's own read tools and counts matches against your limits, and can check what the agent did. A planned fault that never fired fails the run (stale answers are exempt) | Any MCP server (stdio or HTTP), yours or not, with a test account. The proxy is not on npm yet: run it from a clone |
| **[harness-tester](https://github.com/MrKuros/harness-tester)** (read 2 January 2027) | Does the program around the model survive errors, lost replies and kills? | Yes: errors, lost replies, kills with a restart, Ctrl-C | Yes: checks what its fake services did, and saves a failing case you can replay | Your program with a fake model and fake services (HTTP or MCP), with no API key. Tested on Linux; its docs say macOS should work, and to use WSL on Windows |
| **[agent-fault-check](https://github.com/evhu-dev/agent-fault-check)** (read 2 January 2027) | Does my agent write twice to my HTTP API when a reply fails? | Yes: a failure after or before the write, and malformed replies | Yes: your own count query on PostgreSQL, and call limits; a fault that never fired fails the run | HTTP tool APIs with a disposable PostgreSQL database. Ready-made builds for Linux and macOS, and Docker images; on Windows, build it from source. We found no MCP support. Free: up to 3 scenarios per run, console output. Paid: Redis and HTTP state checks, JUnit and SARIF reports |
| **[MCP Inspector](https://github.com/modelcontextprotocol/inspector)** | Does my MCP server list and run its tools correctly? | No | Partly: its command line can fail a CI job on a tool error, a schema problem or a load limit. It doesn't check side effects | Building, debugging or checking an MCP server, by hand or in CI |
| **A generic network fault proxy** (for example [Toxiproxy](https://github.com/Shopify/toxiproxy)) | What happens to my system when a connection is slow, cut or refused? | Yes, at TCP level, for any service | No: you bring your own check of what happened | Fault testing across your whole stack; you write the oracle and the scenario |
| **Unit tests with a mocked tool** | Does my retry code do what I wrote? | Only what you mock | Only what you assert | Fast checks of your own logic; they don't show what a real transport or server does |
| **Durable execution engines** (Temporal, DBOS, LangGraph checkpoints) | How do I make a workflow survive crashes and resume? | No: they are runtimes, not testers | No | Production reliability. In our experiments, LangGraph and DBOS moved the duplicate-effect window but didn't close it without an enforced key; we didn't test Temporal ([comparison](comparison-langgraph-dbos.md)) |
| **[Resume Means Resume](https://arxiv.org/abs/2608.03836)** and `remit-contract` | Do agent frameworks run a completed effect again after a crash and resume? | Yes: exceptions and process kills | Yes: a local effect ledger | Research on how five frameworks save and resume work; not MCP or transport faults |
| **[UndoBench](https://github.com/tradertanmay/undobench)** | How well do agents and recovery strategies recover multi-step enterprise workflows after faults? | Yes: transport faults through a proxy | Yes: checks the final state and every committed change, including duplicates, and reports rates | Comparing agents, models and recovery strategies across 36 workflows. You can plug in your own agent through its adapter |

## Choosing

- **You want a quick check of how your agent or MCP client retries, and a ready-made fake refund tool is close enough to yours:** use `agent-crashtest`. There is no server to set up and no check to write. Start with `crashtest selftest`, then `crashtest run refunds --agent your_agent.py`, then the two cut scenarios and `refunds-agent-restart`.
- **You're building an MCP server and want to see that its tools work:** use MCP Inspector. `agent-crashtest` tests the client side, not your server.
- **You want faults on your own MCP server, or effects other than a refund:** [mcpfault](https://github.com/susmitbanerjee/mcpfault) or [Faultline](https://github.com/1SS28/faultline) is the better choice. Both sit between your agent and your server. mcpfault also lints the server's tools for what makes a retry unsafe; Faultline also offers stale answers and planted text.
- **You want to test your agent framework or your own loop without paying for a model, or to get a small replayable case for each failure:** [harness-tester](https://github.com/MrKuros/harness-tester) is the better choice. Your program has to take its task and addresses from the tester, and your real model's decisions are not tested. It also publishes results for nine agent frameworks and coding agents.
- **Your tools are HTTP APIs, not MCP:** [agent-fault-check](https://github.com/evhu-dev/agent-fault-check) is the better choice, if you can check the result in a test PostgreSQL database. `agent-crashtest` doesn't test HTTP tools.
- **You need faults across many services:** use a fault proxy such as Toxiproxy and write your own check of the outcome. `agent-crashtest` shows the pattern for that check: count the effects where they are made, not what the caller reports.
- **You're choosing a durable engine:** read its documentation on side effects, then test the combination. An engine plus an enforced idempotency key derived from the business operation held in every case we ran; an engine alone did not, and a key taken from the model's tool-call ID failed in one LangGraph mode ([comparison](comparison-langgraph-dbos.md)).
- **You're researching recovery across frameworks or models:** Resume Means Resume and UndoBench go much wider than this tool.

## What `agent-crashtest` does not do

- It doesn't test your real payment provider, your MCP server, or effects other than its own simulated refund.
- Its one crash test (`refunds-agent-restart`) kills the agent's process after the refund committed and starts it again. It doesn't test crashes at other points inside your agent (the experiments in [research.md](research.md) did).
- It doesn't measure how often a model changes a tool's arguments when it retries.
- It doesn't benchmark or rank agents: each run is a repeatable check of one configuration, with a small number of trials.

Corrections are welcome: if a description of another tool here is out of date or wrong, please open an issue.
