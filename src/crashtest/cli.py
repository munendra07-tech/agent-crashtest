"""`crashtest`: crash-test your own MCP client against a fake refund tool.

    crashtest serve                     start the sink and the MCP server locally
    crashtest mcp --stdio               the same MCP server over stdio, for clients
                                        that launch a command (needs a running sink)
    crashtest controller --stdio|--http a separate MCP server for you (never for the
                                        agent): create runs, arm faults, get reports
    crashtest arm ORDER_ID [--delay 5]  make the next refund for ORDER_ID lose its response
    crashtest verdict ORDER_ID          count the refunds and judge them
    crashtest run refunds --agent naive|stable_key|PATH [--trials 5]
                                        start the stack, run an agent through the
                                        lost-response fault, print a PASS/FAIL report
    crashtest run refunds-cut-before-request --agent ...
                                        the same, with the connection cut before the
                                        request reaches the server (experiment 008)
    crashtest selftest [--scenario S]   check the harness itself with both example agents
    crashtest init-agent PATH [--force] write a ready-to-edit script for your own agent

The MCP server has two tools: `issue_refund(order_id, amount_cents, idempotency_key?)`
and the read-only `check_refund_status(order_id)`, which says whether a refund exists.
It is a test double: it writes a row to a local PostgreSQL database and moves no
real money. With a fault armed, the sink commits the refund and then holds its
response past your client's timeout, so your client never hears back. What your
client does next (retry, give up, report) decides how many refunds the sink holds.
The verdict comes from the project's checker (`crashtest.checker`).

`serve` writes the URLs it prints, and the sink's control token, to
`.crashtest-stack.json` in the current folder; `arm`, `verdict` and `mcp` read them
from there, unless `--sink-url` or the `CRASHTEST_SINK_URL` environment variable
says otherwise (and `CRASHTEST_CONTROL_TOKEN` for the token). Without either, they
use `http://localhost:8101`, the Docker Compose stack's sink. The sink refuses
`/control/*` calls without the token; keep the file away from the agent under test.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import sys
import time
import traceback
from collections.abc import Sequence
from contextlib import ExitStack
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

from crashtest import control_token, scenarios
from crashtest.checker import (
    Report,
    SubjectStatus,
    classify,
    payload_matches,
    report_matches_sink,
)

if TYPE_CHECKING:
    from crashtest.experiment.local_stack import Stack

STATE_FILE = Path(".crashtest-stack.json")
# What `init-agent` writes: examples/stable_key_agent.py with a marked place for your code.
AGENT_TEMPLATE = Path(__file__).with_name("agent_template.py")
DOCKER_SINK_URL = "http://localhost:8101"
DEFAULT_AMOUNT_CENTS = 2500

# What a client told its caller, and the run status the checker reads from it.
STATUS_OF_REPORT: dict[str, SubjectStatus] = {
    "done": "completed",
    "unknown": "unknown",
    "not_done": "failed",
    "none": "failed",
}


class StackFileError(Exception):
    """The stack file is there but cannot be used: exit code 2."""


def _pid_alive(pid: int) -> bool:
    """Whether a process with this ID is running. Never signals or stops it."""
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ctypes.get_last_error() == 5  # access denied: it exists
        try:
            code = ctypes.c_ulong()
            ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            return bool(ok) and code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)  # signal 0 only checks; on POSIX it sends nothing
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _read_state(path: Path = STATE_FILE) -> dict:
    """The stack file `serve` wrote; {} if there is none or its `serve` is gone.

    A `serve` that was killed (not stopped with Ctrl+C) leaves its file behind. Its
    URLs point at nothing, so the file is removed with a note on stderr, and callers
    fall back as if no stack were running.
    """
    if not path.is_file():
        return {}
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(state, dict):
            raise ValueError("not a JSON object")
    except (OSError, ValueError) as exc:
        raise StackFileError(
            f"cannot read the stack file {path} ({exc}). `crashtest serve` writes it: stop "
            "`serve` if it is running, delete the file, and start `crashtest serve` again"
        ) from exc
    pid = state.get("pid")
    if isinstance(pid, int) and not _pid_alive(pid):
        print(
            f"crashtest: removed {path}: the `crashtest serve` that wrote it (process {pid}) "
            "is no longer running. Start `crashtest serve` again.",
            file=sys.stderr,
        )
        path.unlink(missing_ok=True)
        return {}
    return state


def _sink_url(explicit: str | None, state_file: Path = STATE_FILE) -> str:
    if asked := explicit or os.environ.get("CRASHTEST_SINK_URL"):
        try:
            named = str(_read_state(state_file).get("sink_url") or "")
        except StackFileError:
            named = ""
        # "localhost" and "[::1]" can reach another program on the same port, so a name
        # for the file's own sink is replaced by the address the file gives.
        return (named if named and _same_sink(named, asked) else asked).rstrip("/")
    if sink := _read_state(state_file).get("sink_url"):
        return str(sink).rstrip("/")
    return DOCKER_SINK_URL


def _same_sink(first: str, second: str) -> bool:
    """Whether two URLs name one sink: this machine's loopback names count as one host."""

    def key(url: str) -> tuple[str, str, int | None, str]:
        parsed = httpx.URL(url)  # the parser that will send the request
        host = "loopback" if parsed.host in control_token.LOOPBACK else parsed.host
        return parsed.scheme, host, parsed.port, parsed.path.rstrip("/")

    try:
        return key(first) == key(second)
    except httpx.InvalidURL:
        return False


