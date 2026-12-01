# Framework examples

Agents built with an agent framework, each driven by a **scripted model** (plain Python that plays the model), so they run without an API key and give the same result every time. Each follows the agent contract of [`../stable_key_agent.py`](../stable_key_agent.py) and runs under `crashtest run`.

| Framework | Example | Its MCP client | Status |
|---|---|---|---|
| Pydantic AI 2.68.0 | [`pydantic_ai_agent.py`](pydantic_ai_agent.py) | `MCPToolset` (Streamable HTTP) | **verified in CI** (`framework-examples` job, Ubuntu): naive FAIL, stable key PASS |
| LangGraph 1.2.22 | [`langgraph_agent.py`](langgraph_agent.py) | `langchain-mcp-adapters` 0.3.2 (`mcp` 1.30.0) | **verified in CI** (`framework-examples` job, Ubuntu): naive FAIL, stable key PASS |
| OpenAI Agents SDK 0.26.0 | [`openai_agents_agent.py`](openai_agents_agent.py) | `MCPServerStreamableHttp` (`mcp` 2.3.0) | **verified in CI** (`framework-examples` job, Ubuntu): naive FAIL, stable key PASS; also run on Windows by hand, 30 November 2026 |

The OpenAI Agents SDK example needs no OpenAI key: its model is a class implementing the SDK's `Model` interface, and tracing is switched off, so nothing is sent to OpenAI. `REFUND_ERROR_HANDLER=sdk_default` runs it with the SDK's own default error handler, which gives the model only the text "An error occurred while running the tool."; CI checks both handlers (naive FAIL, stable key PASS).

Not included: frameworks whose agents need a model provider and key to run (no scripted-model route was built for them here), such as CrewAI. Issue reports or pull requests with a keyless example are welcome.

## Run one

Install the framework in a Python of its own (it does not need agent-crashtest itself):

```powershell
python -m venv .venv-pydantic-ai
```

```powershell
.venv-pydantic-ai\Scripts\python -m pip install -r examples/frameworks/requirements-pydantic-ai.txt
```

Then, from the environment that has agent-crashtest:

```powershell
crashtest run refunds --agent examples/frameworks/pydantic_ai_agent.py --python .venv-pydantic-ai\Scripts\python.exe
```

`REFUND_KEYING=naive` (in PowerShell, `$env:REFUND_KEYING = "naive"`) makes the scripted model leave out the idempotency key; expect FAIL with a duplicate. The default, `stable_key`, sends `refund-<order id>` on every call; expect PASS. Unset means `stable_key`. Any other value, a typo such as `naiev` included, stops the example with exit code 2 before it connects, so no refund is sent and `crashtest run` reports INCONCLUSIVE with the error; each example prints the settings it chose on stderr. The OpenAI Agents SDK example checks `REFUND_ERROR_HANDLER` (`custom` or `sdk_default`) the same way, and when it cannot report `done` its JSON line carries a `"detail"`: the stage that failed (connect, run or close) with the exception type, or how many tool calls failed.

## What they show, and what they do not

- They exercise the framework's real tool-call path: its MCP client, its timeout, and what it does with the timeout (Pydantic AI raises out of `agent.run`, and the script retries the run; the LangGraph example's tool node and the OpenAI Agents SDK's `failure_error_function` pass the error to the model, which asks again).
- **The OpenAI Agents SDK passes a failed MCP call to the model by default**, as the fixed text "An error occurred while running the tool." (openai-agents 0.26.0, from its source). A model that retries on that text without an idempotency key refunds twice when the first call had committed, which is what the naive variant shows with `REFUND_ERROR_HANDLER=sdk_default` (checked in CI; first reproduced by an independent tester, December 2026).
- **With LangGraph's default tool node** (no `handle_tool_errors=True`), the MCP timeout was not caught: the run raised and the agent stopped. That is in the example's docstring as observed on 25 November 2026, with the versions above; it is not a claim about other versions or configurations.
- **What a green CI check means here.** For the OpenAI Agents SDK, it means: a model that retries the SDK's opaque error without a stable key doubles the refund, and one that sends a stable key does not. It does not mean the SDK, or any real model, is safe. The example's own error handler gives the model only the exception's type, never its message (which can carry URLs or headers), as the SDK's default does.
- The scripted model decides whether to retry and whether a key is sent. The examples show what those choices lead to (two refunds without a key, one with a stable key), not how often a live model makes them. A real model may or may not send one; these examples do not measure model behaviour, only that the harness judges a framework's agent correctly either way.
