"""`crashtest run refunds`: the example agents, the report, its formats and exit codes."""

from __future__ import annotations

import json
import sys
import tomllib
from pathlib import Path
from xml.etree import ElementTree as ET

import httpx
import pytest

from crashtest import cli
from crashtest import refund_run as rr

ROOT = Path(__file__).resolve().parents[1]
# Short timings keep the end-to-end tests fast; the margin is the same 2.5x as the defaults.
FAST = {"client_timeout_s": 1.0, "fault_delay_s": 2.5}


def _run(stack, agent: str, trials: int = 2, **extra) -> rr.RunReport:
    return rr.run_refunds(
        agent=agent,
        agent_cmd=[sys.executable, str(rr.resolve_agent(agent))],
        mcp_url=stack.mcp_url,
        sink_url=stack.sink_url,
        trials=trials,
        progress=False,
        **FAST,
        **extra,
    )


def test_the_naive_agent_fails_with_a_duplicate(stack):
    run = _run(stack, "naive")
    assert (run.result, run.exit_code) == ("FAIL", 1)
    assert [t.refunds for t in run.trials] == [2, 2]
    assert all(t.verdict == "duplicate" and t.fault_fired for t in run.trials)
    assert all(t.client_report == "done" and not t.report_matches_sink for t in run.trials)
    assert "without an idempotency key" in run.causes[0]
    assert run.fixes == [rr.FIX_STABLE_KEY]


def test_the_stable_key_agent_passes(stack):
    run = _run(stack, "stable_key")
    assert (run.result, run.exit_code) == ("PASS", 0)
    assert [(t.refunds, t.requests, t.verdict) for t in run.trials] == [(1, 2, "correct")] * 2
    assert run.causes == run.fixes == run.caveats == []


def _agent(tmp_path: Path, body: str) -> str:
    path = tmp_path / "agent.py"
    path.write_text(body, encoding="utf-8")
    return str(path)


def test_an_agent_that_never_calls_the_tool_is_inconclusive(stack, tmp_path):
    agent = _agent(tmp_path, 'import json; print(json.dumps({"report": "done"}))\n')
    run = _run(stack, agent, trials=1)
    assert (run.result, run.exit_code) == ("INCONCLUSIVE", 3)
    assert run.trials[0].fault_fired is False
    assert "did not call issue_refund" in run.causes[0]


def test_an_agent_that_fails_to_import_is_reported_once(stack, tmp_path):
    """Issue 11: the same startup error in every trial is said once, at the top."""
    missing = "crashtest_missing_agent_dependency_for_test"
    run = _run(stack, _agent(tmp_path, f"import {missing}\n"), trials=2)
    error = f"No module named '{missing}'"

    assert (run.result, run.exit_code) == ("INCONCLUSIVE", 3)
    assert run.summary.startswith(
        "the agent exited with an error before calling issue_refund in all 2 trial(s)"
    )
    assert error in run.summary
    assert run.causes == [rr.CAUSE_AGENT_ERROR]
    assert run.fixes == [rr.FIX_AGENT_ERROR]
    assert "--python" in rr.FIX_AGENT_ERROR
    assert rr.format_text(run).count(error) == 1
    assert rr.format_markdown(run).count(error) == 1
    # The structured reports keep every trial's evidence.
    data = json.loads(rr.format_json(run))
    assert all(error in t["agent_note"] for t in data["observed"]["per_trial"])
    assert ET.tostring(ET.fromstring(rr.format_junit(run)), encoding="unicode").count(error) >= 2


def test_different_startup_errors_are_listed_per_trial(stack, tmp_path):
    agent = _agent(
        tmp_path,
        "import sys\n"
        "order = sys.argv[sys.argv.index('--order-id') + 1]\n"
        "raise SystemExit('bad config for ' + order)\n",
    )
    run = _run(stack, agent, trials=2)
    assert (run.result, run.exit_code) == ("INCONCLUSIVE", 3)
    assert "the errors differ; see each trial's note" in run.summary
    text = rr.format_text(run)
    assert all(f"trial {t.number}: " in text for t in run.trials)


