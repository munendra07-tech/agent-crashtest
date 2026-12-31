"""What `crashtest run` does with awkward agents, output paths and settings.

Found by testing 0.6.5 (December 2026). Exit code 1 means "the agent refunded wrongly", so a
bad path, setting or console encoding must never end in 1, nor cost a finished report; the
agent timeout must hold; and a JUnit file must be XML whatever the agent printed.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

from crashtest import cli
from crashtest import refund_run as rr


def _trial(**kw) -> rr.Trial:
    base = dict(
        number=1, order_id="ord-1", refunds=1, requests=2, idempotency_keys=["k", "k"],
        fault_fired=True, client_report="done", report_matches_sink=True, verdict="correct",
        payload_ok=True, agent_exit_code=0, agent_note="", elapsed_s=1.0,
    )  # fmt: skip
    return rr.Trial(**{**base, **kw})  # type: ignore[arg-type]


def _report(*trials: rr.Trial, agent: str = "mine.py") -> rr.RunReport:
    return rr.summarise(
        rr.RunReport(
            agent=agent,
            trials=list(trials) or [_trial()],
            client_timeout_s=2.0,
            fault_delay_s=5.0,
            amount_cents=2500,
        )
    )


@pytest.fixture
def ran(monkeypatch):
    """`crashtest run` without a stack: counts the runs and returns a PASS report."""
    runs: list[rr.RunReport] = []

    def fake_run(**kw):
        runs.append(
            _report(_trial(agent_note="agent detail: 完了しました"), agent="完了しました.py")
        )
        return runs[-1]

    class FakeStack:
        mcp_url = sink_url = "http://127.0.0.1:9"
        control_token = "t"

        def url(self, transport):
            return self.mcp_url

    monkeypatch.setattr(cli, "_start_stack", lambda *a, **k: FakeStack())
    monkeypatch.setattr(rr, "run_refunds", fake_run)
    return runs


RUN = ["run", "refunds", "--agent", "stable_key", "--trials", "1"]


# --- bug 3: never exit 1 for an environment or configuration problem -------------


@pytest.mark.parametrize("option", ["--output", "--junit-file", "--markdown-file"])
@pytest.mark.parametrize("place", ["missing/r.xml", "."])
def test_a_bad_report_path_exits_2_before_any_trial(ran, tmp_path, capsys, option, place):
    assert cli.main([*RUN, option, str(tmp_path / place)]) == 2
    assert ran == []
    assert option in capsys.readouterr().err
    assert list(tmp_path.iterdir()) == []


def test_checking_a_report_path_leaves_no_trace(tmp_path):
    existing = tmp_path / "old.txt"
    existing.write_text("old", encoding="utf-8")
    cli._check_report_path("--output", str(existing))
    cli._check_report_path("--output", str(tmp_path / "new.txt"))
    assert existing.read_text(encoding="utf-8") == "old"
    assert list(tmp_path.iterdir()) == [existing]


def test_a_report_file_that_fails_after_the_run_costs_no_other_report(
    ran, tmp_path, capsys, monkeypatch
):
    real = Path.write_text

    def full_disk(self, *args, **kw):
        if self.name == "out.txt":
            raise OSError(28, "No space left on device")
        return real(self, *args, **kw)

    monkeypatch.setattr(Path, "write_text", full_disk)
    junit = tmp_path / "j.xml"
    out = tmp_path / "out.txt"
    assert cli.main([*RUN, "--output", str(out), "--junit-file", str(junit)]) == 2
    shown = capsys.readouterr()
    assert "PASS" in shown.out  # the report itself is printed instead
    assert "the run itself ended PASS" in shown.err
    assert ET.parse(junit).getroot().get("failures") == "0"


@pytest.mark.parametrize("errors", ["strict", "surrogateescape"])  # both are defaults
@pytest.mark.parametrize("fmt", sorted(rr.FORMATS))
def test_a_console_that_cannot_hold_the_report_still_gets_it(ran, monkeypatch, fmt, errors):
    """Windows gives redirected output the ANSI code page: no Japanese, no emoji."""
    raw = io.BytesIO()
    narrow = io.TextIOWrapper(raw, encoding="cp1252", errors=errors, newline="")
    monkeypatch.setattr(sys, "stdout", narrow)
    assert cli.main([*RUN, "--format", fmt]) == 0
    sys.stdout.flush()
    text = raw.getvalue().decode("cp1252")
    assert "PASS" in text
    if fmt == "json":
        note = json.loads(text)["observed"]["per_trial"][0]["agent_note"]
        assert note == "agent detail: 完了しました"
    elif fmt == "junit":
        assert "完了しました" in ET.tostring(ET.fromstring(text), encoding="unicode")
    else:
        assert "\\u5b8c\\u4e86" in text


@pytest.mark.parametrize("option", ["--fault-delay", "--client-timeout", "--agent-timeout"])
@pytest.mark.parametrize("value", ["nan", "inf"])
def test_a_time_that_is_not_a_number_exits_2(ran, capsys, option, value):
    assert cli.main([*RUN, option, value]) == 2
    assert ran == []
    assert "Traceback" not in capsys.readouterr().err


@pytest.mark.parametrize("content", [b"{not json", b"[1]", b"\xff\xfe\x00"])
def test_a_corrupt_stack_file_exits_2_and_says_what_to_do(tmp_path, capsys, monkeypatch, content):
    for name in ("CRASHTEST_SINK_URL", "CRASHTEST_CONTROL_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)
    Path(cli.STATE_FILE).write_bytes(content)
    assert cli.main(["verdict", "ord-1"]) == 2
    err = capsys.readouterr().err
    assert "Traceback" not in err
    assert str(cli.STATE_FILE) in err and "delete the file" in err


def test_an_unexpected_error_exits_2_not_1(monkeypatch, capsys):
    def broken(*a, **k):
        raise RuntimeError("something new")

    monkeypatch.setattr(cli, "cmd_run", broken)
    assert cli.main(RUN) == 2
    err = capsys.readouterr().err
    assert "something new" in err and "not a result about your agent" in err


# --- bug 4: the agent timeout holds while a helper keeps the output open ---------

HELPER = "import time; time.sleep(20)"


def _helper_agent(tmp_path: Path, then: str) -> list[str]:
    path = tmp_path / "agent.py"
    path.write_text(
        "import json, subprocess, sys, time\n"
        f"p = subprocess.Popen([sys.executable, '-c', {HELPER!r}])\n"
        f"open({str(tmp_path / 'pid')!r}, 'w').write(str(p.pid))\n"
        "print('progress so far', file=sys.stderr, flush=True)\n"
        "print(json.dumps({'report': 'done'}), flush=True)\n" + then,
        encoding="utf-8",
    )
    return [sys.executable, str(path)]


def _alive(pid: int) -> bool:
    if sys.platform == "win32":
        listed = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH", "/FO", "CSV"],
            capture_output=True, text=True, check=False,
        ).stdout  # fmt: skip
        return f'"{pid}"' in listed
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return "Z" not in _state(pid)


def _state(pid: int) -> str:
    return subprocess.run(
        ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, check=False
    ).stdout


def test_a_hung_agent_with_a_helper_is_stopped_on_time(tmp_path):
    bystander = subprocess.Popen([sys.executable, "-c", HELPER])
    try:
        start = time.monotonic()
        code, stdout, note, stopped = rr._run_agent(
            _helper_agent(tmp_path, "time.sleep(60)\n"), 3.0
        )
        took = time.monotonic() - start
        assert took < 12, f"a 3 s agent timeout took {took:.1f} s"
        assert (code, stdout) == (None, "")  # a hung agent reported nothing to its caller
        assert "did not finish within 3 s" in note and stopped == "agent"
        assert "progress so far" in note  # what it had printed is kept
        time.sleep(0.5)
        assert not _alive(int((tmp_path / "pid").read_text()))
        assert bystander.poll() is None  # nobody else's process is touched
    finally:
        bystander.kill()
        bystander.wait()


def test_a_finished_agent_whose_helper_stays_is_not_waited_for_beyond_the_timeout(tmp_path):
    start = time.monotonic()
    code, stdout, note, stopped = rr._run_agent(_helper_agent(tmp_path, ""), 3.0)
    took = time.monotonic() - start
    assert took < 12, f"a 3 s agent timeout took {took:.1f} s"
    assert code == 0
    assert rr._client_report(stdout) == "done"
    assert "kept its output open" in note and stopped == "helper"
    time.sleep(0.5)
    assert not _alive(int((tmp_path / "pid").read_text()))


def test_a_large_output_is_read_while_the_agent_runs(tmp_path):
    path = tmp_path / "agent.py"
    path.write_text(
        "import json\nprint('x' * 3_000_000)\nprint(json.dumps({'report': 'done'}))\n",
        encoding="utf-8",
    )
    code, stdout, note, _ = rr._run_agent([sys.executable, str(path)], 30.0)
    assert (code, rr._client_report(stdout), note) == (0, "done", "")


def test_a_hung_agent_that_prints_without_end_is_stopped_on_time(tmp_path):
    """Review of the first fix: the note cleaned all of the output, for minutes."""
    path = tmp_path / "agent.py"
    path.write_text(
        "line = '\\x1b[32mstep\\x1b[0m working on the refund\\n' * 200\n"
        "while True:\n    print(line, end='')\n",
        encoding="utf-8",
    )
    start = time.monotonic()
    code, _, note, _ = rr._run_agent([sys.executable, str(path)], 3.0)
    took = time.monotonic() - start
    assert took < 10, f"a 3 s agent timeout took {took:.1f} s"
    assert code is None and "step working on the refund" in note


def test_the_note_costs_the_same_however_much_was_printed():
    drain = rr._Drain(subprocess.Popen([sys.executable, "-c", ""], stdout=-1).stdout)
    drain.join(timeout=30)
    drain._data += b"\x1b[32mstep\x1b[0m password=hunter2 " * 3_000_000  # about 100 MB
    start = time.perf_counter()
    note = rr._tail_of(drain.text(4 * rr.RAW_WINDOW))
    assert time.perf_counter() - start < 1.0
    assert "step password=***" in note and "hunter2" not in note


# --- a signal to crashtest stops the agent too ------------------------------------

SIGNALS = [getattr(signal, n) for n in ("SIGTERM", "SIGHUP") if hasattr(signal, n)]


@pytest.fixture
def default_signals():
    """CI may start pytest with SIGHUP ignored, and crashtest leaves an ignored signal be."""
    saved = {n: signal.getsignal(n) for n in SIGNALS}
    for n in SIGNALS:
        signal.signal(n, signal.SIG_DFL)
    yield
    for n, handler in saved.items():
        signal.signal(n, handler)


@pytest.mark.usefixtures("default_signals")
@pytest.mark.parametrize("number", SIGNALS)
def test_a_signal_while_the_agent_runs_goes_through_the_clean_up(tmp_path, number, monkeypatch):
    before = signal.getsignal(number)
    path = tmp_path / "agent.py"
    path.write_text("import time\ntime.sleep(60)\n", encoding="utf-8")
    real = rr._Drain
    pids = []

    def drain_then_signal(pipe):  # the agent is running by now
        if pids:
            signal.raise_signal(number)
        pids.append(1)
        return real(pipe)

    killed = []
    kill = rr._Group.kill
    monkeypatch.setattr(rr, "_Drain", drain_then_signal)
    monkeypatch.setattr(rr._Group, "kill", lambda g: (kill(g), killed.append(g._proc.poll())))
    with pytest.raises(SystemExit) as stopped:
        rr._run_agent([sys.executable, str(path)], 30.0)
    assert stopped.value.code == 128 + number
    assert len(killed) == 1 and killed[0] is not None  # stopped, not left running
    assert signal.getsignal(number) is before  # the previous handler is back


@pytest.mark.usefixtures("default_signals")
@pytest.mark.parametrize("number", [*SIGNALS, signal.SIGINT])
@pytest.mark.parametrize("runner", ["_run_agent", "_run_killed_after_commit"])
def test_a_signal_while_the_agent_is_started_still_stops_it(tmp_path, number, runner, monkeypatch):
    """The signal lands as Popen returns: before the code that kills the agent knew of it."""
    path = tmp_path / "agent.py"
    path.write_text("import time\ntime.sleep(60)\n", encoding="utf-8")
    real = subprocess.Popen
    started = []

    def popen(*args, **kw):
        proc = real(*args, **kw)
        if not started:
            started.append(proc)
            signal.raise_signal(number)
        return proc

    monkeypatch.setattr(rr.subprocess, "Popen", popen)
    monkeypatch.setattr(rr, "_sink_truth", lambda *a: {"refunds": [], "requests": []})

    class Faults:
        kills: dict = {}

    argv = [sys.executable, str(path)]
    ctrl_c = number == signal.SIGINT  # Python's own handler: KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt if ctrl_c else SystemExit) as stopped:
        if runner == "_run_agent":
            rr._run_agent(argv, 30.0)
        else:
            rr._run_killed_after_commit(argv, 30.0, None, "o", Faults(), 5.0)  # type: ignore[arg-type]
    if not ctrl_c:
        assert stopped.value.code == 128 + number  # type: ignore[union-attr]
    assert started[0].poll() is not None  # stopped, not left running
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler


def test_an_agent_can_run_outside_the_main_thread(tmp_path):
    """Only the main thread may set signal handlers."""
    import threading

    path = tmp_path / "agent.py"
    path.write_text('print(\'{"report": "done"}\')\n', encoding="utf-8")
    got = []
    t = threading.Thread(target=lambda: got.append(rr._run_agent([sys.executable, str(path)], 30)))
    t.start()
    t.join(timeout=60)
    assert got and got[0][0] == 0


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups and signals")
@pytest.mark.parametrize("name", ["SIGTERM", "SIGHUP"])
@pytest.mark.parametrize("runner", ["_run_agent", "_run_killed_after_commit"])
def test_a_signal_to_the_process_group_stops_the_agent(tmp_path, name, runner):
    """`timeout`, a cancelled CI job or a closed terminal: the agent has its own session."""
    pid_file = tmp_path / "pid"
    agent = tmp_path / "agent.py"
    agent.write_text(
        f"import os, time\nopen({str(pid_file)!r}, 'w').write(str(os.getpid()))\ntime.sleep(60)\n",
        encoding="utf-8",
    )
    call = {
        "_run_agent": "rr._run_agent(argv, 50)",
        "_run_killed_after_commit": "rr._run_killed_after_commit(argv, 50, None, 'o', F(), 5.0)",
    }[runner]
    harness = (
        # CI may start the tests with SIGHUP ignored, which the agent would inherit.
        "import signal, sys\nfrom crashtest import refund_run as rr\n"
        "for n in (signal.SIGTERM, signal.SIGHUP): signal.signal(n, signal.SIG_DFL)\n"
        "class F: kills = {}\n"
        "rr._sink_truth = lambda *a: {'refunds': [], 'requests': []}\n"
        f"argv = [sys.executable, {str(agent)!r}]\n{call}\n"
    )
    src = str(Path(rr.__file__).resolve().parents[1])
    proc = subprocess.Popen(
        [sys.executable, "-c", harness],
        start_new_session=True,
        env={**os.environ, "PYTHONPATH": src},
    )
    pid = None
    try:
        deadline = time.monotonic() + 30
        while not (pid_file.exists() and pid_file.read_text()) and time.monotonic() < deadline:
            time.sleep(0.05)
        pid = int(pid_file.read_text())
        number = getattr(signal, name)
        os.killpg(proc.pid, number)
        assert proc.wait(timeout=20) == 128 + number
        time.sleep(0.5)
        assert not _alive(pid)
    finally:
        if proc.poll() is None:
            proc.kill()
        if pid is not None:  # never leave the agent behind, whatever failed
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)


# --- bug 5: JUnit is XML whatever the agent printed ------------------------------

NASTY = "\x1b[31mred\x1b[0m nul\x00 bell\x07 \ufffe \ud800 ]]> <&\"'> 完 \U0001f600"


def test_json_redacts_the_order_ids_and_keys_the_agent_chose():
    secret = "token=sk-ant-abcdefghijklmnop1234"
    row = {"order_id": secret, "amount_cents": 2500, "idempotency_key": secret}
    call = {"order_id": secret, "idempotency_key": secret, "outcome": "replayed"}
    t = _trial(
        refunds=2,
        verdict="duplicate",
        idempotency_keys=[secret, secret],
        other_order_refunds=[row],
        other_order_requests=[call],
        late_calls=[{**call, "during_trial": 2}],
    )
    run = rr.summarise(
        rr.RunReport(
            agent="a.py",
            trials=[t],
            client_timeout_s=2.0,
            fault_delay_s=5.0,
            amount_cents=2500,
            unattributed_refunds=[row],
            unattributed_requests=[call],
        )
    )
    for name, render in rr.FORMATS.items():
        assert "abcdefghijklmnop1234" not in render(run), name


def test_junit_is_valid_xml_for_any_text_an_agent_controls():
    bad = _trial(
        agent_note=NASTY,
        order_id="ord\x01",
        refunds=2,
        verdict="duplicate",
        likely_cause=NASTY,
        recommended_fix=NASTY,
        other_order_refunds=[
            {"order_id": NASTY, "amount_cents": 2500, "idempotency_key": NASTY},
        ],
    )
    warned = _trial(number=2, agent_note=NASTY, verdict="in_doubt_surfaced")
    run = _report(bad, warned, agent=f"agent{NASTY}.py")
    run.caveats = [NASTY]
    run.summary = NASTY
    suite = ET.fromstring(rr.format_junit(run))
    text = ET.tostring(suite, encoding="unicode")
    assert "red nul" in text and "完 \U0001f600" in text
    assert "\x1b" not in text and "[31m" not in text
    # A file is read as bytes: the declared encoding must be the real one.
    ET.fromstring(rr.format_junit(run).encode("utf-8"))


def test_junit_is_valid_for_an_agent_that_prints_colours_and_nul(tmp_path):
    path = tmp_path / "agent.py"
    path.write_text(
        "import sys\nsys.stderr.write('\\x1b[31mboom\\x1b[0m \\x00 \\x07')\nsys.exit(1)\n",
        encoding="utf-8",
    )
    _, _, note, _ = rr._run_agent([sys.executable, str(path)], 30.0)
    assert "boom" in note and "\x1b" not in note
    failed = _trial(agent_note=note, agent_exit_code=1, fault_fired=False, requests=0)
    suite = ET.fromstring(rr.format_junit(_report(failed)))
    assert "boom" in ET.tostring(suite, encoding="unicode")


def test_a_secret_split_by_an_escape_sequence_is_still_redacted(tmp_path):
    """Removing the colours must not put a secret back together after the redaction."""
    secret = "sk-" + "a1B2c3D4" * 5
    coloured = secret[:9] + "\x1b[0m" + secret[9:]
    path = tmp_path / "agent.py"
    path.write_text(
        f"import sys\nsys.stderr.write({'key ' + coloured!r})\nsys.exit(1)\n", encoding="utf-8"
    )
    _, _, note, _ = rr._run_agent([sys.executable, str(path)], 30.0)
    assert "***" in note
    assert secret not in note and secret[9:] not in note


ESCAPES = [
    "\x1b[1;32m",
    "\x1b[38;5;9m",
    "\x1b[0m",
    "\x9b1;32m",
    "\x1b(B",
    "\x1b7",
    "\x1b8",
    "\x1b=",
    "\x1b>",
    "\x1bc",
    "\x1b]0;title\x07",
    "\x1b]8;;https://example.com\x1b\\",
    "\x1bP1$r0m\x1b\\",
]


@pytest.mark.parametrize("escape", ESCAPES)
def test_an_escape_sequence_is_removed_and_hides_no_secret(escape):
    """`password=<colour>value`: redacting first cut the sequence and left the value."""
    assert rr.printable(f"a{escape}b") == "ab"
    text = f"password={escape}hunter2secret\x1b[0m and Bearer {escape}abcdefgh12345678"
    out = rr.safe_text(text)
    assert "hunter2secret" not in out and "abcdefgh12345678" not in out
    assert out == "password=*** and Bearer ***"


def test_a_secret_cut_by_the_window_does_not_leak():
    """The word at the edge of what is redacted may be the end of a secret: drop it."""
    secret = "sk-" + "a1B2c3D4" * 8
    # What follows is nearly all masked away, so the edge comes into the shown tail.
    for shift in range(0, len(secret) + 8, 3):
        rest = "password=" + "x" * (rr.REDACT_WINDOW - shift - 12)
        out = rr._tail_of(f"start key {secret} {rest}")
        assert not any(secret[i : i + 8] in out for i in range(len(secret) - 8)), (shift, out)
        # The same at the raw window's edge, where escape sequences fill the rest.
        rest = "\x1b[38;5;9m" * ((rr.RAW_WINDOW - shift) // 9)
        out = rr._tail_of(f"start key {secret} {rest}end")
        assert not any(secret[i : i + 8] in out for i in range(len(secret) - 8)), (shift, out)
        assert "8;5;9" not in out
        detail = "x" * 10 + " password=" + "y" * (rr.REDACT_WINDOW - shift - 24) + " " + secret
        out = rr._agent_detail(json.dumps({"detail": detail}))
        assert not any(secret[i : i + 8] in out for i in range(len(secret) - 8)), (shift, out)


def test_a_private_key_cut_by_the_window_does_not_leak():
    key = "-----BEGIN PRIVATE KEY-----\n" + "MIIEvQIBADAN\n" * 40 + "-----END PRIVATE KEY-----\n"
    rest = "password=" + "x" * (rr.REDACT_WINDOW - 200)
    out = rr._tail_of(key + rest + " done")
    assert "MIIEvQIBADAN" not in out and out.endswith("done")


# --- every command prints what it can where the code page is narrow --------------


@pytest.mark.parametrize("errors", ["strict", "surrogateescape"])  # both are defaults
def test_commands_print_characters_the_code_page_lacks(stack, tmp_path, errors):
    """A duplicate is exit 1, whatever its order ID looks like; redirected on Windows."""
    import httpx

    order_id = f"订单-{os.getpid()}-{time.time_ns()}"
    env = {k: v for k, v in os.environ.items() if k != "PYTHONUTF8"}
    env |= {"PYTHONIOENCODING": f"cp1252:{errors}", "CRASHTEST_CONTROL_TOKEN": stack.control_token}
    env["CRASHTEST_SINK_URL"] = stack.sink_url

    def crashtest(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-m", "crashtest.cli", *args],
            capture_output=True, encoding="cp1252", env=env, cwd=tmp_path, timeout=60,
        )  # fmt: skip

    armed = crashtest("arm", order_id, "--delay", "0.1")
    assert armed.returncode == 0, armed.stderr
    assert "\\u8ba2" in armed.stdout
    for _ in range(2):
        httpx.post(
            f"{stack.sink_url}/refunds",
            json={"order_id": order_id, "amount_cents": 2500},
            timeout=10,
        ).raise_for_status()
    judged = crashtest("verdict", order_id)
    assert judged.returncode == 1, judged.stderr
    assert "duplicate" in judged.stdout
    as_json = crashtest("verdict", order_id, "--json")
    assert json.loads(as_json.stdout)["order_id"] == order_id
    made = crashtest("init-agent", "代理.py")
    assert made.returncode == 0, made.stderr
    assert (tmp_path / "代理.py").is_file()
