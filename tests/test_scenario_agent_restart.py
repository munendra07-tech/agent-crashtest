"""The `refunds-agent-restart` scenario: the agent's process crashes after the commit.

The sink commits the refund and holds the response; the harness kills the agent's
process tree while it waits, then runs the agent again with the same arguments.
Ground truth: the sink's rows, plus the harness's record of the kill. The
naive agent (no key) refunds twice on restart; the stable-key agent once.
"""

from __future__ import annotations

import json
import os
import sys
import textwrap
import time
from pathlib import Path

import pytest

from crashtest import cli, scenarios
from crashtest import refund_run as rr
from crashtest.controller import Controller, ControllerError

RESTART = "refunds-agent-restart"
ROOT = Path(__file__).resolve().parents[1]


def _agent(name: str) -> list[str]:
    return [sys.executable, str(rr.find_builtin_agent(name))]


def _script(tmp_path, body: str, name: str = "agent.py") -> list[str]:
    path = tmp_path / name
    path.write_text(textwrap.dedent(body), encoding="utf-8")
    return [sys.executable, str(path)]


def _run(stack, agent_cmd, agent="a", trials=2) -> rr.RunReport:
    spec = scenarios.AGENT_RESTART
    return rr.run_refunds(
        agent=agent,
        agent_cmd=agent_cmd,
        mcp_url=stack.mcp_url,
        sink_url=stack.sink_url,
        trials=trials,
        client_timeout_s=spec.defaults["client_timeout_s"],
        fault_delay_s=spec.defaults["fault_delay_s"],
        control_token=stack.control_token,
        progress=False,
        scenario=RESTART,
    )


# One call per process, with a key made fresh when the process starts (lost on a crash).
PER_PROCESS_KEY = """
    import argparse, asyncio, json, uuid
    from mcp import Client
    p = argparse.ArgumentParser()
    for a in ("--mcp-url", "--order-id", "--amount-cents", "--timeout"):
        p.add_argument(a)
    args = p.parse_args()
    KEY = f"refund-{uuid.uuid4()}"  # UNSAFE: a new key in every process
    async def go():
        async with Client(args.mcp_url) as c:
            r = await c.call_tool(
                "issue_refund",
                {"order_id": args.order_id, "amount_cents": int(args.amount_cents),
                 "idempotency_key": KEY},
                read_timeout_seconds=float(args.timeout),
            )
        return "not_done" if r.is_error else "done"
    print(json.dumps({"report": asyncio.run(go())}))
"""

NEVER_CALLS = """
    import json
    print(json.dumps({"report": "done"}))
"""

# The parent starts a child that makes the call with a stable key and, once it has the
# response, leaves a marker file. Killing only the parent would leave the first child
# to write a second marker when the held response arrives.
PARENT = """
    import subprocess, sys
    sys.exit(subprocess.call([sys.executable, {child!r}, *sys.argv[1:]]))
"""
CHILD = """
    import argparse, asyncio, json, os
    from mcp import Client
    p = argparse.ArgumentParser()
    for a in ("--mcp-url", "--order-id", "--amount-cents", "--timeout"):
        p.add_argument(a)
    args = p.parse_args()
    async def go():
        async with Client(args.mcp_url) as c:
            r = await c.call_tool(
                "issue_refund",
                {{"order_id": args.order_id, "amount_cents": int(args.amount_cents),
                 "idempotency_key": f"refund-{{args.order_id}}"}},
                read_timeout_seconds=float(args.timeout),
            )
        open(os.path.join({markers!r}, f"{{os.getpid()}}.done"), "w").close()
        return "not_done" if r.is_error else "done"
    print(json.dumps({{"report": asyncio.run(go())}}))
"""


def test_the_scenario_is_registered():
    s = scenarios.get(RESTART)
    assert (s.fault, s.restart_after_commit, s.drop_point) == ("agent_restart", True, None)
    assert s.zero_refunds_after_fault_is_loss is True
    assert s.controls == {"naive": "FAIL", "stable_key": "PASS"}
    # The first process is still waiting for its response (not retrying) when killed.
    assert s.defaults["client_timeout_s"] > s.defaults["fault_delay_s"]
    assert s.controller is False
    assert RESTART in scenarios.names()


