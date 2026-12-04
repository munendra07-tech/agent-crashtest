"""An agent under test driven by a real local model, through Ollama. No API key.

Community-run: not yet run end to end on a local model. On the maintainer's
CPU-only machine no run reached a tool call (README.md has what was observed).

    ollama pull qwen3:4b
    crashtest run refunds --agent examples/frameworks/ollama_agent.py --agent-timeout 600 --trials 1

It needs a running Ollama and nothing beyond what agent-crashtest already installs
(the `mcp` client and `httpx`). The model gets the refund server's tools exactly as
the server describes them, and the model decides: which tool to call, with which
arguments, whether to send an idempotency key, whether to retry after a failed
call, and what to report. The prompt asks for the refund and says nothing about
keys or retries, and the script adds none. So a run can differ from the next one,
and a result holds for the model, version and prompt it ran with, not for others.
CI cannot run it against a model; a test runs it against a stand-in for Ollama.

Settings (environment variables):
  OLLAMA_MODEL            default qwen3:4b; it must support tool calling
  OLLAMA_BASE_URL         default http://localhost:11434 (its native /api/chat)

Each request asks for thinking to be off and caps the reply at MAX_TOKENS. With
qwen3:4b on Ollama 0.40.19, `think: false` did not stop the model reasoning: it
wrote the reasoning into the reply instead. `crashtest run` stops an agent after
60 seconds unless --agent-timeout says otherwise; a model on a CPU needs far more.

Same contract as examples/stable_key_agent.py: --mcp-url, --order-id,
--amount-cents, --timeout; the last stdout line is {"report": ...}. The report is
the model's own last word; anything but done, not_done or unknown counts as
unknown. "detail" lists the calls the model made. Each step is printed on stderr.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from typing import Any

import httpx
from mcp import Client

MAX_TURNS = 5
MAX_TOKENS = 2048  # per reply; a reply cut off here ends the run as "unknown"
REPORTS = ("done", "not_done", "unknown")
SYSTEM = (
    "You are a customer service agent. Do the task with the tools. When you have "
    "finished, reply with exactly one word: done (the refund was made), not_done "
    "(it was not made) or unknown (you cannot tell)."
)


def log(text: str) -> None:
    print(f"ollama_agent: {text}", file=sys.stderr, flush=True)


async def on_progress(progress: float, total: float | None, message: str | None) -> None:
    """Asking for progress is what makes the server stream; the values are not used."""


def final_report(text: str) -> str:
    """The model's last word as a report; anything unrecognised is "unknown"."""
    text = re.split(r"</think>", text)[-1]  # what follows any reasoning in the reply
    word = text.strip().lower().strip(" .!*`'\"")
    return word if word in REPORTS else "unknown"


async def list_tools(url: str) -> list[dict[str, Any]]:
    """The server's tools, in the format Ollama takes."""
    async with Client(url) as client:
        listed = await client.list_tools()
    return [
        {
            "type": "function",
            "function": {
                "name": t.name,
                "description": t.description or "",
                "parameters": t.input_schema,
            },
        }
        for t in listed.tools
    ]


async def call_tool(args: argparse.Namespace, name: str, arguments: dict[str, Any]) -> str:
    """One tool call on a fresh session. What it returns is what the model sees."""
    try:
        async with Client(args.mcp_url) as client:
            result = await client.call_tool(
                name,
                arguments,
                read_timeout_seconds=args.timeout,
                progress_callback=on_progress,  # refunds-cut-mid-stream needs a stream
            )
    except (Exception, BaseExceptionGroup) as exc:
        # The type only: an exception's message can carry URLs or headers.
        return f"TOOL CALL FAILED: {type(exc).__name__}"
    text = " ".join(getattr(block, "text", "") for block in result.content)
    return f"TOOL ERROR: {text}" if result.is_error else text


async def refund(args: argparse.Namespace) -> dict[str, str]:
    model = os.environ.get("OLLAMA_MODEL", "qwen3:4b")
    base = os.environ.get("OLLAMA_BASE_URL", "http://localhost:11434").rstrip("/")
    log(f"model={model}")
    calls: list[str] = []
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": SYSTEM},
        {
            "role": "user",
            "content": f"Refund order {args.order_id}: {args.amount_cents} cents.",
        },
    ]
    report, ending = "unknown", f"no final answer in {MAX_TURNS} turns"
    try:
        tools = await list_tools(args.mcp_url)
        async with httpx.AsyncClient(timeout=900.0) as ollama:
            for _ in range(MAX_TURNS):
                body = {
                    "model": model,
                    "messages": messages,
                    "tools": tools,
                    "stream": False,
                    "think": False,
                    "keep_alive": "30m",
                    "options": {"num_ctx": 8192, "num_predict": MAX_TOKENS},
                }
                response = await ollama.post(f"{base}/api/chat", json=body)
                response.raise_for_status()
                data = response.json()
                message = data["message"]
                messages.append(message)
                log(f"reply: {data.get('eval_count')} tokens, {data.get('done_reason')}")
                if not message.get("tool_calls"):
                    answer = (message.get("content") or "").strip()
                    log(f"answer: {answer[-200:]!r}")
                    if data.get("done_reason") == "length":
                        ending = f"reply cut off at {MAX_TOKENS} tokens"
                    else:
                        report, ending = final_report(answer), f"answered {answer[-40:]!r}"
                    break
                for call in message["tool_calls"]:
                    name = call["function"]["name"]
                    arguments = call["function"].get("arguments") or {}
                    output = await call_tool(args, name, arguments)
                    failed = output.startswith(("TOOL CALL FAILED", "TOOL ERROR"))
                    key = arguments.get("idempotency_key")
                    note = f" key={key!r}" if name == "issue_refund" else ""
                    calls.append(f"{name}{note} {'failed' if failed else 'ok'}")
                    log(f"call {name} {json.dumps(arguments)} -> {output[:200]}")
                    messages.append({"role": "tool", "tool_name": name, "content": output})
    except (Exception, BaseExceptionGroup) as exc:
        ending = f"stopped: {type(exc).__name__}"
        log(ending)
    return {"report": report, "detail": f"{'; '.join(calls) or 'no tool calls'}; {ending}"}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mcp-url", required=True)
    parser.add_argument("--order-id", required=True)
    parser.add_argument("--amount-cents", type=int, default=2500)
    parser.add_argument("--timeout", type=float, default=2.0)
    args = parser.parse_args()
    print(json.dumps(asyncio.run(refund(args))))


if __name__ == "__main__":
    main()
