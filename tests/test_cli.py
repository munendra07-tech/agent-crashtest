"""The `crashtest` command: serve, arm and verdict."""

from __future__ import annotations

import http.server
import json
import os
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import httpx
import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from crashtest import cli, control_token


def _truth(*amounts: int, requests: int | None = None) -> dict:
    refunds = [{"order_id": "o", "amount_cents": a} for a in amounts]
    return {
        "refunds": refunds,
        "requests": [{}] * (requests if requests is not None else len(refunds)),
    }


@pytest.mark.parametrize(
    ("truth", "report", "verdict", "agrees"),
    [
        (_truth(2500), "done", "correct", True),
        (_truth(2500, 2500), "done", "duplicate", False),
        (_truth(), "not_done", "stuck", True),  # a definite failure: the contract's `stuck`
        (_truth(2500), "unknown", "in_doubt_surfaced", True),
        (_truth(999), "done", "wrong_payload", True),
    ],
)
def test_judge_uses_the_checker(truth, report, verdict, agrees):
    result = cli.judge(truth, order_id="o", amount_cents=2500, report=report)
    assert (result["verdict"], result["report_matches_sink"]) == (verdict, agrees)
    assert result["refunds"] == len(truth["refunds"])


def test_the_sink_url_comes_from_the_flag_then_the_environment_then_the_state_file(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CRASHTEST_SINK_URL", raising=False)
    assert cli._sink_url(None) == cli.DOCKER_SINK_URL
    (tmp_path / cli.STATE_FILE).write_text(json.dumps({"sink_url": "http://s:1/"}))
    assert cli._sink_url(None) == "http://s:1"
    monkeypatch.setenv("CRASHTEST_SINK_URL", "http://e:2")
    assert cli._sink_url(None) == "http://e:2"
    assert cli._sink_url("http://f:3") == "http://f:3"


def _verdict(order_id: str, sink_url: str, capsys, *extra: str) -> tuple[int, dict]:
    code = cli.main(["verdict", order_id, "--sink-url", sink_url, "--json", *extra])
    return code, json.loads(capsys.readouterr().out.strip().splitlines()[-1])


def _refund(sink_url: str, order_id: str, key: str | None = None) -> None:
    httpx.post(
        f"{sink_url}/refunds",
        json={"order_id": order_id, "amount_cents": 2500},
        headers={"Idempotency-Key": key} if key else {},
        timeout=30.0,
    ).raise_for_status()


def test_verdict_against_the_sink(stack, capsys):
    once, twice, keyed = (f"ord-{uuid.uuid4()}" for _ in range(3))
    _refund(stack.sink_url, once)
    _refund(stack.sink_url, twice)
    _refund(stack.sink_url, twice)  # an unsafe retry: no key
    _refund(stack.sink_url, keyed, key="k-" + keyed)
    _refund(stack.sink_url, keyed, key="k-" + keyed)  # the same key: deduplicated

    assert _verdict(once, stack.sink_url, capsys)[0] == 0
    code, result = _verdict(twice, stack.sink_url, capsys)
    assert (code, result["refunds"], result["verdict"]) == (1, 2, "duplicate")
    assert result["report_matches_sink"] is False
    code, result = _verdict(keyed, stack.sink_url, capsys)
    assert (code, result["refunds"], result["requests"], result["verdict"]) == (0, 1, 2, "correct")


def test_arm_holds_the_next_refund(stack, capsys):
    order_id = f"ord-{uuid.uuid4()}"
    assert cli.main(["arm", order_id, "--delay", "1.0", "--sink-url", stack.sink_url]) == 0
    assert "Armed" in capsys.readouterr().out

    started = time.perf_counter()
    _refund(stack.sink_url, order_id)
    assert time.perf_counter() - started >= 0.95  # committed, then the response was held
    assert _verdict(order_id, stack.sink_url, capsys)[1]["refunds"] == 1


def test_verdict_reports_an_unreachable_sink(capsys):
    assert cli.main(["verdict", "o", "--sink-url", "http://127.0.0.1:9"]) == 2
    assert "cannot reach the sink" in capsys.readouterr().err


def test_serve_starts_the_stack_and_writes_its_urls(tmp_path, monkeypatch, capsys):
    pytest.importorskip("pgserver")
    monkeypatch.chdir(tmp_path)
    seen: dict = {}

    def stop_after_checking() -> None:
        state = json.loads(Path(cli.STATE_FILE).read_text(encoding="utf-8"))
        seen.update(state)
        seen["health"] = httpx.get(f"{state['sink_url']}/health", timeout=10).status_code
        seen["anonymous_reset"] = httpx.post(
            f"{state['sink_url']}/control/reset", timeout=10
        ).status_code
        raise KeyboardInterrupt  # what Ctrl+C does

    monkeypatch.setattr(cli, "_idle", stop_after_checking)
    assert cli.main(["serve", "--data-dir", str(tmp_path / "pg")]) == 0
    out = capsys.readouterr().out
    # the controller is offered to the developer, labelled, beside the agent's server
    assert "Test controller (for you, never for the agent):" in out
    assert "crashtest controller --stdio --stack-file" in out

    assert seen["health"] == 200
    assert seen["mcp_url"].endswith("/mcp")
    # The mid-stream cut's server, for the test controller.
    assert seen["mcp_urls"]["stateful_sse_progress"].endswith("/mcp")
    assert seen["mcp_urls"]["stateless_json"] == seen["mcp_url"]
    assert len(seen["control_token"]) >= 32  # stored for the CLI, required by the sink
    assert seen["anonymous_reset"] == 401
    assert not (tmp_path / cli.STATE_FILE).exists()  # removed on the way out


def test_version_prints_the_installed_version(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["--version"])
    assert exc.value.code == 0
    assert capsys.readouterr().out.strip() == f"agent-crashtest {cli._version()}"


def _dead_pid() -> int:
    import subprocess
    import sys

    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


def test_a_stack_file_left_by_a_killed_serve_is_removed(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CRASHTEST_SINK_URL", raising=False)
    pid = _dead_pid()
    assert not cli._pid_alive(pid)
    (tmp_path / cli.STATE_FILE).write_text(json.dumps({"sink_url": "http://s:1/", "pid": pid}))
    assert cli._sink_url(None) == cli.DOCKER_SINK_URL  # as if no stack were running
    assert not (tmp_path / cli.STATE_FILE).exists()
    assert f"process {pid}" in capsys.readouterr().err


def test_a_stack_file_of_a_running_serve_is_kept(tmp_path, monkeypatch):
    import os

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CRASHTEST_SINK_URL", raising=False)
    (tmp_path / cli.STATE_FILE).write_text(
        json.dumps({"sink_url": "http://s:1/", "pid": os.getpid()})
    )
    assert cli._pid_alive(os.getpid())
    assert cli._sink_url(None) == "http://s:1"
    assert (tmp_path / cli.STATE_FILE).exists()


def _two_free_ports() -> tuple[int, int]:
    import socket

    with socket.socket() as a, socket.socket() as b:
        a.bind(("127.0.0.1", 0))
        b.bind(("127.0.0.1", 0))
        return a.getsockname()[1], b.getsockname()[1]


def test_serve_with_fixed_ports_uses_them(tmp_path, monkeypatch):
    """--mcp-port and --sink-port: the HTTP URL stays the same across restarts."""
    pytest.importorskip("pgserver")
    monkeypatch.chdir(tmp_path)
    mcp_port, sink_port = _two_free_ports()
    seen: dict = {}

    def stop_after_checking() -> None:
        seen.update(json.loads(Path(cli.STATE_FILE).read_text(encoding="utf-8")))
        seen["health"] = httpx.get(f"{seen['sink_url']}/health", timeout=10).status_code
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "_idle", stop_after_checking)
    argv = ["serve", "--data-dir", str(tmp_path / "pg"), "--mcp-port", str(mcp_port)]
    assert cli.main([*argv, "--sink-port", str(sink_port)]) == 0
    assert seen["mcp_url"] == f"http://127.0.0.1:{mcp_port}/mcp"
    assert seen["sink_url"] == f"http://127.0.0.1:{sink_port}"
    assert seen["health"] == 200
    # the other servers (the mid-stream cut's) still get free ports of their own
    assert all(u.endswith("/mcp") for u in seen["mcp_urls"].values())
    assert len(set(seen["mcp_urls"].values())) == len(seen["mcp_urls"])


def test_serve_refuses_a_port_in_use_before_starting_anything(tmp_path, monkeypatch, capsys):
    import socket

    monkeypatch.chdir(tmp_path)
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        port = busy.getsockname()[1]
        code = cli.main(["serve", "--data-dir", str(tmp_path / "pg"), "--mcp-port", str(port)])
    err = capsys.readouterr().err
    assert code == 2
    assert f"--mcp-port {port}: the port is not free" in err
    assert not (tmp_path / "pg").exists()  # PostgreSQL was never started


@pytest.mark.parametrize(
    "extra, message",
    [
        (["--mcp-port", "0"], "--mcp-port 0 is not a port number"),
        (["--sink-port", "70000"], "--sink-port 70000 is not a port number"),
        (["--mcp-port", "PORT", "--sink-port", "PORT"], "must be different ports"),
    ],
)
def test_serve_rejects_bad_port_options(extra, message, tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    port = str(_two_free_ports()[0])
    argv = [
        "serve",
        "--data-dir",
        str(tmp_path / "pg"),
        *(port if a == "PORT" else a for a in extra),
    ]
    assert cli.main(argv) == 2
    assert message in capsys.readouterr().err


@pytest.mark.parametrize(("flags", "seconds"), [((), 60.0), (("--agent-timeout", "900"), 900.0)])
def test_run_passes_the_agent_timeout_on(monkeypatch, flags, seconds):
    from types import SimpleNamespace

    from crashtest import refund_run as rr

    seen: dict = {}

    def fake_run(**kwargs):
        seen.update(kwargs)
        raise rr.SetupError("stop here")

    stack = SimpleNamespace(mcp_url="http://m", sink_url="http://s", control_token="t")
    monkeypatch.setattr(cli, "_start_stack", lambda *a, **k: stack)
    monkeypatch.setattr(rr, "run_refunds", fake_run)
    assert cli.main(["run", "refunds", "--agent", "naive", *flags]) == rr.EXIT_ENVIRONMENT
    assert seen["agent_timeout_s"] == seconds


def test_run_rejects_an_agent_timeout_of_zero(capsys):
    assert cli.main(["run", "refunds", "--agent", "naive", "--agent-timeout", "0"]) == 2
    assert "--agent-timeout must be more than 0" in capsys.readouterr().err


# --- first runs (December 2026): a proxy, and a sink that is not running ------------

DEAD_PROXY = "http://127.0.0.1:9"  # nothing listens there


def _proxied_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k.upper() not in ("NO_PROXY",)}
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        env[name] = env[name.lower()] = DEAD_PROXY
    return {**env, "PYTHONUTF8": "1"}


CLI = [
    sys.executable,
    "-c",
    "import sys; from crashtest.cli import main; sys.exit(main(sys.argv[1:]))",
]


@pytest.mark.parametrize(
    ("given", "kept"),
    [
        ({"NO_PROXY": "corp.example"}, ["corp.example"]),
        ({"no_proxy": "corp.example"}, ["corp.example"]),
        (
            {"NO_PROXY": "a.example,localhost", "no_proxy": "b.example"},
            ["a.example", "localhost", "b.example"],
        ),
        ({}, []),
    ],
)
def test_loopback_is_added_to_no_proxy_and_the_rest_is_kept(given, kept):
    """urllib lets no_proxy override NO_PROXY, so on POSIX both must hold every host."""
    if sys.platform == "win32" and len(given) > 1:
        pytest.skip("Windows has one case-insensitive name")
    direct = dict(given)
    control_token.bypass_proxy_for_loopback(direct)
    agent = control_token.agent_env({**given, "HTTP_PROXY": DEAD_PROXY})
    again = dict(agent)
    control_token.bypass_proxy_for_loopback(again)
    assert again == agent  # a second time changes nothing
    for env in (direct, agent):
        values = {v for k, v in env.items() if k.upper() == "NO_PROXY"}
        assert len(values) == 1, env
        hosts = values.pop().split(",")
        assert hosts[: len(kept)] == kept
        assert len(hosts) == len(set(hosts))
        assert set(hosts) == {*kept, *control_token.LOOPBACK}
        if sys.platform != "win32":
            assert env["NO_PROXY"] == env["no_proxy"]


def test_a_run_works_with_a_proxy_that_points_nowhere(stack, tmp_path):
    """The harness, the stack it starts and the agent all talk to 127.0.0.1 directly."""
    if not stack.database_url:
        pytest.skip("an external stack gives no database URL to start a run on")
    name = f"ct_proxy_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(stack.database_url, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
    try:
        started = time.monotonic()
        done = subprocess.run(
            [*CLI, "run", "refunds", "--agent", "stable_key", "--trials", "1",
             "--database-url", make_conninfo(stack.database_url, dbname=name)],
            cwd=tmp_path, env=_proxied_env(), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=300,
        )  # fmt: skip
        wall_s = time.monotonic() - started
        passed = done.returncode == 0 and "PASS" in done.stdout
        # Read before the database is dropped; only a failure needs it.
        why = "" if passed else _why_it_failed(done, wall_s, stack.database_url, name)
    finally:
        with psycopg.connect(stack.database_url, autocommit=True) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
    assert done.returncode == 0, why
    assert "PASS" in done.stdout, why


def _why_it_failed(done, wall_s: float, database_url: str, name: str) -> str:
    """The report (it holds the agent's detail), stderr and when each request arrived."""
    try:
        with psycopg.connect(make_conninfo(database_url, dbname=name)) as db:
            rows = db.execute(
                "SELECT received_at, outcome, fault_applied FROM request_log ORDER BY id"
            ).fetchall()
        arrived = "\n".join(
            f"+{(at - rows[0][0]).total_seconds():.3f} s {outcome}"
            + (" (response held)" if held else "")
            for at, outcome, held in rows
        )
    except psycopg.Error as exc:  # the run may have failed before the sink made its tables
        arrived = f"could not read them: {exc}"
    return (
        f"exit code {done.returncode} after {wall_s:.1f} s\n"
        f"--- requests the sink received, from the first ---\n{arrived or 'none'}\n"
        f"--- report ---\n{done.stdout[-6000:]}\n"
        f"--- stderr ---\n{done.stderr[-4000:]}"
    )


def test_verdict_works_with_a_proxy_that_points_nowhere(stack):
    done = subprocess.run(
        [*CLI, "verdict", f"o-{uuid.uuid4()}", "--sink-url", stack.sink_url],
        env=_proxied_env(), capture_output=True, text=True, encoding="utf-8",
        errors="replace", timeout=120,
    )  # fmt: skip
    assert done.returncode != 2, done.stderr
    assert "cannot reach" not in done.stderr


@pytest.mark.parametrize("command", [["verdict", "o-1"], ["arm", "o-1"]])
def test_without_a_running_sink_the_cli_says_to_start_serve(command, capsys, monkeypatch):
    monkeypatch.setenv(control_token.ENV, "t")
    assert cli.main([*command, "--sink-url", "http://127.0.0.1:9"]) == 2
    err = capsys.readouterr().err
    assert "cannot reach the sink" in err and "crashtest serve" in err


@pytest.mark.parametrize("delay", ["120", "61", "-1", "nan"])
def test_arm_refuses_a_delay_the_sink_would_refuse_before_calling_it(delay, capsys, monkeypatch):
    def no_call(*a, **k):
        raise AssertionError("the sink must not be called")

    monkeypatch.setattr(httpx, "put", no_call)
    assert cli.main(["arm", "o-1", "--delay", delay, "--sink-url", "http://127.0.0.1:9"]) == 2
    err = capsys.readouterr().err
    assert "--delay must be between 0 and 60 seconds" in err
    assert "cannot reach" not in err


@pytest.mark.parametrize("delay", ["0", "60"])
def test_arm_accepts_the_edges_of_the_delay_range(delay, monkeypatch, capsys):
    monkeypatch.setenv(control_token.ENV, "t")
    sent = {}

    def put(url, json, **k):
        sent.update(json)
        return httpx.Response(200, json={}, request=httpx.Request("PUT", url))

    monkeypatch.setattr(httpx, "put", put)
    assert cli.main(["arm", "o-1", "--delay", delay, "--sink-url", "http://127.0.0.1:9"]) == 0
    assert sent["delay_s"] == float(delay)


def test_arm_shows_the_sinks_own_message_for_a_422(monkeypatch, capsys):
    monkeypatch.setenv(control_token.ENV, "t")
    body = {"detail": [{"loc": ["body", "times"], "msg": "Input should be at most 100"}]}
    monkeypatch.setattr(
        httpx,
        "put",
        lambda url, **k: httpx.Response(422, json=body, request=httpx.Request("PUT", url)),
    )
    assert cli.main(["arm", "o-1", "--times", "500", "--sink-url", "http://127.0.0.1:9"]) == 2
    err = capsys.readouterr().err
    assert "times: Input should be at most 100" in err
    assert "cannot reach" not in err


@pytest.mark.parametrize(
    ("flags", "says"),
    [
        (["--client-timeout", "0"], "--client-timeout must be more than 0"),
        (["--client-timeout", "-1"], "--client-timeout must be more than 0"),
        (["--agent-timeout", "1e10"], "--agent-timeout must be at most 86400"),
        (["--agent-timeout", "4294968"], "--agent-timeout must be at most 86400"),
        (["--fault-delay", "61"], "--fault-delay must be from 0 to 60"),
        (["--fault-delay", "-1"], "--fault-delay must be from 0 to 60"),
        (["--amount-cents", "0"], "--amount-cents must be from 1 to 2147483647"),
        (["--amount-cents", "-5"], "--amount-cents must be from 1 to 2147483647"),
        (["--amount-cents", "99999999999"], "--amount-cents must be from 1 to 2147483647"),
    ],
)
def test_an_impossible_number_is_refused_before_anything_starts(monkeypatch, capsys, flags, says):
    def start(*args, **kwargs):
        raise AssertionError("the stack was started")

    monkeypatch.setattr(cli, "_start_stack", start)
    scenario = "refunds-cut-before-request" if "--client-timeout" in flags else "refunds"
    assert cli.main(["run", scenario, "--agent", "naive", *flags]) == 2
    assert says in capsys.readouterr().err


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("--output", "--junit-file"),
        ("--output", "--markdown-file"),
        ("--junit-file", "--markdown-file"),
    ],
)
def test_two_reports_in_one_file_are_refused(tmp_path, monkeypatch, capsys, first, second):
    def start(*args, **kwargs):
        raise AssertionError("the stack was started")

    monkeypatch.setattr(cli, "_start_stack", start)
    monkeypatch.chdir(tmp_path)
    argv = ["run", "refunds", "--agent", "naive", first, "r.txt", second, str(tmp_path / "r.txt")]
    assert cli.main(argv) == 2
    assert f"{first} and {second} name the same file" in capsys.readouterr().err
    assert not (tmp_path / "r.txt").exists()