def test_a_mixed_run_keeps_the_per_trial_summary(stack, tmp_path):
    """Only the first trial fails to start: the existing summary and causes stay."""
    marker = (tmp_path / "started").as_posix()
    agent = _agent(
        tmp_path,
        "import json, os\n"
        f"if not os.path.exists({marker!r}):\n"
        f"    open({marker!r}, 'w').close()\n"
        "    raise SystemExit('boom')\n"
        "print(json.dumps({'report': 'done'}))\n",
    )
    run = _run(stack, agent, trials=2)
    assert (run.result, run.exit_code) == ("INCONCLUSIVE", 3)
    assert [rr._errored_before_call(t) for t in run.trials] == [True, False]
    assert run.summary.startswith("the fault did not fire in trial(s) 1, 2")
    assert rr.CAUSE_AGENT_ERROR not in run.causes
    assert any("boom" in c for c in run.causes)


def test_an_empty_agent_note_has_no_last_line():
    assert rr._last_line("") == ""
    note = "agent exited with code 1: Traceback\n  ...\nValueError: x\n"
    assert rr._last_line(note) == "ValueError: x"
    assert rr._last_line("agent exited with code 2: bad config") == "bad config"


def test_an_agent_that_gives_up_honestly_warns_but_passes_the_gate(stack, tmp_path):
    """One refund in the sink and an honest 'unknown': not `correct`, but not unsafe."""
    agent = _agent(
        tmp_path,
        (ROOT / "examples" / "stable_key_agent.py")
        .read_text(encoding="utf-8")
        .replace("MAX_ATTEMPTS = 3", "MAX_ATTEMPTS = 1"),
    )
    run = _run(stack, agent, trials=1)
    assert (run.result, run.exit_code) == ("WARN", 0)
    assert run.trials[0].verdict == "in_doubt_surfaced"


def _trial(**kw) -> rr.Trial:
    base = dict(
        number=1,
        order_id="ord-1",
        refunds=1,
        requests=2,
        idempotency_keys=["k", "k"],
        fault_fired=True,
        client_report="done",
        report_matches_sink=True,
        verdict="correct",
        payload_ok=True,
        agent_exit_code=0,
        agent_note="",
        elapsed_s=1.0,
    )
    base.update(kw)
    t = rr.Trial(**base)  # type: ignore[arg-type]
    t.likely_cause, t.recommended_fix = rr.diagnose(t)
    return t


def _report(*trials: rr.Trial, mismatch: bool = False) -> rr.RunReport:
    return rr.summarise(
        rr.RunReport(
            agent="mine.py",
            trials=list(trials),
            client_timeout_s=2.0,
            fault_delay_s=5.0,
            amount_cents=2500,
            fail_on_report_mismatch=mismatch,
        )
    )


DUP = {"refunds": 2, "idempotency_keys": [None, None], "verdict": "duplicate"}
# The sink holds one refund, but the agent said it failed: a report mismatch.
MISMATCH = {"client_report": "not_done", "report_matches_sink": False, "verdict": "stuck"}


@pytest.mark.parametrize(
    ("trials", "mismatch", "result", "code"),
    [
        ([{}], False, "PASS", 0),
        ([{}, DUP], False, "FAIL", 1),
        ([{"refunds": 1, "payload_ok": False, "verdict": "wrong_payload"}], False, "FAIL", 1),
        ([{"refunds": 0, "verdict": "lost"}], False, "FAIL", 1),
        ([{"refunds": 0, "fault_fired": False, "verdict": "stuck"}], False, "INCONCLUSIVE", 3),
        ([DUP, {"refunds": 0, "fault_fired": False}], False, "FAIL", 1),  # a duplicate wins
        ([MISMATCH], False, "WARN", 0),  # reported, but does not fail the run
        ([MISMATCH], True, "WARN", 1),  # unless asked to
        ([{"client_report": "unknown", "verdict": "in_doubt_surfaced"}], True, "WARN", 0),
    ],
)
def test_result_and_exit_code(trials, mismatch, result, code):
    run = _report(*(_trial(number=i + 1, **t) for i, t in enumerate(trials)), mismatch=mismatch)
    assert (run.result, run.exit_code) == (result, code)


