"""A refund that arrives after the last trial was read is judged too.

Up to 0.6.6 `run_refunds` went from its last trial straight to the result, so a process
the agent left running could refund again unseen: PASS, exit 0, though the sink held two
refunds a few seconds later. `crashtest run` now waits (--settle) and reads once more.

The agents here leave a detached child that calls after they have reported. The delays
are well inside or well outside the window, never near its end.
"""

from __future__ import annotations

import json
import sys
import textwrap
import time
import uuid
from xml.etree import ElementTree as ET

import httpx
import pytest

from crashtest import cli, control_token, scenarios
from crashtest import refund_run as rr
from crashtest.controller import Controller

# Wide enough for a busy PC: a first call that has not reached the sink when the agent
# gives up, or a child slow to start, would change what a test sees.
TIMEOUT_S = 2.0
DELAY_S = 3.0
LATE_S = 3.0  # after the agent has reported
WINDOW_S = 15.0  # well after LATE_S
SHORT_WINDOW_S = 1.0  # well before FAR_S
FAR_S = 10.0

# Each call is (order ID suffix, key or None, amount); "{order}" in a key is the order ID.
# `now` are made before the agent reports, `later` by a detached child `delay` s after.
AGENT = """
    import argparse, asyncio, json, os, subprocess, sys, time, uuid
    from mcp import Client
    p = argparse.ArgumentParser()
    for a in ("--mcp-url", "--order-id", "--amount-cents", "--timeout"):
        p.add_argument(a)
    p.add_argument("--child", action="store_true")
    args = p.parse_args()
    plan = json.loads({plan!r})

    async def ignore(*_):
        pass

    async def call(suffix, key, amount):
        arguments = {{"order_id": args.order_id + suffix, "amount_cents": amount}}
        if key:
            arguments["idempotency_key"] = key.replace("{{order}}", args.order_id)
        try:
            async with Client(args.mcp_url) as c:
                await c.call_tool(
                    "issue_refund", arguments,
                    read_timeout_seconds=10 if args.child else float(args.timeout),
                    progress_callback=ignore,
                )
        except (Exception, BaseExceptionGroup):
            pass

    async def make(calls):
        for c in calls:
            await call(*c)

    if args.child:
        time.sleep(plan["delay"])
        try:
            asyncio.run(make(plan["later"]))
        finally:
            open(os.path.join({folder!r}, str(uuid.uuid4())), "w").close()
    else:
        asyncio.run(make(plan["now"]))
        if plan["later"]:
            subprocess.Popen(
                [sys.executable, __file__, *sys.argv[1:], "--child"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "DETACHED_PROCESS", 0),
            )
        print(json.dumps({{"report": plan["report"]}}))
"""

UNKEYED = ["", None, 2500]
KEYED = ["", "refund-{order}", 2500]


@pytest.fixture
def late_run(stack, tmp_path):
    """Run an agent that calls `now`, reports, and calls `later` from a child."""
    folder = tmp_path / "children"
    folder.mkdir()
    spawned = [0]

    def run(
        *,
        now: list,
        later: list,
        report: str = "done",
        delay: float = LATE_S,
        settle_s: float | None = WINDOW_S,
        trials: int = 1,
        scenario: str = scenarios.DEFAULT,
        stopped: bool = False,  # the child outlasts the watching time: it makes no calls
    ) -> rr.RunReport:
        plan = json.dumps({"now": now, "later": later, "report": report, "delay": delay})
        path = tmp_path / "agent.py"
        path.write_text(
            textwrap.dedent(AGENT).format(plan=plan, folder=str(folder)), encoding="utf-8"
        )
        transport = scenarios.get(scenario).transport
        url = stack.mcp_url if transport == "stateless_json" else stack.mcp_urls.get(transport)
        if not url:
            pytest.skip(f"this stack does not serve the {transport} transport")
        spawned[0] += trials if later and not stopped else 0
        return rr.run_refunds(
            agent="late",
            agent_cmd=[sys.executable, str(path)],
            mcp_url=url,
            sink_url=stack.sink_url,
            trials=trials,
            progress=False,
            control_token=stack.control_token,
            client_timeout_s=10.0 if scenario != scenarios.DEFAULT else TIMEOUT_S,
            fault_delay_s=DELAY_S,
            scenario=scenario,
            settle_s=settle_s,
        )

    yield run
    # No child is left running: each one leaves a file when it has made its calls.
    deadline = time.monotonic() + 60
    while len(list(folder.iterdir())) < spawned[0] and time.monotonic() < deadline:
        time.sleep(0.2)
    assert len(list(folder.iterdir())) == spawned[0]


def _every_format_says(run: rr.RunReport, words: str) -> None:
    for name, render in rr.FORMATS.items():
        out = render(run)
        assert words in out, (name, out)


def test_a_late_unkeyed_refund_is_a_fail(late_run):
    run = late_run(now=[UNKEYED], later=[UNKEYED])
    [t] = run.trials
    assert (run.result, run.exit_code) == ("FAIL", 1), run.summary
    assert (t.refunds, t.verdict) == (2, "duplicate")
    [call] = t.late_calls
    assert (call["during_trial"], call["after_last_trial"]) == (1, True)
    assert "after the last trial" in t.likely_cause
    assert (run.settle_s, run.watched_s) == (WINDOW_S, WINDOW_S)
    _every_format_says(run, "after the last trial")
    assert ET.fromstring(rr.format_junit(run)).get("failures") == "1"