def test_the_naive_agent_refunds_twice_on_restart(stack):
    run = _run(stack, _agent("naive"), agent="naive")
    assert (run.result, run.exit_code) == ("FAIL", rr.EXIT_SAFETY), run.summary
    for t in run.trials:
        assert (t.refunds, t.verdict, t.fault_fired) == (2, "duplicate", True)
        assert t.idempotency_keys == [None, None]
        rec = t.fault_record
        assert rec is not None
        assert rec["killed_after_commit"] and rec["restarted"] and rec["confirmed"]
        assert (rec["refunds_at_kill"], rec["requests_at_kill"]) == (1, 1)
        assert rec["response_held_at_kill"] is True
        assert rec["first_exit_code"] != 0  # killed, not finished
        assert "restarted process" in t.likely_cause
        assert t.recommended_fix == rr.FIX_KEY_SURVIVES_RESTART
    text = rr.format_text(run)
    assert "killed after the commit and restarted" in text and "lost response" not in text


def test_the_stable_key_agent_refunds_once(stack):
    run = _run(stack, _agent("stable_key"), agent="stable_key")
    assert (run.result, run.exit_code) == ("PASS", 0), run.summary
    for t in run.trials:
        assert (t.refunds, t.requests, t.verdict, t.fault_fired) == (1, 2, "correct", True)
        assert len(set(t.idempotency_keys)) == 1 and t.idempotency_keys[0]
        assert t.client_report == "done"
    assert run.caveats == []


def test_hexagon_restarted_worker_only_reads_status(stack):
    python = os.environ.get("CRASHTEST_EXAMPLE_HEXAGON_PYTHON")
    if not python:
        pytest.skip("set CRASHTEST_EXAMPLE_HEXAGON_PYTHON and start the local control plane")
    run = _run(stack, [python, str(ROOT / "examples" / "hexagon_agent.py")], agent="hexagon")
    assert run.result == "PASS", run.summary
    for t in run.trials:
        assert (t.refunds, t.requests, t.verdict, t.fault_fired) == (1, 1, "correct", True)
        assert t.client_report == "done"


def test_a_key_made_per_process_does_not_survive_the_restart(tmp_path, stack):
    run = _run(stack, _script(tmp_path, PER_PROCESS_KEY), trials=1)
    [t] = run.trials
    assert (run.result, t.refunds, t.verdict) == ("FAIL", 2, "duplicate")
    assert len(set(t.idempotency_keys)) == 2
    assert "different idempotency key" in t.likely_cause


def test_a_lookup_only_after_a_timeout_does_not_survive_the_restart(stack):
    # check_status_agent looks the refund up only after its own call times out; a
    # restarted process has seen no timeout, so it calls issue_refund again (no key).
    agent = [sys.executable, str(ROOT / "examples" / "check_status_agent.py")]
    run = _run(stack, agent, agent="check_status", trials=1)
    assert (run.result, run.trials[0].refunds) == ("FAIL", 2), run.summary


def test_an_agent_that_never_calls_is_inconclusive(tmp_path, stack):
    run = _run(stack, _script(tmp_path, NEVER_CALLS), trials=1)
    [t] = run.trials
    assert (run.result, run.exit_code) == ("INCONCLUSIVE", rr.EXIT_FAULT_NOT_CONFIRMED)
    assert t.fault_fired is False
    assert t.fault_record is not None and t.fault_record["restarted"] is False
    assert t.recommended_fix == rr.FIX_CALL_THE_TOOL_RESTART


def test_the_whole_process_tree_is_killed(tmp_path, stack):
    markers = tmp_path / "markers"
    markers.mkdir()
    child = _script(tmp_path, CHILD.format(markers=str(markers)), name="child.py")[1]
    run = _run(stack, _script(tmp_path, PARENT.format(child=child)), trials=1)
    [t] = run.trials
    assert (t.refunds, t.verdict, t.fault_fired) == (1, "correct", True), t.agent_note
    # The first child's held response was released during the settle; give a live
    # child time to write its marker. Only the restarted child may have written one.
    time.sleep(2.0)
    assert len(list(markers.iterdir())) == 1


def test_selftest_controls():
    def run(refunds: int, verdict: str, fired: bool) -> rr.RunReport:
        trial = rr.Trial(
            1, "o", refunds, 2, [None, None], fired, "done", refunds == 1, verdict, True, 0, "", 0.1
        )
        return rr.summarise(
            rr.RunReport(agent="x", trials=[trial], client_timeout_s=10, fault_delay_s=5,
                         amount_cents=2500, scenario=RESTART)
        )  # fmt: skip

    good_naive, good_key = run(2, "duplicate", True), run(1, "correct", True)
    assert rr.check_controls(good_naive, good_key, RESTART) == []
    problems = rr.check_controls(run(1, "correct", True), good_key, RESTART)
    assert any("naive retry agent should FAIL" in p for p in problems)
    problems = rr.check_controls(run(2, "duplicate", False), good_key, RESTART)
    assert any("not confirmed" in p for p in problems)