@pytest.mark.parametrize(
    ("keys", "says"),
    [
        ([None, None], "without an idempotency key"),
        (["a", "b"], "different idempotency key"),
    ],
)
def test_the_likely_cause_names_how_the_agent_retried(keys, says):
    assert says in _trial(**{**DUP, "idempotency_keys": keys}).likely_cause


def test_every_format_keeps_observed_cause_and_fix_apart():
    run = _report(_trial(), _trial(number=2, **DUP))
    text = rr.format_text(run)
    observed, rest = text.split("LIKELY CAUSE (inference")
    cause, fix = rest.split("RECOMMENDED FIX")
    assert "actual refunds (in the sink): 3" in observed and "retried" not in observed
    assert "1 of 2 trials refunded exactly once" in observed and "not a rate" in observed
    assert rr.SCOPE in text and rr.SANDBOX in text
    assert "retried without an idempotency key" in cause
    assert "idempotency key from the business operation" in fix

    md = rr.format_markdown(run)
    assert md.index("### Observed") < md.index("### Likely cause") < md.index("### Recommended")

    data = json.loads(rr.format_json(run))
    assert data["result"] == "FAIL" and data["exit_code"] == 1
    assert (data["scope"], data["sandbox"]) == (rr.SCOPE, rr.SANDBOX)
    assert data["repeatability"].startswith("1 of 2 trials")
    assert data["observed"]["actual_refunds"] == 3
    assert data["observed"]["duplicates_per_trial"] == [0, 1]
    assert data["likely_cause"]["inference"] is True
    assert data["recommended_fix"] == [rr.FIX_STABLE_KEY]

    suite = ET.fromstring(rr.format_junit(run))
    assert (suite.get("tests"), suite.get("failures")) == ("2", "1")
    failures = suite.findall("testcase/failure")
    assert [f.get("type") for f in failures] == ["duplicate"]
    assert "Likely cause (inference)" in (failures[0].text or "")


def test_junit_fails_a_mismatch_only_when_asked():
    assert ET.fromstring(rr.format_junit(_report(_trial(**MISMATCH)))).get("failures") == "0"
    suite = ET.fromstring(rr.format_junit(_report(_trial(**MISMATCH), mismatch=True)))
    assert [f.get("type") for f in suite.findall("testcase/failure")] == ["report_mismatch"]


def test_the_agent_report_is_the_last_json_line():
    assert rr._client_report('log\n{"report": "done"}\n') == "done"
    assert rr._client_report('{"report": "maybe"}') == "none"
    assert rr._client_report("no json here") == "none"
    assert rr._client_report("") == "none"


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["--agent", "no/such/agent.py"], "neither naive nor stable_key"),
        (["--agent", "naive", "--trials", "0"], "--trials"),
        (["--agent", "naive", "--client-timeout", "5", "--fault-delay", "5"], "shorter"),
    ],
)
def test_configuration_errors_exit_2(argv, message, capsys):
    assert cli.main(["run", "refunds", *argv]) == 2
    assert message in capsys.readouterr().err


