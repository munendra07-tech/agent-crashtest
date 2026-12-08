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
it. A green CI check for this example means: a model that retries this opaque error
without a stable key doubles the refund, and one that sends a stable key does not.
It does not mean the SDK, or any real model, is safe.

The MCP client's `client_session_timeout_seconds` is the timeout under test. When a
call times out, the SDK does not raise out of the run: the server's
`failure_error_function` turns the error into the tool's output, and the model sees
it. With `failure_error_function=None` the error raises out of the run instead
(checked in the openai-agents 0.26.0 source, 30 November 2026).

The environment variable REFUND_ERROR_HANDLER chooses that function:
  custom (default)  `tool_error` below: the output starts with ERROR_PREFIX and gives
                    the exception's type only, never its message, which can carry
                    URLs, headers or other details a model should not see (the
                    SDK's default leaves it out for the same reason)
  sdk_default       the SDK's own default, which gives the model only the fixed text
                    "An error occurred while running the tool." (SDK_DEFAULT_ERROR)
The scripted model treats either as a failed call; the results are the same.

Both variables are checked before anything else runs: unset means the default, and
any other value than those listed (a typo such as "naiev" or "sdk-default", or an
empty value) stops the script with exit code 2 before it connects or sends a
refund, so a misspelt setting cannot quietly run the other configuration. The
chosen settings are printed on stderr.

When the agent cannot tell the caller "done", its JSON line also carries "detail":
which stage failed (connect, run or close) and the exception's type, or how many
tool calls failed. Exception messages are left out, so nothing secret is printed.

The environment variable REFUND_KEYING chooses what the scripted model sends,
because `crashtest run` passes only the standard agent arguments:
  stable_key (default)  idempotency_key "refund-<order id>" on every call: PASS
  naive                 no key: the repeated call refunds again: FAIL (a duplicate)

Two more variables test the SDK's own retry instead of the model's (December 2026):
  REFUND_SDK_RETRIES  (default 0) passed as `max_retry_attempts` to
                      MCPServerStreamableHttp: how often the SDK itself resends a
                      failed call_tool. 0 is the SDK's default and this example's
                      earlier behaviour. A whole number from 0 to 10.
  REFUND_MODEL_RETRY  on (default)  the scripted model asks again after a failure
                      off           it asks once; after a failure it answers
                                    "unknown", so every extra tools/call request
                                    is the SDK's
The script logs on stderr how many times the scripted model asked for issue_refund.
When either variable is not its default, it also counts the MCP client's call_tool
requests (`mcp.ClientSession.call_tool`, shared and isolated sessions alike) and puts
both counts in the JSON line's "detail", so a resend by the SDK can be told from a
new call by the model.

Same contract as examples/stable_key_agent.py: --mcp-url, --order-id,
--amount-cents, --timeout; the last stdout line is {"report": ...}.
Pinned and checked in CI with openai-agents==0.26.0.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections.abc import AsyncIterator, Mapping
from typing import Any

import mcp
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
SETTINGS = {
    "REFUND_KEYING": ("stable_key", ("stable_key", "naive")),
    "REFUND_ERROR_HANDLER": ("custom", ("custom", "sdk_default")),
    "REFUND_MODEL_RETRY": ("on", ("on", "off")),
}
SDK_RETRIES = ("REFUND_SDK_RETRIES", "0", tuple(str(n) for n in range(11)))
ERROR_PREFIX = "TOOL CALL FAILED: "
SDK_DEFAULT_ERROR = "An error occurred while running the tool."


def _failed(output: str) -> bool:
    return output.startswith(ERROR_PREFIX) or output.startswith(SDK_DEFAULT_ERROR)


def tool_error(context: Any, error: Exception) -> str:
    """What the model sees when an MCP call fails (here: the client's timeout).

    The exception's type only: its message can carry URLs, headers or other details
    that should not reach a model (a reviewer's point, December 2026).
    """
    return f"{ERROR_PREFIX}{type(error).__name__}"


def _message(text: str) -> ResponseOutputMessage:
    return ResponseOutputMessage(
        id="msg-scripted",
        type="message",
        role="assistant",
        status="completed",
        content=[ResponseOutputText(type="output_text", text=text, annotations=[])],
    )


def settings(environ: Mapping[str, str] = os.environ) -> dict[str, str]:
    """REFUND_KEYING and REFUND_ERROR_HANDLER: the default when unset, else a listed value.

    Raises ValueError naming the variable, the value and the accepted values.
    """
    chosen = {}
    for name, (default, accepted) in SETTINGS.items():
        value = environ.get(name, default)
        if value not in accepted:
            raise ValueError(
                f"{name}={value!r} is not supported; use one of: "
                f"{', '.join(accepted)} (unset means {default})"
            )
        chosen[name] = value
    name, default, accepted = SDK_RETRIES
    value = environ.get(name, default)
    if value not in accepted:
        raise ValueError(
            f"{name}={value!r} is not supported; use a whole number from 0 to 10 "
            f"(unset means {default})"
        )
    chosen[name] = value
    return chosen


def _kind(exc: BaseException) -> str:
    """The exception's type, and inside an exception group the first inner one's."""
    name = type(exc).__name__
    if isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        name = f"{name}({_kind(exc.exceptions[0])})"
    # The SDK wraps the client's error (raise ... from, or raised while handling it).
    cause = exc.__cause__ or (None if exc.__suppress_context__ else exc.__context__)
    if cause is not None:
        name = f"{name}, caused by {_kind(cause)}"
    return name


class ScriptedModel(Model):
    """Plays the model: call issue_refund until one call succeeds, then say done."""

    def __init__(self, arguments: dict[str, Any], retry: bool = True) -> None:
        self.arguments = arguments
        self.retry = retry
        self.failed_calls = 0
        self.refund_requests = 0  # how often this model asked for issue_refund

    async def get_response(self, system_instructions, input, *args: Any, **kwargs: Any):  # noqa: A002
        items = input if isinstance(input, list) else []
        results = [
            str(i.get("output", ""))
            for i in items
            if isinstance(i, dict) and i.get("type") == "function_call_output"
        ]
        self.failed_calls = sum(_failed(r) for r in results)
        if results and not _failed(results[-1]):
            output: list[Any] = [_message("done")]
        elif len(results) >= MAX_CALLS or (results and not self.retry):
            output = [_message("unknown")]  # never "done" without a success result
        else:
            self.refund_requests += 1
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


async def refund(args: argparse.Namespace, chosen: dict[str, str]) -> dict[str, str]:
    """The agent's JSON line: its report, and on anything but "done" a detail."""
    arguments: dict[str, Any] = {"order_id": args.order_id, "amount_cents": args.amount_cents}
    if chosen["REFUND_KEYING"] == "stable_key":
        arguments["idempotency_key"] = f"refund-{args.order_id}"
    set_tracing_disabled(True)  # no trace export: there is no key, and nothing leaves the machine
    handler: dict[str, Any] = {}
    if chosen["REFUND_ERROR_HANDLER"] == "custom":
        handler["failure_error_function"] = tool_error
    server = MCPServerStreamableHttp(
        {"url": args.mcp_url},
        client_session_timeout_seconds=args.timeout,
        max_retry_attempts=int(chosen["REFUND_SDK_RETRIES"]),
        **handler,
    )
    print(
        f"openai_agents_agent: client_session_timeout_seconds="
        f"{server.client_session_timeout_seconds}, max_retry_attempts={server.max_retry_attempts}",
        file=sys.stderr,
    )
    model = ScriptedModel(arguments, retry=chosen["REFUND_MODEL_RETRY"] == "on")
    diagnostics = chosen["REFUND_SDK_RETRIES"] != "0" or chosen["REFUND_MODEL_RETRY"] == "off"
    sent = _count_client_calls() if diagnostics else None
    out: dict[str, str] = {}
    try:
        out = await _run(server, model)
        return out
    finally:
        counts = f"model issue_refund calls: {model.refund_requests}"
        if sent is not None:
            counts += f"; MCP client call_tool requests: {sent[0]}"
            if out:
                out["detail"] = "; ".join(x for x in (counts, out.get("detail")) if x)
        print(f"openai_agents_agent: {counts}", file=sys.stderr)


def _count_client_calls() -> list[int]:
    """Count every ClientSession.call_tool (each is one tools/call request attempt)."""
    sent = [0]
    original = mcp.ClientSession.call_tool

    async def counted(self: Any, *args: Any, **kwargs: Any) -> Any:
        sent[0] += 1
        return await original(self, *args, **kwargs)

    mcp.ClientSession.call_tool = counted  # type: ignore[method-assign]
    return sent


async def _run(server: MCPServerStreamableHttp, model: ScriptedModel) -> dict[str, str]:
    stage = "connect"
    try:
        async with server:
            stage = "run"
            agent = Agent(
                name="refunds",
                instructions="Refund the order once.",
                model=model,
                mcp_servers=[server],
            )
            result = await Runner.run(agent, "Refund this order once.", max_turns=MAX_CALLS + 2)
            stage = "close"
    except (Exception, BaseExceptionGroup) as exc:
        if stage == "close":  # the run finished; only closing the MCP session failed
            answer = str(result.final_output)
        else:
            return {"report": "unknown", "detail": f"{stage} failed: {_kind(exc)}"}
    else:
        answer = str(result.final_output)
    out = {"report": answer if answer in ("done", "unknown") else "not_done"}
    if out["report"] != "done" and model.failed_calls:
        out["detail"] = f"issue_refund failed {model.failed_calls} time(s); the model gave up"
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mcp-url", required=True)
    parser.add_argument("--order-id", required=True)
    parser.add_argument("--amount-cents", type=int, default=2500)
    parser.add_argument("--timeout", type=float, default=2.0)
    args = parser.parse_args()
    try:
        chosen = settings()
    except ValueError as exc:
        print(f"openai_agents_agent: {exc}", file=sys.stderr)
        sys.exit(2)  # before any connection, so no refund request is sent
    print(
        "openai_agents_agent: " + ", ".join(f"{k}={v}" for k, v in chosen.items()),
        file=sys.stderr,
    )
    print(json.dumps(asyncio.run(refund(args, chosen))))


if __name__ == "__main__":
    main()