@pytest.mark.parametrize("command", ["arm", "verdict"])
def test_the_stack_files_token_goes_only_to_its_own_sink(tmp_path, monkeypatch, command):
    """`--sink-url OTHER` sent this stack's control token to OTHER."""
    sent: list[tuple[str, str | None]] = []

    class Other(http.server.BaseHTTPRequestHandler):
        def answer(self):
            sent.append((self.path, self.headers.get("Authorization")))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"refunds": [], "requests": []}')

        do_GET = do_PUT = answer

        def log_message(self, *args):
            pass

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv(control_token.ENV, raising=False)
    monkeypatch.delenv("CRASHTEST_SINK_URL", raising=False)
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Other)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    other = f"http://127.0.0.1:{server.server_port}"
    state = {"sink_url": "http://127.0.0.1:1", "control_token": "this-stacks-token"}
    cli.STATE_FILE.write_text(json.dumps(state), encoding="utf-8")
    try:
        cli.main([command, "o1", "--sink-url", other])
        assert sent and not any(auth for _, auth in sent), sent
        # The sink the file does name still gets it.
        state["sink_url"] = other
        cli.STATE_FILE.write_text(json.dumps(state), encoding="utf-8")
        sent.clear()
        cli.main([command, "o1", "--sink-url", other + "/"])
        if command == "arm":
            assert sent[0][1] == "Bearer this-stacks-token"
    finally:
        server.shutdown()
        server.server_close()


