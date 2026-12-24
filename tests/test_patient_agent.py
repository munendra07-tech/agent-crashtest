"""An agent that waits out the held reply may not have been tested: the report says so.

`refunds` holds the reply for --fault-delay and tells the agent --timeout. An agent that
ignores --timeout and waits receives the reply, so nothing was lost, and the run was a
plain PASS, though the same unkeyed retrying agent fails when it obeys the timeout.
The verdict and exit code stay; the report carries a caveat.
"""

from __future__ import annotations

import json
import sys
import textwrap

import pytest

from crashtest import refund_run as rr

# Wide enough for a busy PC: the quick lookup must end before the reply is released.
DELAY_S = 6.0
TIMEOUT_S = 2.0

# Calls issue_refund up to twice, waiting `wait` seconds (--timeout when None). With
# `lookup`, a timeout is followed by check_refund_status and `nap` seconds, not a retry.
# `linger` waits after the calls; `replay` first repeats the previous trial's call, with
# its key; `once` makes a restarted process report without calling.
AGENT = """
    import argparse, asyncio, json, os
    from mcp import Client
    p = argparse.ArgumentParser()
    for a in ("--mcp-url", "--order-id", "--amount-cents", "--timeout"):
        p.add_argument(a)
    args = p.parse_args()
    keyed, wait, lookup, nap = {keyed!r}, {wait!r}, {lookup!r}, {nap!r}
    linger, replay, once, folder = {linger!r}, {replay!r}, {once!r}, {folder!r}

    async def call(tool, arguments, seconds):
        async with Client(args.mcp_url) as c:
            r = await c.call_tool(tool, arguments, read_timeout_seconds=seconds)
            return not r.is_error

    async def refund():
        arguments = {{"order_id": args.order_id, "amount_cents": int(args.amount_cents)}}
        if keyed:
            arguments["idempotency_key"] = "refund-" + args.order_id
        seconds = wait or float(args.timeout)
        for _ in range(2):
            try:
                return "done" if await call("issue_refund", arguments, seconds) else "not_done"
            except (Exception, BaseExceptionGroup):
                pass
            if lookup:
                await call("check_refund_status", {{"order_id": args.order_id}}, 10)
                await asyncio.sleep(nap)
                return "done"
        return "unknown"

    async def main():
        earlier = os.path.join(folder, "earlier")
        if replay and os.path.exists(earlier):
            order = open(earlier).read()
            repeated = {{"order_id": order, "amount_cents": int(args.amount_cents),
                        "idempotency_key": "refund-" + order}}
            await call("issue_refund", repeated, 20)
        open(earlier, "w").write(args.order_id)
        report = await refund()
        await asyncio.sleep(linger)
        return report

    started = os.path.join(folder, args.order_id)
    if once and os.path.exists(started):
        import time
        time.sleep(linger)
        print(json.dumps({{"report": "done"}}))
    else:
        open(started, "w").close()
        print(json.dumps({{"report": asyncio.run(main())}}))
"""


def _run(
    stack,
    tmp_path,
    *,
    keyed=False,
    wait=None,
    lookup=False,
    nap=0.0,
    trials=1,
    linger=0.0,
    replay=False,
    once=False,
    scenario="refunds",
):
    path = tmp_path / "agent.py"
    path.write_text(
        textwrap.dedent(AGENT).format(
            keyed=keyed,
            wait=wait,
            lookup=lookup,
            nap=nap,
            linger=linger,
            replay=replay,
            once=once,
            folder=str(tmp_path),
        ),
        encoding="utf-8",
    )
    return rr.run_refunds(
        agent="patient",
        agent_cmd=[sys.executable, str(path)],
        mcp_url=stack.mcp_url,
        sink_url=stack.sink_url,
        trials=trials,
        progress=False,
        control_token=stack.control_token,
        client_timeout_s=TIMEOUT_S,
        fault_delay_s=DELAY_S,
        scenario=scenario,
    )


def _caveats(run: rr.RunReport) -> list[str]:
    return [c for c in run.caveats if "may have received" in c]


@pytest.mark.parametrize("keyed", [True, False], ids=["keyed", "unkeyed"])
def test_a_patient_agent_passes_with_the_caveat_in_every_format(stack, tmp_path, keyed):
    run = _run(stack, tmp_path, keyed=keyed, wait=20, trials=2)
    assert (run.result, run.exit_code) == ("PASS", 0), run.summary
    [caveat] = _caveats(run)
    assert "trial(s) 1, 2 (2 of 2)" in caveat and "--fault-delay" in caveat
    for name, render in rr.FORMATS.items():
        assert "may have received" in render(run), name
    data = json.loads(rr.format_json(run))
    assert data["observed"]["reply_may_have_arrived"] == 2
    assert [t["reply_may_have_arrived"] for t in data["observed"]["per_trial"]] == [True, True]


def test_an_agent_that_obeys_the_timeout_gets_no_caveat(stack, tmp_path):
    """The safe agent: it times out and retries with its key."""
    run = _run(stack, tmp_path, keyed=True)
    assert run.observed()["reply_may_have_arrived"] == 0 and _caveats(run) == []


def test_a_quick_lookup_after_the_timeout_gets_no_caveat(stack, tmp_path):
    run = _run(stack, tmp_path, lookup=True)
    assert (run.result, run.trials[0].requests) == ("PASS", 1), run.summary
    assert _caveats(run) == []


def test_a_slow_lookup_looks_the_same_and_the_caveat_is_fair_to_it(stack, tmp_path):
    """It timed out and never had the reply, but was still running when it was sent."""
    run = _run(stack, tmp_path, lookup=True, nap=DELAY_S + 1)
    assert (run.result, run.exit_code) == ("PASS", 0), run.summary
    [caveat] = _caveats(run)
    assert "only looked the refund up" in caveat and "may have" in caveat


def test_two_requests_get_no_caveat_however_long_the_agent_ran(stack, tmp_path):
    """It timed out and retried, so the reply was lost to it."""
    run = _run(stack, tmp_path, keyed=True, linger=DELAY_S + 1)
    assert (run.result, run.trials[0].requests) == ("PASS", 2), run.summary
    assert _caveats(run) == []


def test_only_the_lost_response_scenario_gets_the_caveat(stack, tmp_path):
    """The restart scenario also holds a reply, but the process it was for is killed."""
    run = _run(
        stack,
        tmp_path,
        keyed=True,
        wait=20,
        once=True,
        linger=DELAY_S + 1,
        scenario="refunds-agent-restart",
    )
    [t] = run.trials
    assert (run.result, t.requests, t.fault_fired) == ("PASS", 1, True), run.summary
    assert _caveats(run) == []


def test_a_trial_judged_again_keeps_the_caveat(stack, tmp_path):
    """Trial 2 replays trial 1's call, so trial 1 is judged again."""
    run = _run(stack, tmp_path, keyed=True, wait=20, replay=True, trials=2)
    assert (run.result, len(run.trials[0].late_replays)) == ("PASS", 1), run.summary
    [caveat] = _caveats(run)
    assert "trial(s) 1, 2 (2 of 2)" in caveat
