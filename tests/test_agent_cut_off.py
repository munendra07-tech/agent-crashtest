"""A trial stopped by --agent-timeout is never a PASS or a WARN: what it would have done next
is not known. A safety failure the sink already shows stays a FAIL."""

from __future__ import annotations

import asyncio
import json
import sys
import textwrap
from xml.etree import ElementTree as ET

import pytest
from mcp import Client

from crashtest import refund_run as rr

# Refunds once per key listed (the reply to the first call is held), then does `then`.
AGENT = """
    import argparse, asyncio, json, subprocess, sys, time
    from mcp import Client
    p = argparse.ArgumentParser()
    for a in ("--mcp-url", "--order-id", "--amount-cents", "--timeout"):
        p.add_argument(a)
    args = p.parse_args()

    async def refund(key, cents):
        arguments = {{"order_id": args.order_id, "amount_cents": cents}}
        if key is not None:
            arguments["idempotency_key"] = key
        try:
            async with Client(args.mcp_url) as c:
                await c.call_tool("issue_refund", arguments,
                                  read_timeout_seconds=float(args.timeout))
        except (Exception, BaseExceptionGroup):
            pass

    for key in {keys}:
        asyncio.run(refund(key, int(args.amount_cents) + {extra}))
    {then}
"""
HANG = "time.sleep(120)"
# The sink keeps keys, so each order needs its own.
ONE_KEY = "[args.order_id]"
SAY_DONE = 'print(json.dumps({"report": "done"}), flush=True)\n'
SAY_UNKNOWN = 'print(json.dumps({"report": "unknown"}), flush=True)\n'
HELPER = 'subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])\n' + SAY_DONE
# Long enough for a slow machine to start Python and make the calls.
LIMIT = 9.0


def _run(
    stack, tmp_path, keys: str, then: str = HANG, *, extra: int = 0, trials: int = 1,
    source: str | None = None, **more,
) -> rr.RunReport:  # fmt: skip
    path = tmp_path / "agent.py"
    if source is None:
        source = textwrap.dedent(AGENT).format(keys=keys, then=then, extra=extra)
    path.write_text(source, encoding="utf-8")
    return rr.run_refunds(
        agent="cut",
        agent_cmd=[sys.executable, str(path)],
        mcp_url=stack.mcp_url,
        sink_url=stack.sink_url,
        trials=trials,
        progress=False,
        control_token=stack.control_token,
        client_timeout_s=1.0,
        fault_delay_s=2.5,
        agent_timeout_s=LIMIT,
        **more,
    )


def _all_formats_say_inconclusive(run: rr.RunReport) -> None:
    assert (run.result, run.exit_code) == ("INCONCLUSIVE", 3)
    assert "--agent-timeout" in run.summary and "9 s" in run.summary
    text, markdown = rr.format_text(run), rr.format_markdown(run)
    assert f"INCONCLUSIVE - {run.summary}" in text
    assert "**INCONCLUSIVE**" in markdown and "--agent-timeout" in markdown
    data = json.loads(rr.format_json(run))
    assert (data["result"], data["exit_code"]) == ("INCONCLUSIVE", 3)
    assert data["summary"] == run.summary
    assert data["observed"]["stopped_at_agent_timeout"] >= 1
    assert any(t["stopped_at_agent_timeout"] for t in data["observed"]["per_trial"])
    suite = ET.fromstring(rr.format_junit(run))
    assert suite.find("properties/property[@name='result']").get("value") == "INCONCLUSIVE"
    assert "agent_stopped" in [f.get("type") for f in suite.iter("failure")]


def _blames_nobody(run: rr.RunReport) -> None:
    said = " ".join(run.causes + run.fixes).lower()
    assert "--agent-timeout" in said and "stopped" in said
    for blame in ("gave up", "definite failure", "did not call issue_refund", "as 'unknown'"):
        assert blame not in said


def test_stopped_after_one_refund_is_inconclusive(stack, tmp_path):
    run = _run(stack, tmp_path, ONE_KEY)
    assert [(t.refunds, t.fault_fired) for t in run.trials] == [(1, True)]
    _all_formats_say_inconclusive(run)
    _blames_nobody(run)
    assert "before it finished" in run.summary