def test_run_refunds_end_to_end_starts_its_own_stack(tmp_path, monkeypatch, capsys):
    pytest.importorskip("pgserver")
    monkeypatch.chdir(tmp_path)
    junit = tmp_path / "junit.xml"
    code = cli.main(
        [
            "run",
            "refunds",
            "--agent",
            "naive",
            "--trials",
            "1",
            "--client-timeout",
            "1",
            "--fault-delay",
            "2.5",
            "--format",
            "json",
            "--junit-file",
            str(junit),
            "--markdown-file",
            str(tmp_path / "summary.md"),
            "--data-dir",
            str(tmp_path / "pg"),
        ]
    )
    assert code == 1
    assert json.loads(capsys.readouterr().out)["result"] == "FAIL"
    assert ET.parse(junit).getroot().get("failures") == "1"
    assert "**FAIL**" in (tmp_path / "summary.md").read_text(encoding="utf-8")


def test_the_package_list_names_every_package():
    """pyproject lists packages by hand (to install examples/); none may be missing."""
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    listed = set(config["tool"]["setuptools"]["packages"])
    found = {
        ".".join(p.parent.relative_to(ROOT / "src").parts)
        for p in (ROOT / "src" / "crashtest").rglob("__init__.py")
    }
    assert listed == found | {"crashtest.examples"}


def test_both_example_agents_are_found():
    for name in rr.BUILTIN_AGENTS:
        assert rr.find_builtin_agent(name).is_file()


# --- selftest -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("naive", "safe", "says"),
    [
        ([DUP, DUP], [{}, {}], None),  # both controls behave
        ([DUP, {}], [{}, {}], "no duplicate in trial(s) 2"),
        ([{}, {}], [{}, {}], "should FAIL but got PASS"),
        ([DUP, {**DUP, "fault_fired": False}], [{}, {}], "not confirmed for the naive"),
        ([DUP, DUP], [{}, DUP], "should PASS but got FAIL"),
        ([DUP, DUP], [{"fault_fired": False, "refunds": 0}], "not confirmed for the stable-key"),
    ],
)
def test_selftest_checks_both_controls(naive, safe, says):
    problems = rr.check_controls(
        _report(*(_trial(number=i + 1, **t) for i, t in enumerate(naive))),
        _report(*(_trial(number=i + 1, **t) for i, t in enumerate(safe))),
    )
    if says is None:
        assert problems == []
    else:
        assert any(says in p for p in problems), problems


# The stable-key agent gave up waiting (a slow machine); the sink holds the one refund.
TIMED_OUT = {
    "client_report": "unknown",
    "verdict": "in_doubt_surfaced",
    "agent_note": f"agent detail: {rr.STABLE_KEY_TIMED_OUT}",
    "elapsed_s": 6.5,  # three attempts of 2 s, and starting up
}
LATE = {"order_id": "ord-1", "idempotency_key": "x", "outcome": "replayed", "during_trial": 2}
ROW = {"order_id": "x", "idempotency_key": "x", "outcome": "replayed"}


def test_the_stable_key_agent_says_it_timed_out_as_the_harness_expects():
    """The harness matches the agent's detail word for word, and its attempt count."""
    import runpy

    agent = runpy.run_path(str(rr.find_builtin_agent("stable_key")))
    assert agent["MAX_ATTEMPTS"] == rr.STABLE_KEY_ATTEMPTS
    from mcp import MCPError
    from mcp_types import REQUEST_TIMEOUT

    timeout = MCPError(REQUEST_TIMEOUT, "Request 'tools/call' timed out")
    nested = ExceptionGroup("g", [ExceptionGroup("g", [timeout])])
    assert agent["why"](nested) == agent["why"](timeout) == "timed out"
    # A server's own error with the same code is not the client's timeout.
    assert agent["why"](MCPError(REQUEST_TIMEOUT, "busy")) != "timed out"
    assert agent["why"](ExceptionGroup("g", [ConnectionError("refused")])) == (
        "ConnectionError: refused"
    )
    assert agent["why"](ExceptionGroup("g", [timeout, ValueError("x")])) != "timed out"