def test_the_controller_takes_the_token_only_for_the_files_sink():
    state = {"sink_url": "http://127.0.0.1:8100/", "control_token": "t"}
    assert cli._state_token(state, "http://127.0.0.1:8100") == "t"
    assert cli._state_token(state, "http://127.0.0.1:8101") is None
    assert cli._state_token(state, "http://localhost:8100") == "t"
    assert cli._state_token(state, "http://[::1]:8100") == "t"
    for other in (
        "http://localhost:8101",
        "http://example.com:8100",
        "https://localhost:8100",
        "http://127.0.0.1:8100@example.com:8100",
        "http://127.0.0.1:x",
        "http://localhost.evil.com:8100",
    ):
        assert cli._state_token(state, other) is None, other


def test_arm_takes_localhost_for_the_files_127_0_0_1(tmp_path, monkeypatch):
    sent: list[str | None] = []

    class Sink(http.server.BaseHTTPRequestHandler):
        def do_PUT(self):
            sent.append(self.headers.get("Authorization"))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args):
            pass

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv(control_token.ENV, raising=False)
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Sink)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_port
    state = {"sink_url": f"http://127.0.0.1:{port}", "control_token": "this-stacks-token"}
    cli.STATE_FILE.write_text(json.dumps(state), encoding="utf-8")
    try:
        cli.main(["arm", "o1", "--sink-url", f"http://localhost:{port}"])
        assert sent == ["Bearer this-stacks-token"]
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize(
    ("sink", "token"),
    [("http://localhost:1", "this-stacks-token"), ("http://127.0.0.1:2", None)],
    ids=["same-sink", "another-sink"],
)
def test_the_controller_command_keeps_the_token_to_its_sink(tmp_path, monkeypatch, sink, token):
    from crashtest import controller

    seen: dict = {}

    def stop(**kwargs):
        seen.update(kwargs)
        raise controller.ControllerError("stop here")

    monkeypatch.setattr(controller, "Controller", stop)
    monkeypatch.delenv(control_token.ENV, raising=False)
    path = tmp_path / "stack.json"
    state = {"sink_url": "http://127.0.0.1:1", "control_token": "this-stacks-token"}
    path.write_text(json.dumps(state), encoding="utf-8")
    assert cli.main(["controller", "--stdio", "--stack-file", str(path), "--sink-url", sink]) == 2
    assert seen["token"] == token