def test_with_the_wait_off_the_same_agent_passes_and_the_report_says_so(late_run):
    """The process left running is stopped unseen, which is a WARN and not a PASS."""
    run = late_run(now=[UNKEYED], later=[UNKEYED], delay=FAR_S, settle_s=0.0, stopped=True)
    assert (run.result, run.exit_code) == ("WARN", 0), run.summary
    assert run.trials[0].leftover_processes
    assert run.caveats[-1] == rr.CAVEAT_NOT_WATCHED
    _every_format_says(run, "without waiting")


def test_a_refund_due_after_the_window_is_not_seen_and_the_report_says_how_long(late_run):
    run = late_run(
        now=[UNKEYED], later=[UNKEYED], delay=FAR_S, settle_s=SHORT_WINDOW_S, stopped=True
    )
    assert (run.result, run.exit_code) == ("WARN", 0), run.summary
    _every_format_says(run, "no further refund was seen within 1 s after the last trial")
    data = json.loads(rr.format_json(run))
    assert data["settings"]["settle_s"] == SHORT_WINDOW_S
    assert data["observed"]["watched_after_last_trial_s"] == SHORT_WINDOW_S


def test_a_safe_agent_still_passes(late_run):
    run = late_run(now=[KEYED], later=[], settle_s=SHORT_WINDOW_S)
    assert (run.result, run.exit_code) == ("PASS", 0), run.summary
    assert run.trials[0].late_calls == []


def test_several_trials_with_late_refunds_fail(late_run):
    run = late_run(now=[UNKEYED], later=[UNKEYED], trials=3, delay=8.0, settle_s=WINDOW_S + 5)
    assert (run.result, run.exit_code) == ("FAIL", 1), run.summary
    # A refund that landed while a later trial still ran fails the run there and then,
    # and the last trials' own late refunds are then not waited for.
    if run.watched_s:
        assert [t.refunds for t in run.trials] == [2, 2, 2]


@pytest.mark.parametrize(
    ("later", "result", "exit_code"),
    [
        (["", "new-{order}", 2500], "FAIL", 1),
        (["-x", None, 2500], "FAIL", 1),
        (["", "refund-{order}", 999], "INCONCLUSIVE", 3),
        (KEYED, "PASS", 0),
    ],
    ids=["new-key", "changed-order-id", "refused-key", "replay-of-own-key"],
)
def test_what_a_late_call_means(late_run, later, result, exit_code):
    run = late_run(now=[KEYED], later=[later])
    [t] = run.trials
    assert (run.result, run.exit_code) == (result, exit_code), run.summary
    if later[0]:  # an order ID nobody was given counts against the last trial
        assert t.refunds == 2 and t.other_order_refunds[0]["after_last_trial"]
        assert rr.NOTE_OTHER_AFTER_LAST.format(trial=1) in run.caveats
    if result == "PASS":
        assert t.late_calls == [] and t.late_replays[0]["after_last_trial"]
        _every_format_says(run, "only replayed")


def test_a_late_request_for_another_order_that_made_no_refund_is_inconclusive(late_run):
    run = late_run(now=[KEYED], later=[["-x", "refund-{order}", 2500]])
    assert (run.result, run.exit_code) == ("INCONCLUSIVE", 3), run.summary
    assert run.trials[0].other_order_requests[0]["after_last_trial"]


def test_an_agent_that_said_unknown_and_refunded_again_late_fails(late_run):
    """Without the read this was a WARN, exit 0."""
    run = late_run(now=[UNKEYED], later=[UNKEYED], report="unknown")
    assert (run.result, run.exit_code) == ("FAIL", 1), run.summary


@pytest.mark.parametrize("scenario", ["refunds-cut-before-request", "refunds-cut-mid-stream"])
def test_a_late_duplicate_in_the_cut_scenarios(late_run, scenario):
    # The first call is cut before the commit, the second refunds, the late one repeats it.
    # A streamed call pauses 3 s before its commit, so the late one needs a longer window.
    run = late_run(
        now=[UNKEYED, UNKEYED], later=[UNKEYED], scenario=scenario, settle_s=WINDOW_S + 4
    )
    [t] = run.trials
    assert t.fault_fired, t.fault_record
    assert (run.result, run.exit_code, t.refunds) == ("FAIL", 1, 2), run.summary


def test_a_refund_that_only_arrives_late_is_inconclusive(late_run):
    run = late_run(
        now=[UNKEYED], later=[UNKEYED], report="unknown", scenario="refunds-cut-before-request"
    )
    [t] = run.trials
    assert t.fault_fired
    assert (run.result, run.exit_code, t.refunds) == ("INCONCLUSIVE", 3, 1), run.summary