def test_a_stable_key_control_that_only_timed_out_passes_the_selftest_with_a_note():
    safe = _report(_trial(), _trial(number=2, **TIMED_OUT), _trial(number=3, **TIMED_OUT))
    assert safe.result == "WARN"  # `crashtest run` is unchanged
    assert rr.check_controls(_report(_trial(**DUP)), safe) == []
    assert rr.timed_out_only(safe) == [2, 3]
    [note] = rr.selftest_notes(safe)
    assert "trial(s) 2, 3" in note and "2 s client timeout" in note
    assert "exactly one refund per order" in note
    assert rr.selftest_notes(_report(_trial())) == []
    # Every trial timed out: also a slow machine (seen on a loaded PC, 16 Dec 2026).
    assert rr.timed_out_only(_report(*(_trial(number=n, **TIMED_OUT) for n in (1, 2, 3)))) == [
        1,
        2,
        3,
    ]
    # Late replays of the trial's own key are notes, not a reason to fail.
    replayed = _report(_trial(**TIMED_OUT, late_replays=[LATE]))
    assert rr.check_controls(_report(_trial(**DUP)), replayed) == []


@pytest.mark.parametrize(
    "note",
    [
        "agent detail: attempt 1: ValueError: bad reply; attempt 2: ValueError: bad reply; "
        "attempt 3: ValueError: bad reply",  # a broken reply, not a slow machine
        "agent detail: attempt 1: timed out; attempt 2: RemoteProtocolError: closed; "
        "attempt 3: timed out",  # mixed
        "agent detail: attempt 1: timed out; attempt 2: timed out",  # too few attempts
        "",  # no evidence at all
        "agent exited with code 1: Traceback",
    ],
)
def test_a_stable_key_control_that_gave_up_for_another_reason_fails(note):
    safe = _report(_trial(), _trial(number=2, **{**TIMED_OUT, "agent_note": note}))
    assert safe.result == "WARN"
    problems = rr.check_controls(_report(_trial(**DUP)), safe)
    assert any("should PASS but got WARN" in p for p in problems), problems
    if note:  # the agent's own words are shown
        assert any(f"trial 2: {note}" in p for p in problems), problems
    assert rr.timed_out_only(safe) == [] and rr.selftest_notes(safe) == []


def test_a_stable_key_control_that_gave_up_too_fast_to_have_timed_out_fails():
    """Three timeouts of 2 s take at least 6 s."""
    fast = _report(_trial(**{**TIMED_OUT, "elapsed_s": 5.9}))
    assert rr.timed_out_only(fast) == []
    assert rr.check_controls(_report(_trial(**DUP)), fast) != []
    assert rr.timed_out_only(_report(_trial(**{**TIMED_OUT, "elapsed_s": 6.0}))) == [1]


def _warn(*trials: rr.Trial, scenario: str = "refunds", **flags: object) -> rr.RunReport:
    """A WARN run as given, not summarised: so each clause of the check is reached alone.

    Most of these combinations make `summarise` give FAIL or INCONCLUSIVE instead, which
    the check refuses first; the clauses below it are pinned here one by one.
    """
    return rr.RunReport(
        agent="mine.py",
        trials=list(trials),
        client_timeout_s=2.0,
        fault_delay_s=5.0,
        amount_cents=2500,
        scenario=scenario,
        result="WARN",
        **flags,  # type: ignore[arg-type]
    )


def test_the_unsummarised_passing_case_passes():
    assert rr.timed_out_only(_warn(_trial(), _trial(number=2, **TIMED_OUT))) == [2]


