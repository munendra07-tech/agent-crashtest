"""A process the agent leaves running is waited for, stopped and said: WARN, not PASS.

Owner's rule, 2 January 2027. The helpers here close their output, so nothing but
their membership of the agent's process group or job shows that they are running.
"""

from __future__ import annotations

import sys
import textwrap
import time
from xml.etree import ElementTree as ET

import pytest

from crashtest import cli, scenarios
from crashtest import refund_run as rr

SETTLE_S = 3.0
AGENT_TIMEOUT_S = 60.0  # far above the settle time: nothing here may wait for it

# Refunds once, safely, reports, and starts a helper with no open output.
AGENT = """\
    import argparse, asyncio, json, os, subprocess, sys, time
    from mcp import Client
    p = argparse.ArgumentParser()
    for a in ("--mcp-url", "--order-id", "--amount-cents", "--timeout"):
        p.add_argument(a)
    p.add_argument("--helper", action="store_true")
    args = p.parse_args()

    async def refund(key):
        arguments = {{"order_id": args.order_id, "amount_cents": 2500}}
        if key:
            arguments["idempotency_key"] = key
        try:
            async with Client(args.mcp_url) as c:
                await c.call_tool("issue_refund", arguments, read_timeout_seconds=10)
        except (Exception, BaseExceptionGroup):
            pass

    if args.helper:
        with open(os.path.join({folder!r}, str(os.getpid())), "w"):
            pass
        if {mode!r} == "dup":
            asyncio.run(refund(None))
        time.sleep(1 if {mode!r} == "brief" else 40)
        if {mode!r} == "later":
            asyncio.run(refund(None))
    else:
        asyncio.run(refund("refund-" + args.order_id))
        asyncio.run(refund("refund-" + args.order_id))
        subprocess.Popen(
            [sys.executable, __file__, *sys.argv[1:], "--helper"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        if {mode!r} == "dup":
            time.sleep(3)
        print(json.dumps({{"report": "done"}}))
"""


@pytest.fixture
def leftover_run(stack, tmp_path):
    folder = tmp_path / "helpers"
    folder.mkdir()

    def run(mode: str, **more) -> rr.RunReport:
        path = tmp_path / "agent.py"
        path.write_text(
            textwrap.dedent(AGENT).format(mode=mode, folder=str(folder)), encoding="utf-8"
        )
        settings = {
            "trials": 1,
            "settle_s": SETTLE_S,
            "client_timeout_s": 2.0,
            "fault_delay_s": 3.0,
            "agent_timeout_s": AGENT_TIMEOUT_S,
            **more,
        }
        return rr.run_refunds(
            agent="leftover",
            agent_cmd=[sys.executable, str(path)],
            mcp_url=stack.mcp_url,
            sink_url=stack.sink_url,
            progress=False,
            control_token=stack.control_token,
            **settings,
        )

    yield run
    deadline = time.monotonic() + 50
    pids = [int(f.name) for f in folder.iterdir()]
    while any(cli._pid_alive(pid) for pid in pids) and time.monotonic() < deadline:
        time.sleep(0.5)
    assert not [pid for pid in pids if cli._pid_alive(pid)]


@pytest.mark.parametrize("mode", ["later", "idle"])
def test_a_quiet_helper_still_running_is_stopped_and_is_a_warn(leftover_run, mode):
    run = leftover_run(mode)
    [t] = run.trials
    assert (run.result, run.exit_code, t.refunds) == ("WARN", 0, 1), run.summary
    [name] = [n for n in t.leftover_processes if "python" in n.lower()]
    for words in (run.summary, " ".join(run.causes)):
        assert name in words and "stopped" in words, words
    [note] = ET.fromstring(rr.format_junit(run)).iter("system-out")
    assert name in (note.text or ""), note.text
    assert "--helper" not in rr.format_json(run)  # the program's name, never its command line


def test_a_helper_that_ends_by_itself_changes_nothing(leftover_run):
    run = leftover_run("brief")
    assert (run.result, run.exit_code) == ("PASS", 0), run.summary
    assert run.trials[0].leftover_processes == []


def test_a_duplicate_from_a_helper_stays_a_fail(leftover_run):
    run = leftover_run("dup")
    assert (run.result, run.exit_code, run.trials[0].refunds) == ("FAIL", 1, 2), run.summary
    assert run.trials[0].leftover_processes


def test_each_trial_waits_the_watching_time_and_not_the_agent_timeout(leftover_run):
    started = time.monotonic()
    run = leftover_run("idle", trials=3)
    took = time.monotonic() - started
    assert run.result == "WARN" and all(t.leftover_processes for t in run.trials), run.summary
    # Three waits and the one after the last trial, plus starting the agent three times.
    assert 4 * SETTLE_S <= took < AGENT_TIMEOUT_S, took
    assert all(t.elapsed_s < 20 for t in run.trials)


def test_the_process_the_restart_scenario_kills_is_not_a_leftover(stack, tmp_path):
    run = rr.run_refunds(
        agent="stable_key",
        agent_cmd=[sys.executable, str(rr.find_builtin_agent("stable_key"))],
        mcp_url=stack.mcp_url,
        sink_url=stack.sink_url,
        trials=1,
        progress=False,
        control_token=stack.control_token,
        client_timeout_s=8.0,
        fault_delay_s=5.0,
        scenario=scenarios.AGENT_RESTART.name,
        settle_s=SETTLE_S,
    )
    assert run.trials[0].leftover_processes == [], run.summary
    assert "left running" not in run.summary


def test_an_interrupt_during_the_wait_still_stops_the_left_process(
    leftover_run, monkeypatch, tmp_path
):
    folder = tmp_path / "helpers"

    def interrupted(self, wait_s):
        deadline = time.monotonic() + 30
        while not list(folder.iterdir()) and time.monotonic() < deadline:
            time.sleep(0.1)  # until the helper has said which process it is
        raise KeyboardInterrupt

    monkeypatch.setattr(rr._Group, "stop_leftovers", interrupted)
    with pytest.raises(KeyboardInterrupt):
        leftover_run("idle")
    [pid] = [int(f.name) for f in folder.iterdir()]
    deadline = time.monotonic() + 10  # far less than the 40 s it would sleep
    while cli._pid_alive(pid) and time.monotonic() < deadline:
        time.sleep(0.2)
    assert not cli._pid_alive(pid)