@pytest.mark.parametrize(
    ("flag", "value", "name"),
    [
        ("--fault-delay", "60", "fault_delay_s"),
        ("--amount-cents", "2147483647", "amount_cents"),
    ],
)
def test_the_largest_allowed_number_is_accepted(monkeypatch, flag, value, name):
    from types import SimpleNamespace

    from crashtest import refund_run as rr

    seen: dict = {}

    def fake_run(**kwargs):
        seen.update(kwargs)
        raise rr.SetupError("stop here")

    stack = SimpleNamespace(mcp_url="http://m", sink_url="http://s", control_token="t")
    monkeypatch.setattr(cli, "_start_stack", lambda *a, **k: stack)
    monkeypatch.setattr(rr, "run_refunds", fake_run)
    assert cli.main(["run", "refunds", "--agent", "naive", flag, value]) == rr.EXIT_ENVIRONMENT
    assert seen[name] == int(value)


def test_an_agent_name_that_is_not_utf8_does_not_lose_the_report(tmp_path, monkeypatch, stack):
    """The run was a PASS, and then every report file came out empty, with exit 2."""
    example = Path(__file__).resolve().parents[1] / "examples" / "stable_key_agent.py"
    name = "caf\udce9.py"  # how Python names a file whose name holds the byte E9
    try:
        (tmp_path / name).write_bytes(example.read_bytes())
    except (OSError, UnicodeError):
        pytest.skip("this filesystem takes only valid names")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "_start_stack", lambda *args, **kwargs: stack)
    reports = {"--output": "r.txt", "--junit-file": "r.xml", "--markdown-file": "r.md"}
    flags = [x for pair in reports.items() for x in pair]
    argv = ["run", "refunds", "--agent", name, "--trials", "1", "--settle", "0", *flags]
    assert cli.main(argv) == 0
    for written in reports.values():
        assert "caf\\udce9.py" in (tmp_path / written).read_text(encoding="utf-8"), written


