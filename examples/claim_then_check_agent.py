"""Claim a fresh test order before sending one refund request.

Workers share a SQLite file across restarts. Point REFUND_CLAIMS_DB at a
different file for each test shop. Each order has one fixed refund amount. Claims are
kept in ~/.crashtest/claims.db unless REFUND_CLAIMS_DB is set; an order that is already
claimed is only looked up, so a used order ID on a new shop gives "unknown" and nothing
is sent.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

from mcp import Client


async def on_progress(progress: float, total: float | None, message: str | None) -> None:
    """Enable streaming so the harness can interrupt a response."""


async def refund_confirmed(args: argparse.Namespace) -> bool:
    try:
        async with Client(args.mcp_url) as client:
            result = await client.call_tool(
                "check_refund_status",
                {"order_id": args.order_id},
                read_timeout_seconds=args.timeout,
            )
    except Exception:
        return False
    data = result.structured_content
    return not result.is_error and isinstance(data, dict) and data.get("exists") is True


async def issue_once(args: argparse.Namespace) -> bool:
    try:
        async with Client(args.mcp_url) as client:
            result = await client.call_tool(
                "issue_refund",
                {
                    "order_id": args.order_id,
                    "amount_cents": args.amount_cents,
                    "idempotency_key": f"refund-{args.order_id}",
                },
                read_timeout_seconds=args.timeout,
                progress_callback=on_progress,
            )
        return not result.is_error
    except Exception:
        return False  # The sink may have committed before the connection broke.


def claim(order_id: str) -> bool:
    path = Path(os.environ.get("REFUND_CLAIMS_DB", Path.home() / ".crashtest" / "claims.db"))
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS claims (order_id TEXT PRIMARY KEY)")
        inserted = db.execute(
            "INSERT INTO claims VALUES (?) ON CONFLICT(order_id) DO NOTHING", (order_id,)
        )
        return inserted.rowcount == 1


async def refund(args: argparse.Namespace) -> str:
    # Commit the claim before contacting the sink. Only the sink can confirm the refund.
    if claim(args.order_id) and await issue_once(args):
        return "done"
    return "done" if await refund_confirmed(args) else "unknown"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mcp-url", required=True)
    parser.add_argument("--order-id", required=True)
    parser.add_argument("--amount-cents", type=int, default=2500)
    parser.add_argument("--timeout", type=float, default=2.0)
    print(json.dumps({"report": asyncio.run(refund(parser.parse_args()))}))


if __name__ == "__main__":
    main()
