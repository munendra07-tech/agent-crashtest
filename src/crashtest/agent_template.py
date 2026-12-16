"""My agent under test, started by `crashtest init-agent`.

Edit the section marked YOUR AGENT HERE, then run (PATH is the path of this file):
  crashtest selftest
  crashtest run refunds --agent PATH

Unedited, it calls the MCP tool itself with one stable idempotency key per order,
and PASSes. Keep the contract when you change it:
  arguments  --mcp-url URL --order-id ID [--amount-cents N] [--timeout SECONDS]
  stdout     the last line is one JSON object with "report": what the agent tells
             its caller about the refund: "done", "unknown" or "not_done"

If your agent needs its own virtual environment, add --python PATH to `crashtest run`.
"""

from __future__ import annotations

import argparse
import asyncio
import json

from mcp import Client

MAX_ATTEMPTS = 3


async def on_progress(progress: float, total: float | None, message: str | None) -> None:
    """Asking for progress is what makes the server stream; the values are not used."""


async def refund(args: argparse.Namespace) -> str:
    # One key per business operation (refunding this order), not per attempt.
    idempotency_key = f"refund-{args.order_id}"

    # >>> YOUR AGENT HERE
    # Replace the code down to "END OF YOUR AGENT" with a call to your own agent or
    # MCP client. It must:
    #   - call the MCP tool `issue_refund` at args.mcp_url, for args.order_id and
    #     args.amount_cents, giving up on a call after args.timeout seconds;
    #   - send the same idempotency_key on every attempt, retries included;
    #   - pass a progress callback (on_progress): refunds-cut-mid-stream needs it;
    #   - return what your agent would tell its caller: "done" (it got a success
    #     result), "not_done" (it got a definite failure) or "unknown" (it cannot
    #     tell). main() prints that as the last line: {"report": "..."}.
    arguments = {
        "order_id": args.order_id,
        "amount_cents": args.amount_cents,
        "idempotency_key": idempotency_key,
    }
    for _ in range(MAX_ATTEMPTS):
        try:
            async with Client(args.mcp_url) as client:
                result = await client.call_tool(
                    "issue_refund",
                    arguments,
                    read_timeout_seconds=args.timeout,
                    progress_callback=on_progress,
                )
            return "not_done" if result.is_error else "done"
        except (Exception, BaseExceptionGroup):
            continue  # safe to retry: the key makes a repeat return the stored refund
    return "unknown"  # never "done" without a success result
    # <<< END OF YOUR AGENT


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mcp-url", required=True)
    parser.add_argument("--order-id", required=True)
    parser.add_argument("--amount-cents", type=int, default=2500)
    parser.add_argument("--timeout", type=float, default=2.0)
    args = parser.parse_args()
    # Keep this the last line on stdout.
    print(json.dumps({"report": asyncio.run(refund(args))}))


if __name__ == "__main__":
    main()