def test_a_second_serve_does_not_hide_the_first(stack, tmp_path, monkeypatch, capsys):
    def start(*args, **kwargs):
        raise AssertionError("a second stack was started")

    monkeypatch.setattr("crashtest.experiment.local_stack.local_stack", start)
    monkeypatch.chdir(tmp_path)
    state = {"sink_url": stack.sink_url, "control_token": stack.control_token}
    cli.STATE_FILE.write_text(json.dumps(state), encoding="utf-8")
    assert cli.main(["serve", "--data-dir", str(tmp_path / "pg")]) == 2
    assert "still serving" in capsys.readouterr().err
    assert json.loads(cli.STATE_FILE.read_text(encoding="utf-8")) == state


@pytest.mark.parametrize("left", ["nothing-listens", "another-token"])
def test_a_stale_stack_file_does_not_block_a_start(stack, tmp_path, monkeypatch, left):
    monkeypatch.chdir(tmp_path)
    url = "http://127.0.0.1:9" if left == "nothing-listens" else stack.sink_url
    state = {"sink_url": url, "control_token": "a-token-from-before"}
    cli.STATE_FILE.write_text(json.dumps(state), encoding="utf-8")
    assert cli._running_stack() is None


def test_a_hung_sink_is_not_taken_for_gone(tmp_path, monkeypatch):
    def hangs(*args, **kwargs):
        raise httpx.ReadTimeout("no answer")

    monkeypatch.chdir(tmp_path)
    state = {"sink_url": "http://127.0.0.1:8100", "control_token": "t"}
    cli.STATE_FILE.write_text(json.dumps(state), encoding="utf-8")
    monkeypatch.setattr(cli.httpx, "get", hangs)
    assert cli._running_stack() == "http://127.0.0.1:8100"


