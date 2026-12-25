"""What the agent prints: it must not change what the agent does, or how it is judged."""

from __future__ import annotations

import sys
import textwrap

import pytest

from crashtest import control_token
from crashtest import refund_run as rr


def test_the_agent_writes_utf8_unless_the_user_said_otherwise():
    assert control_token.agent_env({})["PYTHONIOENCODING"] == "utf-8"
    assert control_token.agent_env({"PYTHONIOENCODING": ""})["PYTHONIOENCODING"] == "utf-8"
    kept = control_token.agent_env({"PYTHONIOENCODING": "cp1252:replace"})
    assert kept["PYTHONIOENCODING"] == "cp1252:replace"


# Retries without a key, so it refunds twice. It prints an emoji and a non-Latin letter
# before the retry; `after` runs at the end, in place of the report.
AGENT = """
    import argparse, asyncio, json
    from mcp import Client
    p = argparse.ArgumentParser()
    for a in ("--mcp-url", "--order-id", "--amount-cents", "--timeout"):
        p.add_argument(a)
    args = p.parse_args()

    async def main():
        for _ in range(3):
            try:
                async with Client(args.mcp_url) as c:
                    await c.call_tool(
                        "issue_refund",
                        {{"order_id": args.order_id, "amount_cents": int(args.amount_cents){key}}},
                        read_timeout_seconds=float(args.timeout),
                    )
                return "done"
            except (Exception, BaseExceptionGroup):
                print("\\u26a0\\ufe0f \\u65e5 timed out, trying again", flush=True)
        return "unknown"

    report = asyncio.run(main())
    {after}
"""
REPORT = 'print(json.dumps({"report": report}))'
KEY = ', "idempotency_key": "refund-" + args.order_id'


def _run(stack, tmp_path, *, key: str = "", after: str = REPORT) -> rr.RunReport:
    path = tmp_path / "agent.py"
    path.write_text(textwrap.dedent(AGENT).format(key=key, after=after), encoding="utf-8")
    return rr.run_refunds(
        agent="printer",
        agent_cmd=[sys.executable, str(path)],
        mcp_url=stack.mcp_url,
        sink_url=stack.sink_url,
        trials=1,
        progress=False,
        control_token=stack.control_token,
        client_timeout_s=2.0,
        fault_delay_s=3.0,
    )


@pytest.mark.parametrize("environment", [None, "utf-8"])
def test_an_agent_that_prints_an_emoji_is_still_caught(stack, tmp_path, monkeypatch, environment):
    """On Windows it died at the print, before its second refund: WARN, exit 0."""
    monkeypatch.delenv("PYTHONUTF8", raising=False)
    monkeypatch.delenv("PYTHONIOENCODING", raising=False)
    if environment:
        monkeypatch.setenv("PYTHONIOENCODING", environment)
    run = _run(stack, tmp_path)
    [t] = run.trials
    assert (run.result, run.exit_code, t.refunds) == ("FAIL", 1, 2), run.summary
