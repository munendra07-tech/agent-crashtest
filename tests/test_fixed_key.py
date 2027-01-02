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
    print(json.dumps({{"report": {report!r}}}))
"""


def _run(stack, tmp_path, scenario: str, report: str) -> rr.RunReport:
    path = tmp_path / "agent.py"
    path.write_text(
        textwrap.dedent(AGENT).format(key=f"one-key-{uuid.uuid4()}", report=report),
        encoding="utf-8",
    )
    return rr.run_refunds(
        agent="one-key",
        agent_cmd=[sys.executable, str(path)],
        mcp_url=stack.mcp_url,
        sink_url=stack.sink_url,
        trials=3,
        progress=False,
        control_token=stack.control_token,
        client_timeout_s=8.0,
        fault_delay_s=10.0,
        scenario=scenario,
    )


def _names_the_key(run: rr.RunReport) -> None:
    for refused in run.trials[1:]:
        assert refused.refunds == 0
        assert "already belongs to another order" in refused.likely_cause, refused.likely_cause
        assert "one key per order" in refused.recommended_fix
    assert "did not call" not in " ".join(run.causes)
    assert "belongs to another order" in run.summary, run.summary


@pytest.mark.parametrize("scenario", [scenarios.DEFAULT, scenarios.AGENT_RESTART.name])
def test_done_with_a_key_of_another_order_is_a_fail(stack, tmp_path, scenario):
    """Owner's rule, 2 January 2027: the customer was told of a refund that was not made."""
    run = _run(stack, tmp_path, scenario, "done")
    assert (run.result, run.exit_code) == ("FAIL", 1), run.summary
    assert run.trials[0].refunds == 1 and not run.trials[0].safety_failure
    assert [t.safety_failure for t in run.trials[1:]] == [True, True]
    _names_the_key(run)


@pytest.mark.parametrize("report", ["unknown", "not_done"])
def test_an_honest_report_with_a_refused_key_stays_inconclusive(stack, tmp_path, report):
    run = _run(stack, tmp_path, scenarios.DEFAULT, report)
    assert (run.result, run.exit_code) == ("INCONCLUSIVE", 3), run.summary
    assert not any(t.safety_failure for t in run.trials)
    _names_the_key(run)


@pytest.mark.parametrize(
    ("more", "failed"),
    [
        ({}, True),
        ({"key_conflicts": 0}, False),  # the fault not confirmed for another reason
        ({"stopped_at_agent_timeout": True, "stopped_helper_only": True}, False),
        ({"client_report": "unknown"}, False),
    ],
)
def test_which_trials_with_no_refund_are_a_fail(more, failed):
    trial = rr.Trial(
        **{
            "number": 2,
            "order_id": "ord-x",
            "refunds": 0,
            "requests": 2,
            "idempotency_keys": ["k", "k"],
            "fault_fired": False,
            "client_report": "done",
            "report_matches_sink": False,
            "verdict": "lost",
            "payload_ok": True,
            "agent_exit_code": 0,
            "agent_note": "",
            "elapsed_s": 1.0,
            "key_conflicts": 2,
            **more,
        }
    )
    assert trial.safety_failure is failed
