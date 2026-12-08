# Framework examples

Agents built with an agent framework, each driven by a **scripted model** (plain Python that plays the model), so they run without an API key and give the same result every time. Each follows the agent contract of [`../stable_key_agent.py`](../stable_key_agent.py) and runs under `crashtest run`.

| Framework | Example | Its MCP client | Status |
|---|---|---|---|
| Pydantic AI 2.68.0 | [`pydantic_ai_agent.py`](pydantic_ai_agent.py) | `MCPToolset` (Streamable HTTP) | **verified in CI** (`framework-examples` job, Ubuntu): naive FAIL, stable key PASS |
| LangGraph 1.2.22 | [`langgraph_agent.py`](langgraph_agent.py) | `langchain-mcp-adapters` 0.3.2 (`mcp` 1.30.0) | **verified in CI** (`framework-examples` job, Ubuntu): naive FAIL, stable key PASS |
| OpenAI Agents SDK 0.26.0 | [`openai_agents_agent.py`](openai_agents_agent.py) | `MCPServerStreamableHttp` (`mcp` 2.3.0) | **verified in CI** (`framework-examples` job, Ubuntu): naive FAIL, stable key PASS; also run on Windows by hand, 30 November 2026 |
| Google ADK 2.16.0 | [`adk_agent.py`](adk_agent.py) | `McpToolset` over Streamable HTTP (`mcp` 2.3.0) | **checked in CI** (`framework-examples` job, Ubuntu): naive FAIL, stable key PASS; first run on Windows by hand, 8 December 2026 |

The OpenAI Agents SDK example needs no OpenAI key: its model is a class implementing the SDK's `Model` interface, and tracing is switched off, so nothing is sent to OpenAI. `REFUND_ERROR_HANDLER=sdk_default` runs it with the SDK's own default error handler, which gives the model only the text "An error occurred while running the tool."; CI checks both handlers (naive FAIL, stable key PASS).

The Google ADK example needs no Gemini key: its model is `ScriptedLlm`, a `BaseLlm` subclass. Two settings matter for the other scenarios:

- **`refunds-cut-mid-stream`:** ADK 2.16.0 keeps its MCP session open after the cut by default (protocol 2025-11-25), so the server never cancels the cut call; it commits after its pause, and a naive retry refunds twice. `ADK_ENABLE_MCP_MODERN_PROTOCOL=1` makes ADK use the newer protocol, where closing the connection cancels the call. A stable key gives one refund either way.
- **`refunds-agent-restart`:** `ADK_SESSION=sqlite` keeps the session on disk, and `ADK_RESUMABLE=1` turns on ADK's `ResumabilityConfig`. A resumed run replays the interrupted tool call; ADK documents this as at-least-once, so without a key a restarted agent can refund twice.

The OpenAI Agents SDK example also takes `REFUND_SDK_RETRIES` (0 to 10, default 0), passed to the SDK as `max_retry_attempts` for MCP calls. With retries on, the SDK resends a timed-out call by itself, before the model sees any error: 2 refunds without a key, 1 with a stable key (8 December 2026). `REFUND_MODEL_RETRY=off` stops the scripted model from asking again, so only the SDK's own resend is counted.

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

`REFUND_KEYING=naive` (in PowerShell, `$env:REFUND_KEYING = "naive"`) makes the scripted model leave out the idempotency key; expect FAIL with a duplicate. The default, `stable_key`, sends `refund-<order id>` on every call; expect PASS. Unset means `stable_key`. Any other value, a typo such as `naiev` included, stops the example with exit code 2 before it connects, so no refund is sent and `crashtest run` reports INCONCLUSIVE with the error; each example prints the settings it chose on stderr. The ADK example checks its `ADK_*` settings the same way. The OpenAI Agents SDK example checks `REFUND_ERROR_HANDLER` (`custom` or `sdk_default`) the same way, and when it cannot report `done` its JSON line carries a `"detail"`: the stage that failed (connect, run or close) with the exception type, or how many tool calls failed.