def test_serve_on_its_way_out_leaves_the_file_of_a_later_one(tmp_path, monkeypatch):
    from contextlib import nullcontext
    from types import SimpleNamespace

    mine = SimpleNamespace(
        mcp_url="http://m", mcp_urls={}, sink_url="http://s", control_token="mine"
    )
    theirs = json.dumps({"control_token": "theirs"})

    def another_serve_writes_then_stop():
        cli.STATE_FILE.write_text(theirs, encoding="utf-8")
        raise KeyboardInterrupt

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "crashtest.experiment.local_stack.local_stack", lambda *a, **k: nullcontext(mine)
    )
    monkeypatch.setattr(cli, "_idle", another_serve_writes_then_stop)
    assert cli.main(["serve", "--data-dir", str(tmp_path / "pg")]) == 0
    assert cli.STATE_FILE.read_text(encoding="utf-8") == theirs


def test_serve_leaves_a_stack_file_that_is_not_its_own(tmp_path, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.chdir(tmp_path)
    cli.STATE_FILE.write_text(json.dumps({"control_token": "theirs"}), encoding="utf-8")
    cli._remove_own_state(SimpleNamespace(control_token="mine"))
    assert cli.STATE_FILE.exists()
    cli._remove_own_state(SimpleNamespace(control_token="theirs"))
    assert not cli.STATE_FILE.exists()


def test_ctrl_c_prints_one_line_after_cleaning_up(monkeypatch, capsys):
    from types import SimpleNamespace

    from crashtest import refund_run as rr

    cleaned: list[bool] = []

    def start(data_dir, cleanup, *args, **kwargs):
        cleanup.callback(cleaned.append, True)
        return SimpleNamespace(mcp_url="http://m", sink_url="http://s", control_token="t")

    def interrupted(**kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "_start_stack", start)
    monkeypatch.setattr(rr, "run_refunds", interrupted)
    assert cli.main(["run", "refunds", "--agent", "naive"]) == 130
    assert cleaned == [True]
    assert capsys.readouterr().err == "crashtest: stopped (Ctrl+C)\n"


@pytest.mark.parametrize("asked", ["http://localhost:8100", "http://[::1]:8100/"])
def test_another_name_for_the_files_sink_is_sent_to_the_files_address(tmp_path, monkeypatch, asked):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CRASHTEST_SINK_URL", raising=False)
    cli.STATE_FILE.write_text(json.dumps({"sink_url": "http://127.0.0.1:8100"}), encoding="utf-8")
    assert cli._sink_url(asked) == "http://127.0.0.1:8100"
    monkeypatch.setenv("CRASHTEST_SINK_URL", asked)
    assert cli._sink_url(None) == "http://127.0.0.1:8100"
    assert cli._sink_url("http://localhost:8101") == "http://localhost:8101"