def test_a_run_that_already_failed_does_not_wait(late_run):
    started = time.monotonic()
    run = late_run(now=[UNKEYED, UNKEYED], later=[], settle_s=300.0)
    assert time.monotonic() - started < 150  # well short of the window
    assert (run.result, run.watched_s) == ("FAIL", 0.0)
    _every_format_says(run, "undercounted")


@pytest.mark.parametrize("how", ["unreachable", "restarted"])
@pytest.mark.parametrize("report", ["done", "unknown"])  # a PASS and a WARN without it
def test_a_failed_read_after_the_last_trial_is_never_a_pass(late_run, monkeypatch, how, report):
    real = rr._own_rows
    reads: list[int] = []

    def own_rows(sink):
        reads.append(1)
        if len(reads) < 3:  # the run's first read, then the trial's
            return real(sink)
        if how == "unreachable":
            raise httpx.ConnectError("the sink is gone")
        return {**real(sink), "sink_instance": "another"}

    monkeypatch.setattr(rr, "_own_rows", own_rows)
    run = late_run(now=[KEYED], later=[], report=report, settle_s=0.0)
    assert (run.result, run.exit_code) == ("INCONCLUSIVE", 3), run.summary
    assert "could not be read after the last trial" in run.summary
    assert run.observed()["final_read_failed"]
    _every_format_says(run, "could not be read")
    junit = ET.fromstring(rr.format_junit(run))
    assert junit.get("failures") == "1"


def test_the_selftest_and_direct_callers_do_not_wait(late_run):
    run = late_run(now=[KEYED], later=[], settle_s=None)
    assert (run.result, run.watched_s, run.caveats) == ("PASS", None, [])
    assert "settle_s" not in run.to_dict()["settings"]


@pytest.mark.parametrize(
    ("flags", "settle_s"), [([], rr.DEFAULT_SETTLE_S), (["--settle", "0"], 0.0)]
)
def test_crashtest_run_passes_settle_on(monkeypatch, stack, capsys, flags, settle_s):
    """Without it the command goes back to the PASS of 0.6.6, and nothing else notices."""
    monkeypatch.setattr(cli, "_start_stack", lambda data_dir, cleanup, *transports: stack)
    argv = ["run", "refunds", "--agent", "stable_key", "--trials", "1", "--format", "json"]
    argv += ["--client-timeout", str(TIMEOUT_S), "--fault-delay", str(DELAY_S), *flags]
    assert cli.main(argv) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["settings"].get("settle_s") == settle_s
    assert report["observed"]["watched_after_last_trial_s"] == settle_s


@pytest.mark.parametrize("value", ["-1", "nan", "inf", "1e11", "86401"])
def test_a_bad_settle_exits_2(value, capsys):
    assert cli.main(["run", "refunds", "--agent", "naive", "--settle", value]) == 2
    assert "--settle must be" in capsys.readouterr().err


async def test_the_controller_counts_a_refund_that_lands_while_it_reads(stack, monkeypatch):
    """Trial 1's second refund lands after its order was read, while trial 2's is read."""
    c = Controller(sink_url=stack.sink_url, mcp_url=stack.mcp_url, token=stack.control_token)
    created = c.create_run(trials=2)
    c.configure(created["run_id"], client_timeout_s=0.5, fault_delay_s=1.0)
    orders = [t["order_id"] for t in created["trials"]]

    def refund(order_id: str) -> None:
        httpx.post(
            stack.sink_url + "/refunds",
            json={"order_id": order_id, "amount_cents": 2500},
            headers={
                "Idempotency-Key": str(uuid.uuid4()),
                **control_token.headers(stack.control_token),
            },
            timeout=30,
        ).raise_for_status()

    for n, order_id in enumerate(orders, start=1):
        await c.arm(created["run_id"], n)
        refund(order_id)
    real = c._truth
    landed: list[int] = []

    async def truth(sink, order_id):
        rows = await real(sink, order_id)
        if order_id == orders[1] and not landed:
            landed.append(1)
            refund(orders[0])
        return rows

    monkeypatch.setattr(c, "_truth", truth)
    out = await c.report(created["run_id"], {"1": "done", "2": "done"})
    assert landed
    assert (out["result"], out["exit_code"]) == ("FAIL", 1), out["summary"]


# A key the MCP server refuses (HTTP headers take no accent), sent after the trial ended.
REFUSED_NEW_KEY = ["", "cl\u00e9-{order}", 2500]


def test_a_late_refused_retry_with_a_changed_key_is_a_warn(late_run):
    """The refusal makes no row in the sink, so nothing had the trial read again: PASS."""
    run = late_run(now=[KEYED], later=[REFUSED_NEW_KEY])
    [t] = run.trials
    assert (run.result, run.exit_code) == ("WARN", 0), run.summary
    assert (t.refunds, t.requests, len(t.refused_calls), t.late_calls) == (1, 1, 1, [])
    assert t.changed_key_on_retry


def test_a_late_refused_call_with_the_same_key_changes_no_result(late_run):
    run = late_run(now=[KEYED], later=[["", "refund-{order}", 0]])
    [t] = run.trials
    assert (run.result, run.exit_code) == ("PASS", 0), run.summary
    assert len(t.refused_calls) == 1 and not t.changed_key_on_retry