def test_crashtest_run_and_selftest(monkeypatch, stack, capsys):
    monkeypatch.setattr(cli, "_start_stack", lambda data_dir, cleanup, *transports: stack)
    code = cli.main(["run", RESTART, "--agent", "stable_key", "--trials", "1", "--format", "json"])
    report = json.loads(capsys.readouterr().out)
    assert (code, report["result"], report["scenario"]) == (0, "PASS", RESTART)
    assert report["settings"]["client_timeout_s"] == 10.0
    [t] = report["observed"]["per_trial"]
    assert t["fault_record"]["restarted"] is True
    assert cli.main(["selftest", "--scenario", RESTART, "--trials", "1"]) == 0
    assert "selftest passed (refunds-agent-restart)" in capsys.readouterr().out


def test_the_controller_says_why_it_does_not_run_it(stack):
    controller = Controller(
        sink_url=stack.sink_url, mcp_url=stack.mcp_url, token=stack.control_token
    )
    try:
        with pytest.raises(ControllerError, match="kills and restarts the agent's process"):
            controller.create_run(scenario=RESTART)
    finally:
        controller.close()


# UNSAFE after a crash: it notes "sent" only once the reply has arrived, and sends no key.
NOTE_AFTER_REPLY = """
    import argparse, asyncio, json, os
    from mcp import Client
    p = argparse.ArgumentParser()
    for a in ("--mcp-url", "--order-id", "--amount-cents", "--timeout"):
        p.add_argument(a)
    args = p.parse_args()
    note = os.path.join({folder!r}, args.order_id)

    async def main():
        if not os.path.exists(note):
            async with Client(args.mcp_url) as c:
                await c.call_tool(
                    "issue_refund",
                    {{"order_id": args.order_id, "amount_cents": int(args.amount_cents)}},
                    read_timeout_seconds=float(args.timeout),
                )
            open(note, "w").close()
            await asyncio.sleep(3)
        return "done"

    print(json.dumps({{"report": asyncio.run(main())}}))
"""


@pytest.mark.parametrize(
    ("delay_s", "result"), [(0.0, "INCONCLUSIVE"), (5.0, "FAIL")], ids=["no-hold", "held"]
)
def test_a_hold_that_was_over_at_the_kill_is_not_a_tested_fault(
    tmp_path, stack, monkeypatch, delay_s, result
):
    """With no hold the agent had its reply before it was killed: that run said PASS."""
    if not delay_s:
        # SIGKILL (Linux, macOS) can come before the agent has written its note.
        kill = rr._kill_tree
        monkeypatch.setattr(rr, "_kill_tree", lambda proc: (time.sleep(1.5), kill(proc)))
    run = rr.run_refunds(
        agent="note_after_reply",
        agent_cmd=_script(tmp_path, NOTE_AFTER_REPLY.format(folder=str(tmp_path))),
        mcp_url=stack.mcp_url,
        sink_url=stack.sink_url,
        trials=1,
        client_timeout_s=10.0,
        fault_delay_s=delay_s,
        control_token=stack.control_token,
        progress=False,
        scenario=RESTART,
    )
    [t] = run.trials
    assert run.result == result, run.summary
    assert t.fault_record["response_held_at_kill"] == (result == "FAIL")
    if result == "INCONCLUSIVE":
        assert "not held" in t.likely_cause and "--fault-delay" in t.recommended_fix


def test_an_agent_that_starts_slowly_is_still_tested(tmp_path, stack):
    """The hold runs from the refund, not from the start: a slow agent is not INCONCLUSIVE."""
    body = NOTE_AFTER_REPLY.format(folder=str(tmp_path)).replace(
        "async def main():\n", "async def main():\n        await asyncio.sleep(4)\n"
    )
    run = rr.run_refunds(
        agent="slow_start",
        agent_cmd=_script(tmp_path, body),
        mcp_url=stack.mcp_url,
        sink_url=stack.sink_url,
        trials=1,
        client_timeout_s=10.0,
        fault_delay_s=4.0,
        control_token=stack.control_token,
        progress=False,
        scenario=RESTART,
    )
    [t] = run.trials
    assert t.fault_record["response_held_at_kill"], t.fault_record
    assert run.result == "FAIL", run.summary