def test_stopped_before_any_request_names_the_limit(stack, tmp_path):
    run = _run(stack, tmp_path, "[]")
    assert [(t.refunds, t.requests) for t in run.trials] == [(0, 0)]
    _all_formats_say_inconclusive(run)
    _blames_nobody(run)
    assert "no refund request had reached the sink" in " ".join(run.causes)


@pytest.mark.parametrize("keys, extra", [("[None, None]", 0), (ONE_KEY, 1)])
def test_a_safety_failure_already_in_the_sink_stays_a_fail(stack, tmp_path, keys, extra):
    run = _run(stack, tmp_path, keys, extra=extra)
    assert (run.result, run.exit_code) == ("FAIL", 1)
    assert run.observed()["safety_failures"] == 1
    assert any("stopped" in c and "--agent-timeout" in c for c in run.caveats)


def test_a_refund_under_another_order_stays_a_fail(stack, tmp_path):
    source = textwrap.dedent(AGENT).format(keys="[None]", then=HANG, extra=0)
    source = source.replace('"order_id": args.order_id', '"order_id": args.order_id + "-x"')
    run = _run(stack, tmp_path, "", source=source)
    assert (run.result, run.exit_code) == ("FAIL", 1)


def test_some_trials_stopped_says_how_many(stack, tmp_path):
    marker = tmp_path / "first"
    then = (
        f"import pathlib\nm = pathlib.Path({str(marker)!r})\n"
        "if m.exists():\n    " + SAY_DONE + "else:\n    m.write_text('x')\n    " + HANG
    )
    run = _run(stack, tmp_path, ONE_KEY, then, trials=2)
    _all_formats_say_inconclusive(run)
    assert "in 1 of 2 trial(s)" in run.summary
    assert run.observed()["confirmed_success"] == 1


def test_a_report_printed_by_an_agent_that_never_ends_is_not_read(stack, tmp_path):
    run = _run(stack, tmp_path, ONE_KEY, SAY_UNKNOWN + HANG)
    assert run.trials[0].client_report == "none"
    _all_formats_say_inconclusive(run)


def test_a_helper_still_running_at_the_limit_is_inconclusive(stack, tmp_path):
    run = _run(stack, tmp_path, ONE_KEY, HELPER)
    assert run.trials[0].client_report == "done"  # the agent itself finished and said so
    _all_formats_say_inconclusive(run)
    assert "a process the agent started" in run.summary
    assert run.observed()["confirmed_success"] == 0


def test_the_kill_of_the_restart_scenario_is_not_a_timeout(stack, tmp_path):
    source = textwrap.dedent(AGENT).format(keys=ONE_KEY, then=SAY_DONE.strip(), extra=0)
    source = source.replace("float(args.timeout)", "30.0")  # it waits, so it is killed
    run = _run(stack, tmp_path, "", source=source, scenario="refunds-agent-restart")
    assert (run.result, run.exit_code) == ("PASS", 0)
    assert run.observed()["stopped_at_agent_timeout"] == 0


def test_the_restarted_agent_that_hits_the_limit_is_inconclusive(stack, tmp_path):
    source = textwrap.dedent(AGENT).format(keys=ONE_KEY, then=HANG, extra=0)
    source = source.replace("float(args.timeout)", "30.0")
    run = _run(stack, tmp_path, "", source=source, scenario="refunds-agent-restart")
    assert run.trials[0].fault_record["restarted"]
    _all_formats_say_inconclusive(run)
    _blames_nobody(run)


def test_an_answer_that_is_no_report_line_is_said_in_the_trial_note(stack, tmp_path):
    run = _run(stack, tmp_path, ONE_KEY, "print('Agent: the refund was made')")
    assert "was not a report crashtest can read" in run.trials[0].agent_note
    assert "was not a report crashtest can read" in rr.format_text(run).split("LIKELY CAUSE")[0]
    data = json.loads(rr.format_json(run))
    assert "not a report" in data["observed"]["per_trial"][0]["agent_note"]


CUT = "refunds-cut-before-request"


