"""An OpenAI Agents SDK agent under test, with a scripted model: no API key, no network model.

    crashtest run refunds --agent examples/frameworks/openai_agents_agent.py \
        --python PATH/TO/A/PYTHON/WITH/openai-agents

The agent is the SDK's `Agent`, run by `Runner.run`, with the refund tool loaded
through the SDK's own MCP client (`MCPServerStreamableHttp`). Its model is
`ScriptedModel`, a few lines of Python that implement the SDK's `Model` interface
and play the model: it asks for `issue_refund`; when the tool call fails, it asks
for the same call again; once a call succeeds it answers "done". Nothing here calls
OpenAI or any other model provider, and tracing is switched off, so it runs without
a key and sends nothing anywhere.

The scripted model *chooses* to retry. The example shows what that choice leads to
(two refunds without a key, one with a stable key), not how often a live model makes
it.

The MCP client's `client_session_timeout_seconds` is the timeout under test. When a
call times out, the SDK does not raise out of the run: the server's
`failure_error_function` turns the error into the tool's output, and the model sees
it. With `failure_error_function=None` the error raises out of the run instead
(checked in the openai-agents 0.26.0 source, 30 November 2026).

The environment variable REFUND_ERROR_HANDLER chooses that function:
  custom (default)  `tool_error` below: the output starts with ERROR_PREFIX and names
                    the exception
  sdk_default       the SDK's own default, which gives the model only the fixed text
                    "An error occurred while running the tool." (SDK_DEFAULT_ERROR)
The scripted model treats either as a failed call; the results are the same.

The environment variable REFUND_KEYING chooses what the scripted model sends,
because `crashtest run` passes only the standard agent arguments:
  stable_key (default)  idempotency_key "refund-<order id>" on every call: PASS
  naive                 no key: the repeated call refunds again: FAIL (a duplicate)

Same contract as examples/stable_key_agent.py: --mcp-url, --order-id,
--amount-cents, --timeout; the last stdout line is {"report": ...}.
Pinned and checked in CI with openai-agents==0.26.0.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from collections.abc import AsyncIterator
from typing import Any

from agents import Agent, Runner, set_tracing_disabled
from agents.items import ModelResponse
from agents.mcp import MCPServerStreamableHttp
from agents.models.interface import Model
from agents.usage import Usage
from openai.types.responses import (
    ResponseFunctionToolCall,
    ResponseOutputMessage,
    ResponseOutputText,
)

MAX_CALLS = 3
ERROR_PREFIX = "TOOL CALL FAILED: "
SDK_DEFAULT_ERROR = "An error occurred while running the tool."


def _failed(output: str) -> bool:
    return output.startswith(ERROR_PREFIX) or output.startswith(SDK_DEFAULT_ERROR)


def tool_error(context: Any, error: Exception) -> str:
    """What the model sees when an MCP call fails (here: the client's timeout)."""
    return f"{ERROR_PREFIX}{type(error).__name__}: {error}"


def _message(text: str) -> ResponseOutputMessage:
    return ResponseOutputMessage(
        id="msg-scripted",
        type="message",
        role="assistant",
        status="completed",
        content=[ResponseOutputText(type="output_text", text=text, annotations=[])],
    )


class ScriptedModel(Model):
    """Plays the model: call issue_refund until one call succeeds, then say done."""

    def __init__(self, arguments: dict[str, Any]) -> None:
        self.arguments = arguments

    async def get_response(self, system_instructions, input, *args: Any, **kwargs: Any):  # noqa: A002
        items = input if isinstance(input, list) else []
        results = [
            str(i.get("output", ""))
            for i in items
            if isinstance(i, dict) and i.get("type") == "function_call_output"
        ]
        if results and not _failed(results[-1]):
            output: list[Any] = [_message("done")]
        elif len(results) >= MAX_CALLS:
            output = [_message("unknown")]  # never "done" without a success result
        else:
            output = [
                ResponseFunctionToolCall(
                    type="function_call",
                    id=f"fc-{len(results)}",
                    call_id=f"call-{len(results)}",
                    name="issue_refund",
                    arguments=json.dumps(self.arguments),
                    status="completed",
                )
            ]
        return ModelResponse(output=output, usage=Usage(), response_id=None)

    def stream_response(self, *args: Any, **kwargs: Any) -> AsyncIterator[Any]:
        raise NotImplementedError("this example runs without streaming")


async def refund(args: argparse.Namespace) -> str:
    arguments: dict[str, Any] = {"order_id": args.order_id, "amount_cents": args.amount_cents}
    if os.environ.get("REFUND_KEYING", "stable_key") != "naive":
        arguments["idempotency_key"] = f"refund-{args.order_id}"
    set_tracing_disabled(True)  # no trace export: there is no key, and nothing leaves the machine
    handler: dict[str, Any] = {}
    if os.environ.get("REFUND_ERROR_HANDLER", "custom") != "sdk_default":
        handler["failure_error_function"] = tool_error
    server = MCPServerStreamableHttp(
        {"url": args.mcp_url}, client_session_timeout_seconds=args.timeout, **handler
    )
    try:
        async with server:
            agent = Agent(
                name="refunds",
                instructions="Refund the order once.",
                model=ScriptedModel(arguments),
                mcp_servers=[server],
            )
            result = await Runner.run(agent, "Refund this order once.", max_turns=MAX_CALLS + 2)
    except (Exception, BaseExceptionGroup):
        return "unknown"
    answer = str(result.final_output)
    return answer if answer in ("done", "unknown") else "not_done"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mcp-url", required=True)
    parser.add_argument("--order-id", required=True)
    parser.add_argument("--amount-cents", type=int, default=2500)
    parser.add_argument("--timeout", type=float, default=2.0)
    args = parser.parse_args()
    print(json.dumps({"report": asyncio.run(refund(args))}))


if __name__ == "__main__":
    main()