## A local model with Ollama (community-run)

[`ollama_agent.py`](ollama_agent.py) is different from the examples above: a **real local model** chooses which tool to call, whether to send an idempotency key, whether to retry and what to report. It uses Ollama's native `/api/chat` and the `mcp` client agent-crashtest already installs, so it needs no `--python` and no API key.

**Status: not yet run end to end on a local model.** CI checks only its plumbing, against a stand-in that is not a model (a call without a key must FAIL, one with a key must PASS). If you have a GPU or a faster machine, a run's report is welcome.

```powershell
ollama pull qwen3:4b
```

```powershell
crashtest run refunds --agent examples/frameworks/ollama_agent.py --trials 1 --agent-timeout 600
```

`--agent-timeout` (seconds, default 60) is how long `crashtest run` lets the agent work in one trial. `OLLAMA_MODEL` picks another tool-calling model, and `OLLAMA_BASE_URL` another server.

### Run by hand on 4 December 2026: no run reached a tool call

Setup: `qwen3:4b` (ID `359d7dd4bcda`, 2.5 GB, Q4_K_M), Ollama 0.40.19, Windows 11 Home (10.0.26300), Intel i5-11320H, 16 GB RAM, model on the CPU only, agent-crashtest from source. `crashtest selftest` passed on this machine (naive FAIL, stable key PASS, 3 trials each).

| Script version and command | Observed |
|---|---|
| Earlier version (OpenAI-compatible endpoint, the model's default thinking), `run refunds --trials 3`, default 60 s | **INCONCLUSIVE**, exit 3: all 3 agents stopped at 60 s, 0 refund requests, verdict `stuck` 3 |
| Same version, `--trials 3 --agent-timeout 900` | Stopped by hand after about 13 minutes, still in trial 1; no report. The server log showed the reply past 3,600 tokens and the 4096-token context shifting |
| This version (`think: false`, replies capped at 2048 tokens, 8192 context), `run refunds --trials 1 --agent-timeout 600` | **INCONCLUSIVE**, exit 3: the first reply was cut off at 2048 tokens (5 min 40 s) with no tool call; 0 refund requests, agent reported `unknown`, verdict `in_doubt_surfaced` |

`refunds-cut-before-request` was not run with the model. In direct requests to the model with one refund tool, `think: false`, `think: false` with `/no_think`, and `think: "low"` each used a 600-token cap without a tool call; with `think: false` the reasoning appeared in the reply itself. These observations say nothing about how this model, or any other, handles a lost response: none got that far.

## What they show, and what they do not

- They exercise the framework's real tool-call path: its MCP client, its timeout, and what it does with the timeout (Pydantic AI raises out of `agent.run`, and the script retries the run; the LangGraph example's tool node and the OpenAI Agents SDK's `failure_error_function` pass the error to the model, which asks again).
- **The OpenAI Agents SDK passes a failed MCP call to the model by default**, as the fixed text "An error occurred while running the tool." (openai-agents 0.26.0, from its source). A model that retries on that text without an idempotency key refunds twice when the first call had committed, which is what the naive variant shows with `REFUND_ERROR_HANDLER=sdk_default` (checked in CI; first reproduced by an independent tester, December 2026).
- **With LangGraph's default tool node** (no `handle_tool_errors=True`), the MCP timeout was not caught: the run raised and the agent stopped. That is in the example's docstring as observed on 25 November 2026, with the versions above; it is not a claim about other versions or configurations.
- **What a green CI check means here.** For the OpenAI Agents SDK, it means: a model that retries the SDK's opaque error without a stable key doubles the refund, and one that sends a stable key does not. It does not mean the SDK, or any real model, is safe. The example's own error handler gives the model only the exception's type, never its message (which can carry URLs or headers), as the SDK's default does.
- The scripted model decides whether to retry and whether a key is sent. The examples show what those choices lead to (two refunds without a key, one with a stable key), not how often a live model makes them. A real model may or may not send one; these examples do not measure model behaviour, only that the harness judges a framework's agent correctly either way.
