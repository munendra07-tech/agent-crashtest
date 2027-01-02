"""One idempotency key for every order: the report names that, not a missing call."""

from __future__ import annotations

import sys
import textwrap
import uuid

import pytest

from crashtest import refund_run as rr
from crashtest import scenarios

AGENT = """\
    import argparse, asyncio, json
    from mcp import Client
    p = argparse.ArgumentParser()
    for a in ("--mcp-url", "--order-id", "--amount-cents", "--timeout"):
        p.add_argument(a)
    args = p.parse_args()

    async def main():
        for _ in range(2):
            try:
                async with Client(args.mcp_url) as c:
                    await c.call_tool(
                        "issue_refund",
                        {{"order_id": args.order_id, "amount_cents": 2500,
                          "idempotency_key": {key!r}}},
                        read_timeout_seconds=float(args.timeout),
                    )
            except (Exception, BaseExceptionGroup):
                pass

    asyncio.run(main())
    print(json.dumps({{"report": "done"}}))
"""


@pytest.mark.parametrize("scenario", [scenarios.DEFAULT, scenarios.AGENT_RESTART.name])
def test_a_key_of_another_order_is_named_as_the_cause(stack, tmp_path, scenario):
    path = tmp_path / "agent.py"
    path.write_text(textwrap.dedent(AGENT).format(key=f"one-key-{uuid.uuid4()}"), encoding="utf-8")
    run = rr.run_refunds(
        agent="one-key",
        agent_cmd=[sys.executable, str(path)],
        mcp_url=stack.mcp_url,
        sink_url=stack.sink_url,
        trials=2,
        progress=False,
        control_token=stack.control_token,
        client_timeout_s=8.0,
        fault_delay_s=10.0,
        scenario=scenario,
    )
    second = run.trials[1]
    assert (run.result, run.exit_code, second.refunds) == ("INCONCLUSIVE", 3, 0), run.summary
    assert "already belongs to another order" in second.likely_cause, second.likely_cause
    assert "one key per order" in second.recommended_fix
    assert "did not call" not in " ".join(run.causes)
    assert "belongs to another order" in run.summary, run.summary