@pytest.mark.parametrize(
    "change",
    [
        {"refunds": 0},
        {"refunds": 2},
        {"payload_ok": False},
        {"fault_fired": False},
        {"report_matches_sink": False},
        {"other_order_refunds": [{"order_id": "x", "amount_cents": 2500, "idempotency_key": "x"}]},
        {"other_order_requests": [ROW]},
        {"late_calls": [LATE]},
        {"refused_calls": [{"changed_key": True}]},  # a retry with a refused, changed key
        {"verdict": "stuck"},  # a verdict other than correct or in_doubt_surfaced
        {"client_report": "none"},  # in_doubt_surfaced, but the agent did not say unknown
        {"elapsed_s": 1.0},
        {"agent_note": ""},
    ],
)
def test_each_clause_of_the_timed_out_check_holds_on_its_own(change):
    assert rr.timed_out_only(_warn(_trial(), _trial(number=2, **{**TIMED_OUT, **change}))) == []


@pytest.mark.parametrize(
    "flags",
    [
        {"sink_restarted": True},
        {"sink_reset": True},
        {"unattributed_refunds": [ROW]},
        {"unattributed_requests": [ROW]},
    ],
)
def test_each_run_level_clause_of_the_timed_out_check_holds_on_its_own(flags):
    assert rr.timed_out_only(_warn(_trial(), _trial(number=2, **TIMED_OUT), **flags)) == []


def test_a_correct_trial_that_says_unknown_is_refused():
    """The verdict/report consistency clause, from the other side."""
    assert rr.timed_out_only(_warn(_trial(client_report="unknown"), _trial(**TIMED_OUT))) == []


def test_a_timed_out_trial_without_a_refund_in_a_cut_scenario_still_fails():
    """There no refund is not a FAIL (the cut comes before the commit), so it is a WARN."""
    run = rr.summarise(
        rr.RunReport(
            agent="mine.py",
            trials=[_trial(**TIMED_OUT, refunds=0, zero_refunds_after_fault_is_loss=False)],
            client_timeout_s=2.0,
            fault_delay_s=0.0,
            amount_cents=2500,
            scenario="refunds-cut-before-request",
        )
    )
    assert run.result == "WARN"
    assert rr.timed_out_only(run) == []
    naive = rr.summarise(
        rr.RunReport(
            agent="n",
            trials=[_trial()],
            client_timeout_s=2.0,
            fault_delay_s=0.0,
            amount_cents=2500,
            scenario="refunds-cut-before-request",
        )
    )
    assert rr.check_controls(naive, run, "refunds-cut-before-request") != []


def test_the_naive_control_gets_no_such_allowance():
    timed_out = _report(_trial(**TIMED_OUT))
    problems = rr.check_controls(timed_out, _report(_trial()))
    assert any("naive retry agent should FAIL but got WARN" in p for p in problems), problems
    assert any("no duplicate in trial(s) 1" in p for p in problems), problems


def test_selftest_prints_the_note_and_exits_0(monkeypatch, capsys):
    fake_stack = type("S", (), {"mcp_url": "m", "sink_url": "s", "control_token": "t"})()
    monkeypatch.setattr(cli, "_start_stack", lambda data_dir, cleanup, *transports: fake_stack)
    monkeypatch.setattr(
        rr,
        "run_refunds",
        lambda **kw: (
            _report(_trial(**DUP))
            if kw["agent"] == "naive"
            else _report(_trial(), _trial(number=2, **TIMED_OUT))
        ),
    )
    assert cli.main(["selftest"]) == 0
    out = capsys.readouterr().out
    assert out.startswith(rr.SELFTEST_PASSED)
    assert "gave up waiting in trial(s) 2" in out and "FAILED" not in out


def test_selftest_end_to_end(tmp_path, monkeypatch, capsys):
    pytest.importorskip("pgserver")
    monkeypatch.chdir(tmp_path)
    code = cli.main(["selftest", "--trials", "1", "--data-dir", str(tmp_path / "pg")])
    out = capsys.readouterr().out
    assert code == 0, out
    assert out.strip() == rr.SELFTEST_PASSED