def test_a_stopped_agent_with_no_refund_is_not_yet_lost(stack, tmp_path):
    """The connection is cut before the request and the agent hangs: it might still retry."""
    run = _run(stack, tmp_path, ONE_KEY, scenario=CUT)
    assert [(t.refunds, t.fault_fired) for t in run.trials] == [(0, True)]
    assert run.observed()["safety_failures"] == 0
    _all_formats_say_inconclusive(run)


def test_a_finished_agents_false_done_stays_a_fail(stack, tmp_path):
    """The agent said "done" and exited with no refund made; only its helper was stopped."""
    run = _run(stack, tmp_path, ONE_KEY, HELPER, scenario=CUT)
    assert [(t.refunds, t.client_report, t.verdict) for t in run.trials] == [(0, "done", "lost")]
    assert (run.result, run.exit_code) == ("FAIL", 1)
    assert run.observed()["safety_failures"] == 1
    assert [f.get("type") for f in ET.fromstring(rr.format_junit(run)).iter("failure")] == ["lost"]


def test_the_open_decision_about_a_helper_is_one_switch(stack, tmp_path, monkeypatch):
    monkeypatch.setattr(rr, "HELPER_WITH_ONE_REFUND_IS_INCONCLUSIVE", False)
    run = _run(stack, tmp_path, ONE_KEY, HELPER)
    assert (run.result, run.exit_code) == ("PASS", 0)
    assert run.observed()["stopped_at_agent_timeout"] == 1  # still said, as a fact
    assert run.observed()["confirmed_success"] == 1
    assert not list(ET.fromstring(rr.format_junit(run)).iter("failure"))


async def _call_again(url: str, order_id: str, key: str) -> None:
    async with Client(url) as client:
        await client.call_tool(
            "issue_refund",
            {"order_id": order_id, "amount_cents": 2500, "idempotency_key": key},
            read_timeout_seconds=20.0,
        )


def _call_after_the_trial(monkeypatch, url: str) -> None:
    """One more call for the first trial's order, with its key, once the trial has ended."""
    read = rr._read_after_last_trial

    def late(sink, seen, trials, **kw):
        asyncio.run(_call_again(url, trials[0].order_id, trials[0].order_id))
        read(sink, seen, trials, **kw)

    monkeypatch.setattr(rr, "_read_after_last_trial", late)


def test_a_late_repeated_call_does_not_make_a_stopped_trial_a_warn(stack, tmp_path, monkeypatch):
    _call_after_the_trial(monkeypatch, stack.mcp_url)
    run = _run(stack, tmp_path, ONE_KEY, settle_s=0)
    assert len(run.trials[0].late_replays) == 1  # the trial was judged again
    _all_formats_say_inconclusive(run)


def test_a_late_first_call_is_named_before_the_limit(stack, tmp_path, monkeypatch):
    _call_after_the_trial(monkeypatch, stack.mcp_url)
    run = _run(stack, tmp_path, "[]", settle_s=0)
    assert (run.result, run.exit_code) == ("INCONCLUSIVE", 3)
    cause = run.trials[0].likely_cause
    assert -1 < cause.find("after the trial had ended") < cause.find("--agent-timeout")


def test_a_crash_is_named_before_the_limit(stack, tmp_path):
    helper = HELPER.splitlines()[0]
    run = _run(stack, tmp_path, "[]", f"{helper}\nimport crashtest_no_such_package")
    assert (run.result, run.exit_code) == ("INCONCLUSIVE", 3)
    assert run.summary.startswith("the agent exited with an error before calling issue_refund")
    assert "No module named" in run.summary and "--agent-timeout" in run.summary
    assert "--python" in run.fixes[0]
    cause = run.trials[0].likely_cause
    assert cause.startswith(rr.CAUSE_AGENT_ERROR) and "--agent-timeout" in cause


def test_a_refused_key_is_named_before_the_limit(stack, tmp_path):
    run = _run(stack, tmp_path, "['bad key\\n']")
    assert (run.result, run.exit_code) == ("INCONCLUSIVE", 3)
    assert "refused a refund call" in run.causes[0].split("--agent-timeout")[0]
    assert run.fixes[0].startswith(rr.FIX_REFUSED)
    assert "--agent-timeout" in run.causes[0] and "gave up" not in run.causes[0]
