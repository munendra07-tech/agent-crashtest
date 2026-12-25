# Which tool for which question

A short guide for developers deciding whether `agent-crashtest` fits what they need, and what to use alongside it or instead. It describes each tool by the question it answers, not by quality. The research projects below were read on 16 November 2026, so check them again before relying on details; the sources and what was and wasn't read are in [related-work.md](related-work.md).

## The question `agent-crashtest` answers

> When a refund tool's response is lost, or the connection drops before or during the call, does my agent refund once, twice, or not at all, and does it tell the truth about it?

It answers from the database that holds the refunds, not from what the agent says. Its scope is narrow: one simulated refund tool over MCP and four faults (`refunds`, `refunds-cut-before-request`, `refunds-cut-mid-stream`, `refunds-agent-restart`). See [scenarios.md](scenarios.md) and the README's limitations.

## Side by side

| Tool or approach | Question it answers | Injects faults? | Judges the outcome? | Where it fits |
|---|---|---|---|---|
| **agent-crashtest** | Does my agent duplicate, or wrongly report, a refund after a lost response or a cut connection? | Yes: three MCP transport faults and a restart of the agent's process | Yes: counts refunds in its own sink (PASS, WARN, FAIL, INCONCLUSIVE) | Your own agent or MCP client, locally or in CI, in minutes |
| **[MCP Inspector](https://github.com/modelcontextprotocol/inspector)** | Does my MCP server list and run its tools correctly? | No | No: you look at the responses | Building or debugging an MCP server by hand |
| **A generic network fault proxy** (for example [Toxiproxy](https://github.com/Shopify/toxiproxy)) | What happens to my system when a connection is slow, cut or refused? | Yes, at TCP level, for any service | No: you bring your own check of what happened | Fault testing across your whole stack; you write the oracle and the scenario |
| **Unit tests with a mocked tool** | Does my retry code do what I wrote? | Only what you mock | Only what you assert | Fast checks of your own logic; they don't show what a real transport or server does |
| **Durable execution engines** (Temporal, DBOS, LangGraph checkpoints) | How do I make a workflow survive crashes and resume? | No: they are runtimes, not testers | No | Production reliability. Our experiments found they move the duplicate-effect window but don't close it without an enforced key ([comparison](comparison-langgraph-dbos.md)) |
| **[Resume Means Resume](https://arxiv.org/abs/2608.03836)** and `remit-contract` | Do agent frameworks run a completed effect again after a crash and resume? | Yes: exceptions and process kills | Yes: a local effect ledger | Research on framework persistence (LangGraph in depth); not MCP or transport faults |
| **[UndoBench](https://github.com/tradertanmay/undobench)** | How well do agents and recovery strategies recover multi-step enterprise workflows after faults? | Yes: transport faults through a proxy | Yes: a benchmark score per strategy | Comparing models and recovery strategies across 36 workflows; a benchmark, not a check of your own agent |

## Choosing

- **You have an agent or MCP client that calls tools with side effects, and you want a yes or no on retry safety:** use `agent-crashtest`. Start with `crashtest selftest`, then `crashtest run refunds --agent your_agent.py`, then the two cut scenarios.
- **You're building an MCP server and want to see that its tools work:** use MCP Inspector. `agent-crashtest` tests the client side, not your server.
- **You need faults across many services, or effects other than a refund:** use a fault proxy such as Toxiproxy and write your own check of the outcome. `agent-crashtest` shows the pattern for that check: count the effects where they are made, not what the caller reports.
- **You're choosing a durable engine:** read its documentation on side effects, then test the combination. An engine plus an idempotency key enforced where the effect is made held in every case we ran; an engine alone did not.
- **You're researching recovery across frameworks or models:** Resume Means Resume and UndoBench go much wider than this tool.

## What `agent-crashtest` does not do

- It doesn't test your real payment provider, your MCP server, or effects other than its own simulated refund.
- Its one crash test (`refunds-agent-restart`) kills the agent's process after the refund committed and starts it again. It doesn't test crashes at other points inside your agent (the experiments in [research.md](research.md) did).
- It doesn't measure how often a model changes a tool's arguments when it retries.
- It doesn't benchmark or rank agents: each run is a repeatable check of one configuration, with a small number of trials.

Corrections are welcome: if a description of another tool here is out of date or wrong, please open an issue.