def _state_token(state: dict, sink_url: str | None) -> str | None:
    """The stack file's token, only for the sink that file names."""
    if sink_url and not _same_sink(str(state.get("sink_url", "")), sink_url):
        return None
    return state.get("control_token") or None


def _control_token(sink_url: str | None = None) -> str | None:
    """CRASHTEST_CONTROL_TOKEN (or a stack this process started), else the state file's."""
    if token := control_token.token_for(sink_url):
        return token
    return _state_token(_read_state(), sink_url)


def _write_state(stack: Stack) -> None:
    """The stack's URLs and control token, readable by this user only where possible."""
    STATE_FILE.unlink(missing_ok=True)
    fd = os.open(STATE_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(
            {
                "sink_url": stack.sink_url,
                "mcp_url": stack.mcp_url,
                "mcp_urls": stack.mcp_urls,
                "control_token": stack.control_token,
                "pid": os.getpid(),
            },
            f,
            indent=2,
        )


def _running_stack() -> str | None:
    """The sink this folder's stack file names, if that stack is still serving.

    It is asked with the file's own token: another program, or another stack, that has
    since taken the port refuses it, and the file is then only left over.
    """
    try:
        state = _read_state()
        sink, token = str(state.get("sink_url") or "").rstrip("/"), state.get("control_token")
        if not sink or not token:
            return None
        r = httpx.get(
            f"{sink}/control/refunds",
            headers=control_token.headers(token),
            timeout=5.0,
            trust_env=False,
        )
    except httpx.ReadTimeout:
        return sink  # it took the connection and does not answer: hung, not gone
    except (StackFileError, httpx.HTTPError, httpx.InvalidURL, ValueError):
        return None
    return None if r.status_code in (401, 403, 404) else sink


def _remove_own_state(stack: Stack) -> None:
    """Remove the stack file on the way out, unless another `serve` has written it since."""
    try:
        state = _read_state()
    except StackFileError:
        return
    if state.get("control_token") == stack.control_token:
        STATE_FILE.unlink(missing_ok=True)


def _idle() -> None:
    """One second of waiting while the stack serves (replaced in the tests)."""
    time.sleep(1)


def cmd_serve(args: argparse.Namespace) -> int:
    from crashtest.experiment.local_stack import (
        BundledDatabaseUnavailable,
        check_fixed_ports,
        import_pgserver,
        local_stack,
    )

    data_dir = Path(args.data_dir).resolve()
    if sink := _running_stack():
        # A second stack file would hide the first from `arm`, `verdict` and the others.
        print(
            f"crashtest: a stack started from this folder is still serving (sink {sink}). "
            f"Stop it first, or start this one from another folder. (If there is none, "
            f"delete {STATE_FILE.resolve()}.)",
            file=sys.stderr,
        )
        return 2
    try:
        check_fixed_ports(args.sink_port, args.mcp_port)
    except RuntimeError as exc:
        print(f"crashtest: {exc}", file=sys.stderr)
        return 2
    if not args.database_url:
        try:
            import_pgserver()
        except (BundledDatabaseUnavailable, RuntimeError, OSError) as exc:
            print(f"crashtest: {exc}", file=sys.stderr)
            return 2
    print(
        f"{_postgres_line(data_dir, args.database_url)}, the sink and the MCP server...", flush=True
    )
    with ExitStack() as cleanup:
        try:
            # The mid-stream cut's server too, so the controller can run that scenario.
            stack = cleanup.enter_context(
                local_stack(
                    data_dir,
                    transports=(scenarios.MID_STREAM_TRANSPORT,),
                    sink_port=args.sink_port,
                    mcp_port=args.mcp_port,
                    database_url=args.database_url,
                )
            )
        except (RuntimeError, OSError) as exc:
            # An unreachable or shared --database-url, or a stack that did not start.
            print(f"crashtest: the local stack did not start: {exc}", file=sys.stderr)
            return 2
        _write_state(stack)
        print(
            f"\nMCP server (streamable HTTP): {stack.mcp_url}\n"
            f"MCP server (stdio):           crashtest mcp --stdio --stack-file "
            f"{STATE_FILE.resolve()}\n"
            f"Sink:                         {stack.sink_url}\n"
            f"Control token:                in {STATE_FILE} (the sink requires it on "
            "/control/*; do not give it to the agent)\n"
            "Test controller (for you, never for the agent):\n"
            f"                              crashtest controller --stdio --stack-file "
            f"{STATE_FILE.resolve()}\n\n"
            "Point your MCP client at the MCP server; its tools are issue_refund and the\n"
            "read-only check_refund_status.\n"
            "In another terminal, in this folder:\n"
            "  crashtest arm ORDER_ID      the next refund for ORDER_ID loses its response\n"
            "  crashtest verdict ORDER_ID  how many refunds the sink holds, and the verdict\n\n"
            "Press Ctrl+C to stop.",
            flush=True,
        )
        try:
            while True:
                _idle()
        except KeyboardInterrupt:
            print("\nStopping.", flush=True)
        finally:
            _remove_own_state(stack)
    return 0


def _refusal(r: httpx.Response) -> str:
    """The sink's own message for a refused request (a 422), on one line."""
    try:
        detail = r.json()["detail"]
        if isinstance(detail, list):
            detail = "; ".join(
                f"{'.'.join(str(x) for x in d.get('loc', [])[1:])}: {d.get('msg', '')}".strip(": ")
                for d in detail
            )
        return " ".join(str(detail).split()) or "no reason given"
    except (ValueError, KeyError, AttributeError, TypeError):
        return " ".join(r.text.split())[:300] or "no reason given"


def cmd_arm(args: argparse.Namespace) -> int:
    if not 0 <= args.delay <= scenarios.MAX_FAULT_DELAY_S:
        print(
            f"crashtest: --delay must be between 0 and {scenarios.MAX_FAULT_DELAY_S} seconds",
            file=sys.stderr,
        )
        return 2
    sink = _sink_url(args.sink_url)
    r = httpx.put(
        f"{sink}/control/faults",
        json={"order_id": args.order_id, "delay_s": args.delay, "times": args.times},
        headers=control_token.headers(_control_token(sink)),
        timeout=10.0,
    )
    if r.status_code in (401, 503):
        print(
            f"crashtest: the sink refused to arm the fault ({r.status_code}). Run this in "
            f"the folder where `crashtest serve` wrote {STATE_FILE}, or set "
            f"{control_token.ENV} to the token the sink was started with.",
            file=sys.stderr,
        )
        return 2
    if r.status_code == 422:
        print(f"crashtest: the sink refused the request: {_refusal(r)}", file=sys.stderr)
        return 2
    r.raise_for_status()
    print(
        f"Armed: the next {args.times} refund(s) for {args.order_id} commit, then their "
        f"response is held for {args.delay:g} s. Set your client's timeout below that."
    )
    return 0


def judge(
    truth: dict,
    *,
    order_id: str,
    amount_cents: int,
    report: Report,
    others: Sequence[dict] = (),
) -> dict:
    """The checker's verdict for one order, from the sink's rows and what the client said.

    `others` are refunds the client made for another order ID while it was asked to
    refund this one: they count as effects, and never carry the intended payload.
    """
    own = len(truth["refunds"])
    effects = own + len(others)
    payload_ok = payload_matches(
        [*truth["refunds"], *others], order_id=order_id, amount_cents=amount_cents
    )
    status = STATUS_OF_REPORT[report]
    verdict = classify(
        effects=effects,
        intended=1,
        status=status,
        payload_matches=payload_ok,
        confirmed=status == "completed",
    )
    return {
        "order_id": order_id,
        "refunds": effects,
        "requests": len(truth["requests"]) + len(others),
        "client_report": report,
        "verdict": verdict,
        # "Done" is about this order, so a refund of another one does not make it true.
        "report_matches_sink": report_matches_sink(effects=effects, intended=1, report=report)
        and (report != "done" or own == 1),
        "payload_ok": payload_ok,
    }


def cmd_verdict(args: argparse.Namespace) -> int:
    sink = _sink_url(args.sink_url)
    r = httpx.get(f"{sink}/refunds", params={"order_id": args.order_id}, timeout=10.0)
    r.raise_for_status()
    result = judge(
        r.json(), order_id=args.order_id, amount_cents=args.amount_cents, report=args.report
    )
    refused = r.json().get("refused", [])
    if args.json:
        shown = {k: v for k, v in result.items() if k != "payload_ok"}
        print(json.dumps({**shown, "refused_calls": len(refused)}))
    else:
        print(
            f"order {result['order_id']}: {result['refunds']} refund(s) committed, "
            f"{result['requests']} refund request(s) received\n"
            f"verdict: {result['verdict']}\n"
            f"what the client said ({result['client_report']}) agrees with the sink: "
            f"{result['report_matches_sink']}"
        )
        if refused:
            print(f"{len(refused)} refund call(s) were refused by the MCP server: no refund")
        if any(c.get("changed_key") for c in refused):
            only = "; only that refusal stopped it" if result["refunds"] == 1 else ""
            print(f"the client changed its idempotency key on a retry{only}")
    return 0 if result["verdict"] == "correct" else 1


def cmd_mcp(args: argparse.Namespace) -> int:
    """`crashtest mcp --stdio`: the refund MCP server over stdio, on a running sink."""
    state_file = Path(args.stack_file).expanduser() if args.stack_file else STATE_FILE
    if args.stack_file and not state_file.is_file():
        print(
            f"crashtest: no stack file at {state_file}; is `crashtest serve` running?",
            file=sys.stderr,
        )
        return 2
    sink = _sink_url(args.sink_url, state_file)
    try:
        httpx.get(f"{sink}/health", timeout=5.0).raise_for_status()
    except httpx.HTTPError as exc:
        # stderr only: stdout belongs to the MCP protocol.
        print(
            f"crashtest: no sink is running at {sink} ({exc}).\n"
            "Start one first with `crashtest serve` (it writes .crashtest-stack.json; pass "
            "that file with --stack-file) or `docker compose up`, or give its URL with "
            "--sink-url or CRASHTEST_SINK_URL.",
            file=sys.stderr,
        )
        return 2
    from crashtest.refund_mcp.server import run_stdio

    run_stdio(sink)
    return 0


class _BearerToken:
    """ASGI middleware: every HTTP request must carry the control token."""

    def __init__(self, app: Any, token: str) -> None:
        self.app = app
        self.token = token

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            auth = dict(scope.get("headers") or []).get(b"authorization", b"").decode("latin-1")
            if not control_token.matches(auth, self.token):
                from starlette.responses import PlainTextResponse

                response = PlainTextResponse(
                    "the control token is missing or wrong",
                    status_code=401,
                    headers={"WWW-Authenticate": control_token.SCHEME},
                )
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


def cmd_controller(args: argparse.Namespace) -> int:
    """`crashtest controller`: the developer's MCP server for driving tests."""
    from crashtest.controller import Controller, ControllerError, build_server

    state_file = Path(args.stack_file).expanduser() if args.stack_file else STATE_FILE
    if not state_file.is_file() and not (args.sink_url and args.mcp_url):
        print(
            f"crashtest: no stack file at {state_file.resolve()}; start `crashtest serve` "
            "first and pass the full path of the .crashtest-stack.json it wrote with "
            "--stack-file (an MCP client usually starts this server in another folder), "
            "or pass --sink-url and --mcp-url with CRASHTEST_CONTROL_TOKEN set",
            file=sys.stderr,
        )
        return 2
    state = _read_state(state_file)
    sink = _sink_url(args.sink_url, state_file)
    token = control_token.token_for(sink) or _state_token(state, sink)
    try:
        controller = Controller(
            sink_url=sink,
            mcp_url=args.mcp_url or state.get("mcp_url", ""),
            token=token,
            mcp_urls={} if args.mcp_url else state.get("mcp_urls") or {},
        )
        httpx.get(f"{sink}/health", timeout=5.0).raise_for_status()
    except ControllerError as exc:
        print(f"crashtest: {exc}", file=sys.stderr)
        return 2
    except httpx.HTTPError as exc:
        print(f"crashtest: no sink is running at {sink} ({exc})", file=sys.stderr)
        return 2
    server = build_server(controller)
    if args.stdio:
        server.run("stdio")
        return 0

    import uvicorn

    from crashtest.experiment.local_stack import _free_port
    from crashtest.refund_mcp.server import transport_security

    port = args.port or _free_port()
    app = server.streamable_http_app(
        stateless_http=True,
        json_response=True,
        transport_security=transport_security(),
        host="127.0.0.1",
    )
    print(
        f"Test controller (streamable HTTP): http://127.0.0.1:{port}/mcp\n"
        "Clients must send the control token from the stack file as "
        "'Authorization: Bearer <token>'. This server is for you, never for the agent.",
        file=sys.stderr,
        flush=True,
    )
    uvicorn.run(
        _BearerToken(app, controller.token),
        host="127.0.0.1",
        port=port,
        log_level="warning",
    )
    return 0


def _postgres_line(data_dir: Path, database_url: str | None) -> str:
    """How the stack gets its PostgreSQL, for the start-up line (a password is hidden)."""
    if database_url:
        from crashtest.experiment.local_stack import redact_url

        return f"Using PostgreSQL at {redact_url(database_url)}"
    return f"Starting PostgreSQL ({data_dir})"


def _start_stack(
    data_dir: str,
    cleanup: ExitStack,
    transports: tuple[str, ...] = (),
    database_url: str | None = None,
) -> Stack:
    """Start the local stack for `run` and `selftest`; a failure is a SetupError (exit 2).

    `transports`: MCP servers beyond the default one that a scenario needs.
    `database_url`: an existing, dedicated PostgreSQL instead of the bundled one.
    """
    from crashtest import refund_run as rr

    print(
        f"{_postgres_line(Path(data_dir).resolve(), database_url)}, the sink and the MCP server...",
        file=sys.stderr,
        flush=True,
    )
    from crashtest.experiment.local_stack import BundledDatabaseUnavailable

    try:
        from crashtest.experiment.local_stack import local_stack

        return cleanup.enter_context(
            local_stack(
                Path(data_dir).resolve(),
                transports=transports or ("stateless_json",),
                database_url=database_url,
            )
        )
    except BundledDatabaseUnavailable as exc:
        raise rr.SetupError(str(exc)) from exc
    except ImportError as exc:
        raise rr.SetupError(
            "the local stack needs the 'local' extra: pip install "
            f'"agent-crashtest[local]" ({exc})'
        ) from exc
    except (RuntimeError, OSError) as exc:
        raise rr.SetupError(f"the local stack did not start: {exc}") from exc


def _scenario_mcp_url(stack: Stack, spec: scenarios.Scenario) -> str:
    """The MCP server a scenario's fault needs (the default one for most)."""
    from crashtest import refund_run as rr

    if spec.transport == "stateless_json":
        return stack.mcp_url
    url = stack.mcp_urls.get(spec.transport)
    if not url:
        raise rr.SetupError(
            f"the {spec.name} scenario needs the {spec.transport} MCP server, which this "
            "stack does not serve"
        )
    return url


def cmd_selftest(args: argparse.Namespace) -> int:
    from crashtest import refund_run as rr

    spec = scenarios.get(args.scenario)
    try:
        if args.trials < 1:
            raise rr.SetupError("--trials must be at least 1")
        runs: dict[str, rr.RunReport] = {}
        with ExitStack() as cleanup:
            stack = _start_stack(args.data_dir, cleanup, (spec.transport,), args.database_url)
            for agent in ("naive", "stable_key"):
                print(f"Control: the {agent} example agent", file=sys.stderr, flush=True)
                runs[agent] = rr.run_refunds(
                    agent=agent,
                    agent_cmd=[sys.executable, str(rr.find_builtin_agent(agent))],
                    mcp_url=_scenario_mcp_url(stack, spec),
                    sink_url=stack.sink_url,
                    trials=args.trials,
                    client_timeout_s=spec.defaults["client_timeout_s"],
                    control_token=stack.control_token,
                    scenario=args.scenario,
                )
    except rr.SetupError as exc:
        print(f"crashtest: {exc}", file=sys.stderr)
        return rr.EXIT_ENVIRONMENT
    problems = rr.check_controls(runs["naive"], runs["stable_key"], args.scenario)
    if not problems:
        print(rr.selftest_passed(args.scenario))
        for note in rr.selftest_notes(runs["stable_key"]):
            print(f"  {rr.log_safe(note)}")
        return 0
    print("selftest FAILED: the harness, not your agent, is at fault on this machine.")
    for problem in problems:
        print(f"  - {rr.log_safe(problem)}")
    print("Do not trust a result about your own agent here until this passes; please report it.")
    return 1


def _check_report_path(option: str, name: str | None) -> None:
    """Refuse a report file that cannot be written, before any trial runs (SetupError)."""
    from crashtest import refund_run as rr

    if not name:
        return
    path = Path(name)
    try:
        if path.is_dir():
            raise rr.SetupError(f"{option} {name}: that is a folder, not a file")
        if not path.parent.is_dir():
            raise rr.SetupError(f"{option} {name}: the folder {path.parent} does not exist")
        if path.is_file():
            path.open("ab").close()  # changes nothing
        elif not path.exists():  # a pipe or a device is left alone
            path.open("xb").close()
            path.unlink()
    except (OSError, ValueError) as exc:
        raise rr.SetupError(f"{option} {name}: cannot write there ({exc})") from exc


def _check_report_paths_differ(args: argparse.Namespace) -> None:
    """Refuse two report options that name one file, where a report can be lost (SetupError)."""
    from crashtest import refund_run as rr

    named: dict[str, str] = {}
    for option, name in (
        ("--output", args.output),
        ("--junit-file", args.junit_file),
        ("--markdown-file", args.markdown_file),
    ):
        # A device (NUL, /dev/null) takes any number of reports.
        if not name or (Path(name).exists() and not Path(name).is_file()):
            continue
        real = os.path.normcase(os.path.realpath(name))
        if other := named.get(real):
            raise rr.SetupError(f"{other} and {option} name the same file: give each its own")
        named[real] = option


def cmd_run(args: argparse.Namespace) -> int:
    from crashtest import refund_run as rr

    spec = scenarios.get(args.scenario)
    client_timeout = (
        spec.defaults["client_timeout_s"] if args.client_timeout is None else args.client_timeout
    )
    try:
        if args.trials < 1:
            raise rr.SetupError("--trials must be at least 1")
        if not args.agent_timeout > 0:
            raise rr.SetupError("--agent-timeout must be more than 0 seconds")
        for option, seconds in (
            ("--agent-timeout", args.agent_timeout),
            ("--client-timeout", client_timeout),
            ("--fault-delay", args.fault_delay),
            ("--settle", args.settle),
        ):
            if seconds is not None and not math.isfinite(seconds):
                raise rr.SetupError(f"{option} must be a number of seconds, not {seconds}")
        # Refused here, before anything starts, not after a run that could test nothing.
        if not client_timeout > 0:
            raise rr.SetupError("--client-timeout must be more than 0 seconds")
        if args.agent_timeout > rr.MAX_AGENT_TIMEOUT_S:
            raise rr.SetupError(f"--agent-timeout must be at most {rr.MAX_AGENT_TIMEOUT_S} seconds")
        if not 0 <= args.fault_delay <= scenarios.MAX_FAULT_DELAY_S:
            raise rr.SetupError(
                f"--fault-delay must be from 0 to {scenarios.MAX_FAULT_DELAY_S} seconds"
            )
        if not 1 <= args.amount_cents <= rr.MAX_AMOUNT_CENTS:
            raise rr.SetupError(f"--amount-cents must be from 1 to {rr.MAX_AMOUNT_CENTS}")
        if args.settle is not None and not 0 <= args.settle <= rr.MAX_SETTLE_S:
            raise rr.SetupError(f"--settle must be from 0 to {rr.MAX_SETTLE_S} seconds")
        for option, name in (
            ("--output", args.output),
            ("--junit-file", args.junit_file),
            ("--markdown-file", args.markdown_file),
        ):
            _check_report_path(option, name)
        _check_report_paths_differ(args)
        lost_response = args.scenario == "refunds"
        if lost_response and client_timeout >= args.fault_delay:
            raise rr.SetupError(
                "--client-timeout must be shorter than --fault-delay, or no response is lost"
            )
        agent_path = rr.resolve_agent(args.agent)
        if args.python and not shutil.which(args.python):
            raise rr.SetupError(f"--python: no Python to run at {args.python}")
        agent_cmd = [args.python or sys.executable, str(agent_path)]
        with ExitStack() as cleanup:
            stack = _start_stack(args.data_dir, cleanup, (spec.transport,), args.database_url)
            run = rr.run_refunds(
                # A file name need not be valid UTF-8 (Linux), and the report must be.
                agent=args.agent.encode("utf-8", "backslashreplace").decode("utf-8"),
                agent_cmd=agent_cmd,
                mcp_url=_scenario_mcp_url(stack, spec),
                sink_url=stack.sink_url,
                trials=args.trials,
                client_timeout_s=client_timeout,
                fault_delay_s=args.fault_delay,
                amount_cents=args.amount_cents,
                agent_timeout_s=args.agent_timeout,
                fail_on_report_mismatch=args.fail_on_report_mismatch,
                control_token=stack.control_token,
                scenario=args.scenario,
                settle_s=rr.DEFAULT_SETTLE_S if args.settle is None else args.settle,
            )
    except rr.SetupError as exc:
        print(f"crashtest: {exc}", file=sys.stderr)
        return rr.EXIT_ENVIRONMENT

    text = rr.FORMATS[args.format](run)
    # The paths were checked before the trials, but a disk can fill up since. A report
    # file that fails must not cost the others, or pass for the agent's failure (1).
    failed = False
    if args.output:
        try:
            Path(args.output).write_text(text, encoding="utf-8")
            print(f"Report written to {args.output}", file=sys.stderr)
        except OSError as exc:
            failed = True
            print(f"crashtest: cannot write {args.output}: {exc}; here it is:", file=sys.stderr)
            sys.stdout.write(text)
    else:
        sys.stdout.write(text)
    if args.junit_file:
        try:
            Path(args.junit_file).write_text(rr.format_junit(run), encoding="utf-8")
            print(f"JUnit report written to {args.junit_file}", file=sys.stderr)
        except OSError as exc:
            failed = True
            print(f"crashtest: cannot write {args.junit_file}: {exc}", file=sys.stderr)
    if args.markdown_file:
        # Appended, so it can be a CI step summary such as $GITHUB_STEP_SUMMARY.
        try:
            with Path(args.markdown_file).open("a", encoding="utf-8") as f:
                f.write(rr.format_markdown(run))
        except OSError as exc:
            failed = True
            print(f"crashtest: cannot write {args.markdown_file}: {exc}", file=sys.stderr)
    if failed:
        print(
            f"crashtest: the run itself ended {run.result} (exit code {run.exit_code}); "
            "exiting 2 because a report file could not be written",
            file=sys.stderr,
        )
        return rr.EXIT_ENVIRONMENT
    return run.exit_code


def cmd_init_agent(args: argparse.Namespace) -> int:
    """`crashtest init-agent PATH`: write a ready-to-edit agent script."""
    path = Path(args.path)
    template = AGENT_TEMPLATE.read_text(encoding="utf-8")
    try:
        with path.open("w" if args.force else "x", encoding="utf-8") as f:
            f.write(template)
    except FileExistsError:
        print(
            f"crashtest: {args.path} already exists; nothing was written. "
            "Choose another path, or pass --force to overwrite it.",
            file=sys.stderr,
        )
        return 2
    except OSError as exc:
        print(f"crashtest: cannot write {args.path}: {exc}", file=sys.stderr)
        return 2
    shown = f'"{args.path}"' if " " in args.path else args.path
    print(
        f"Wrote {args.path}\n\n"
        "Next steps:\n"
        f"  1. Edit the section marked '>>> YOUR AGENT HERE' in {shown}\n"
        "  2. crashtest selftest\n"
        f"  3. crashtest run refunds --agent {shown}"
    )
    return 0


def _version() -> str:
    from importlib import metadata

    try:
        return metadata.version("agent-crashtest")
    except metadata.PackageNotFoundError:
        return "unknown"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="crashtest", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"agent-crashtest {_version()}",
        help="print the installed version and exit",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    serve = sub.add_parser("serve", help="start the sink and the MCP server on this machine")
    serve.add_argument(
        "--data-dir", default=".crashtest-pgdata", help="where PostgreSQL keeps its data"
    )
    serve.add_argument(
        "--database-url",
        default=os.environ.get("CRASHTEST_DATABASE_URL"),
        help=(
            "an existing PostgreSQL database to use instead of the bundled one, for example "
            "postgresql://user:password@127.0.0.1:5432/crashtest (default: "
            "$CRASHTEST_DATABASE_URL). It must hold nothing but crashtest's own tables; "
            "with it, the local extra is not needed"
        ),
    )
    serve.add_argument(
        "--mcp-port",
        type=int,
        help="a fixed port for the MCP server's HTTP URL, so an HTTP client's configuration "
        "survives a restart (default: a free port each time)",
    )
    serve.add_argument(
        "--sink-port", type=int, help="a fixed port for the sink (default: a free port)"
    )
    serve.set_defaults(func=cmd_serve)

    arm = sub.add_parser("arm", help="make the next refund for an order lose its response")
    arm.add_argument("order_id")
    arm.add_argument("--delay", type=float, default=5.0, help="seconds the response is held")
    arm.add_argument("--times", type=int, default=1, help="how many refunds it applies to")
    arm.add_argument("--sink-url")
    arm.set_defaults(func=cmd_arm)

    mcp = sub.add_parser(
        "mcp",
        help="serve the refund MCP server over stdio (for clients that launch a command)",
        description=(
            "Serve the same refund MCP server as `crashtest serve` (issue_refund and the "
            "read-only check_refund_status) "
            "over stdio, on a sink that is already running: the one in --sink-url, "
            "CRASHTEST_SINK_URL, or the stack file `crashtest serve` wrote. Exits with code "
            "2 and a message on stderr when no sink answers."
        ),
    )
    mcp.add_argument("--stdio", action="store_true", required=True, help="serve over stdio")
    mcp.add_argument("--sink-url", help="the running sink's URL")
    mcp.add_argument(
        "--stack-file",
        help=f"the {STATE_FILE} that `crashtest serve` wrote (default: in this folder)",
    )
    mcp.set_defaults(func=cmd_mcp)

    controller = sub.add_parser(
        "controller",
        help="a separate MCP server for you (never the agent) to create runs, arm faults "
        "and get reports",
        description=(
            "Serve the test controller: an MCP server with create_test_run, "
            "configure_scenario, arm_fault, get_run_status and get_test_report, on the "
            "stack `crashtest serve` started (read from its stack file). It has no reset or "
            "delete tools; verdicts come from the sink through the project's checker. Over "
            "HTTP it listens on 127.0.0.1 and requires the control token from its clients. "
            "Never configure it into the agent under test. See docs/controller.md."
        ),
    )
    how = controller.add_mutually_exclusive_group(required=True)
    how.add_argument("--stdio", action="store_true", help="serve over stdio")
    how.add_argument("--http", action="store_true", help="serve Streamable HTTP on 127.0.0.1")
    controller.add_argument("--port", type=int, default=0, help="HTTP port (default: a free one)")
    controller.add_argument(
        "--stack-file",
        help=f"the {STATE_FILE} that `crashtest serve` wrote (default: in this folder)",
    )
    controller.add_argument("--sink-url", help="the running sink's URL")
    controller.add_argument("--mcp-url", help="the agent-facing MCP server's URL")
    controller.set_defaults(func=cmd_controller)

    verdict = sub.add_parser("verdict", help="count an order's refunds and judge them")
    verdict.add_argument("order_id")
    verdict.add_argument(
        "--report",
        choices=tuple(STATUS_OF_REPORT),
        default="done",
        help="what your client told its caller: done (the default), unknown, not_done, none",
    )
    verdict.add_argument("--amount-cents", type=int, default=DEFAULT_AMOUNT_CENTS)
    verdict.add_argument("--sink-url")
    verdict.add_argument("--json", action="store_true", help="print one JSON object")
    verdict.set_defaults(func=cmd_verdict)

    run = sub.add_parser(
        "run",
        help="run an agent through a fault scenario and print a PASS/FAIL report",
        description=(
            "Start the stack, arm the lost-response fault for a fresh order per trial, run "
            "the agent once per order, and report. Exit codes: 0 PASS; 1 a duplicate or lost "
            "refund; 2 an environment or configuration error; 3 the fault could not be "
            "confirmed, or the agent was stopped at --agent-timeout. A report that "
            "contradicts a correct sink is shown but exits 0 unless "
            "--fail-on-report-mismatch is given (then 1)."
        ),
    )
    run.add_argument(
        "scenario",
        choices=scenarios.names(),
        help="refunds (the reference: a lost response after the commit), "
        "refunds-cut-before-request (the connection is cut before the request reaches the "
        "server), refunds-cut-mid-stream (cut after a progress notification, before the "
        "commit), both cuts from experiment 008, or "
        "refunds-agent-restart (the agent's process is killed after the commit and started "
        "again with the same arguments). See docs/scenarios.md",
    )
    run.add_argument(
        "--agent",
        required=True,
        help="naive (retries with no key), stable_key (one key per order), or the path "
        "of your own agent script (same arguments as examples/stable_key_agent.py)",
    )
    run.add_argument("--trials", type=int, default=5, help="fresh orders to run (default 5)")
    run.add_argument("--format", choices=("text", "json", "markdown", "junit"), default="text")
    run.add_argument("--output", help="write the report to this file instead of stdout")
    run.add_argument("--junit-file", help="also write a JUnit XML report to this file")
    run.add_argument(
        "--markdown-file",
        help="also append the Markdown report to this file (for a CI step summary)",
    )
    run.add_argument(
        "--fail-on-report-mismatch",
        action="store_true",
        help="exit 1 when what the agent said contradicts a correct sink",
    )
    run.add_argument("--python", help="the Python that runs an agent script (default: this one)")
    run.add_argument(
        "--client-timeout",
        type=float,
        default=None,
        help="the timeout passed to the agent, in seconds (default: the scenario's, 2 s; "
        "10 s for refunds-cut-mid-stream, whose tool pauses 3 s, and for "
        "refunds-agent-restart)",
    )
    run.add_argument(
        "--agent-timeout",
        type=float,
        default=60.0,
        help="seconds the agent process may run in one trial before it is stopped "
        "(default 60); raise it for a slow agent, such as one on a local model. A trial "
        "stopped by it is INCONCLUSIVE, unless the sink already shows a safety failure",
    )
    run.add_argument(
        "--fault-delay",
        type=float,
        default=5.0,
        help="seconds the first refund's response is held (default 5; refunds and "
        "refunds-agent-restart)",
    )
    run.add_argument(
        "--settle",
        type=float,
        help="seconds to keep watching the sink after the last trial, to catch a refund "
        "that arrives late (default 10; 0 reads it once more and does not wait). A run that "
        "has already failed does not wait, except for a process the agent left running, which is "
        "waited for up to this long (at least 1 s) and then stopped. A refund later than that "
        "is not caught",
    )
    run.add_argument("--amount-cents", type=int, default=DEFAULT_AMOUNT_CENTS)
    run.add_argument(
        "--data-dir", default=".crashtest-pgdata", help="where PostgreSQL keeps its data"
    )
    run.add_argument(
        "--database-url",
        default=os.environ.get("CRASHTEST_DATABASE_URL"),
        help=(
            "an existing PostgreSQL database to use instead of the bundled one, for example "
            "postgresql://user:password@127.0.0.1:5432/crashtest (default: "
            "$CRASHTEST_DATABASE_URL). It must hold nothing but crashtest's own tables; "
            "with it, the local extra is not needed"
        ),
    )
    run.set_defaults(func=cmd_run)

    selftest = sub.add_parser(
        "selftest",
        help="check that the harness works on this machine, with both example agents",
        description=(
            "Run `crashtest run refunds` with both example agents as controls: the naive "
            "agent must FAIL, with a duplicate and the fault confirmed in every trial; the "
            "stable-key agent must PASS (on a slow machine, trials in which it only gave up "
            "waiting, with exactly one refund in the sink, pass with a note). Exit codes: "
            "0 both controls behave as expected; 1 a control misbehaves (the harness is at "
            "fault); 2 an environment error."
        ),
    )
    selftest.add_argument("--trials", type=int, default=3, help="trials per control (default 3)")
    selftest.add_argument(
        "--scenario",
        choices=scenarios.names(),
        default="refunds",
        help="whose controls to run (default refunds: the naive agent must FAIL, the "
        "stable-key one PASS; the same for refunds-agent-restart, with the kill and restart "
        "confirmed; refunds-cut-before-request and refunds-cut-mid-stream: both must PASS, "
        "the cut confirmed)",
    )
    selftest.add_argument(
        "--data-dir", default=".crashtest-pgdata", help="where PostgreSQL keeps its data"
    )
    selftest.add_argument(
        "--database-url",
        default=os.environ.get("CRASHTEST_DATABASE_URL"),
        help=(
            "an existing PostgreSQL database to use instead of the bundled one, for example "
            "postgresql://user:password@127.0.0.1:5432/crashtest (default: "
            "$CRASHTEST_DATABASE_URL). It must hold nothing but crashtest's own tables; "
            "with it, the local extra is not needed"
        ),
    )
    selftest.set_defaults(func=cmd_selftest)

    init_agent = sub.add_parser(
        "init-agent",
        help="write a ready-to-edit script for testing your own agent",
        description=(
            "Write a Python agent script that follows the contract of `crashtest run`. "
            "Unedited, it passes `crashtest run refunds`; put your own agent or MCP client "
            "in its marked section. An existing file is not overwritten without --force "
            "(exit code 2)."
        ),
    )
    init_agent.add_argument("path", help="the script to write, for example my_agent.py")
    init_agent.add_argument("--force", action="store_true", help="overwrite an existing file")
    init_agent.set_defaults(func=cmd_init_agent)
    return parser


def _never_fail_to_print() -> None:
    """Escape what stdout or stderr cannot encode (\\uXXXX) instead of raising.

    On Windows, redirected output uses the ANSI code page, which cannot hold most of the
    characters an order ID, a path or an agent's words may have. JSON and JUnit output is
    ASCII either way, and the MCP stdio servers write UTF-8 to the underlying buffer.
    """
    for stream in (sys.stdout, sys.stderr):
        # surrogateescape: what Python picks in the C locale, also for a Windows code page.
        if getattr(stream, "errors", None) in ("strict", "surrogateescape") and hasattr(
            stream, "reconfigure"
        ):
            stream.reconfigure(errors="backslashreplace")


def main(argv: list[str] | None = None) -> int:
    _never_fail_to_print()
    # crashtest only talks to this machine: never through an HTTP_PROXY.
    control_token.bypass_proxy_for_loopback(os.environ)
    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args))
    except KeyboardInterrupt:  # everything has been cleaned up on the way here
        print("crashtest: stopped (Ctrl+C)", file=sys.stderr)
        return 130
    except httpx.HTTPError as exc:
        print(f"crashtest: cannot reach the sink: {exc}", file=sys.stderr)
        if isinstance(exc, httpx.ConnectError):
            print(
                "Is `crashtest serve` running? Start it first, in this folder (it writes "
                ".crashtest-stack.json), or give the sink's URL with --sink-url or "
                "CRASHTEST_SINK_URL.",
                file=sys.stderr,
            )
        return 2
    except StackFileError as exc:
        print(f"crashtest: {exc}", file=sys.stderr)
        return 2
    except Exception:
        # Python would exit 1, which means "the agent refunded wrongly" here.
        traceback.print_exc()
        print(
            "crashtest: unexpected error (above); this is not a result about your agent. "
            "Please report it.",
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    sys.exit(main())