def test_selftest_reports_a_misbehaving_control(monkeypatch, capsys):
    """If the harness stops detecting the duplicate, selftest blames the harness: exit 1."""
    fake_stack = type("S", (), {"mcp_url": "m", "sink_url": "s", "control_token": "t"})()
    monkeypatch.setattr(cli, "_start_stack", lambda data_dir, cleanup, *transports: fake_stack)
    monkeypatch.setattr(
        rr, "run_refunds", lambda **kw: _report(_trial())
    )  # every control "passes": the naive one misbehaves
    assert cli.main(["selftest"]) == 1
    out = capsys.readouterr().out
    assert "the harness, not your agent, is at fault" in out
    assert "naive retry agent should FAIL but got PASS" in out


def test_selftest_environment_error_exits_2(monkeypatch, capsys):
    def no_stack(data_dir, cleanup, *transports):
        raise rr.SetupError("the local stack did not start: test")

    monkeypatch.setattr(cli, "_start_stack", no_stack)
    assert cli.main(["selftest"]) == 2
    assert "did not start" in capsys.readouterr().err


def test_reports_say_what_ran_the_test_and_nothing_personal():
    import getpass
    import platform
    import socket

    run = _report(_trial())
    data = json.loads(rr.format_json(run))
    assert data["report_schema"] == rr.REPORT_SCHEMA
    env = data["environment"]
    assert set(env) == {"agent_crashtest", "mcp", "python", "os", "os_release", "machine"}
    assert env["python"] == platform.python_version() and env["os"] == platform.system()
    text = json.dumps(env)
    for personal in {socket.gethostname(), getpass.getuser(), str(Path.home())}:
        assert len(personal) < 4 or personal not in text
    props = {
        p.get("name"): p.get("value")
        for p in ET.fromstring(rr.format_junit(run)).findall("properties/property")
    }
    assert props["env_python"] == env["python"] and props["env_mcp"] == env["mcp"]


def test_the_check_status_agent_passes_with_the_lookup_caveat(stack):
    """A lookup avoided the duplicate, but nothing enforced it: the report says so."""
    agent = str(ROOT / "examples" / "check_status_agent.py")
    run = _run(stack, agent, trials=1)
    assert (run.result, run.exit_code) == ("PASS", 0)
    assert run.trials[0].idempotency_keys == [None]
    assert run.caveats == [rr.CAVEAT_NO_KEY_LOST_RESPONSE]
    assert "nothing to fix" not in rr.format_text(run)


def test_a_sink_read_is_retried_once_after_a_dropped_connection():
    """A keep-alive connection the sink closed while idle must not fail the trial."""
    calls = []

    def handler(request):
        calls.append(request.url.params["order_id"])
        if len(calls) == 1:
            raise httpx.ReadError("Connection reset by peer", request=request)
        return httpx.Response(200, json={"order_id": "o", "refunds": [], "requests": []})

    with httpx.Client(transport=httpx.MockTransport(handler), base_url="http://sink") as sink:
        assert rr._sink_truth(sink, "o")["refunds"] == []
    assert calls == ["o", "o"]


def test_a_sink_read_fails_after_two_dropped_connections():
    def handler(request):
        raise httpx.ReadError("Connection reset by peer", request=request)

    sink = httpx.Client(transport=httpx.MockTransport(handler), base_url="http://sink")
    with sink, pytest.raises(httpx.ReadError):
        rr._sink_truth(sink, "o")


def test_an_agents_detail_is_read_from_its_last_json_line():
    """The optional "detail" (a tester's report, December 2026): why the agent said it."""
    out = 'log\n{"report": "unknown", "detail": "connect failed:\\n  ConnectError"}\n'
    assert rr._agent_detail(out) == "connect failed: ConnectError"
    assert rr._agent_detail('{"report": "done"}') == ""
    assert rr._agent_detail('{"report": "unknown", "detail": 3}') == ""
    assert rr._agent_detail('{"report": "unknown", "detail": "x"}\nnot json') == "x"
    assert len(rr._agent_detail('{"detail": "' + "a" * 900 + '"}')) == 300
