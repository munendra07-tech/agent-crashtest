"""Start the whole stack on this machine without Docker.

PostgreSQL comes from the `pgserver` package (real PostgreSQL binaries installed
by pip). The sink and the MCP server run as ordinary subprocesses. This is the
same code the Docker images run; only the way the processes are started differs.
"""

from __future__ import annotations

import importlib.util
import os
import platform
import signal
import socket
import stat
import subprocess
import sys
import sysconfig
import tempfile
import threading
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from crashtest import control_token

# pgserver 0.1.4 (the latest) ships wheels only, and only for CPython 3.9-3.12 on
# x86_64 Linux (glibc), x86_64 and arm64 macOS, and 64-bit Windows. With our
# requires-python >= 3.12, the bundled PostgreSQL therefore exists only on Python 3.12
# there. pyproject.toml's `local` and `dev` extras carry the same rule as an
# environment marker, so pip skips pgserver elsewhere instead of failing the install.
BUNDLED_PYTHON = (3, 12)
_WHEEL_MACHINES = {
    "linux": {"x86_64"},
    "darwin": {"x86_64", "arm64"},
    "win32": {"AMD64"},
}


class BundledDatabaseUnavailable(ImportError):
    """The bundled PostgreSQL (pgserver) is not installed, or has no build here."""


def pgserver_has_wheel(
    python: tuple[int, int],
    sys_platform: str,
    machine: str,
    libc: str = "glibc",
    implementation: str = "CPython",
) -> bool:
    """Whether pgserver publishes a wheel for this Python and machine."""
    if implementation != "CPython" or python != BUNDLED_PYTHON:
        return False
    if machine not in _WHEEL_MACHINES.get(sys_platform, set()):
        return False
    # Its Linux wheels are manylinux (glibc); Alpine and other musl systems have none.
    return sys_platform != "linux" or libc == "glibc"


# sysconfig's platform names the interpreter's own build; platform.machine() names the
# CPU (on Windows, 32-bit Python on x64 reports AMD64), so prefer the former there.
_WINDOWS_BUILDS = {"win-amd64": "AMD64", "win32": "x86", "win-arm64": "ARM64"}


def _this_machine() -> tuple[tuple[int, int], str, str, str, str, str, str]:
    """(Python version, sys.platform, OS name, machine, libc, implementation, cpu).

    `machine` is what this interpreter is built for; `cpu` is platform.machine(), the
    value pip's `platform_machine` marker sees. They differ for x64 Python on Windows
    on ARM, or 32-bit Python on a 64-bit OS.
    """
    cpu = platform.machine() or "an unknown machine"
    machine = cpu
    if sys.platform == "win32":
        machine = _WINDOWS_BUILDS.get(sysconfig.get_platform(), machine)
    elif machine == "x86_64" and sys.maxsize <= 2**32:
        machine = "i686"  # a 32-bit Python on a 64-bit kernel
    libc = platform.libc_ver()[0] if sys.platform == "linux" else ""
    return (
        (sys.version_info.major, sys.version_info.minor),
        sys.platform,
        platform.system() or sys.platform,
        machine,
        libc,
        platform.python_implementation(),
        cpu,
    )


def bundled_database_hint() -> str:
    """Why the bundled PostgreSQL is missing here, and what to do instead."""
    python, sys_platform, system, machine, libc, implementation, cpu = _this_machine()
    if pgserver_has_wheel(python, sys_platform, machine, libc, implementation):
        if pgserver_has_wheel(python, sys_platform, cpu, libc, implementation):
            reason = (
                "the bundled PostgreSQL is not installed; install it with "
                'pip install "agent-crashtest[local]"'
            )
        else:
            # The [local] marker sees the CPU, not this Python's build, so it left
            # pgserver out (x64 Python on Windows on ARM, for example).
            reason = (
                f"the bundled PostgreSQL is not installed: pip's [local] extra sees a "
                f"{cpu} machine and leaves it out, though this Python is built for "
                f"{machine}; install it by hand with pip install pgserver"
            )
    else:
        where = f"{system} {machine}"
        if sys_platform == "linux" and libc != "glibc":
            where += " (no glibc)"
        name = "Python" if implementation == "CPython" else implementation
        reason = (
            f"there is no bundled PostgreSQL for {name} {python[0]}.{python[1]} on {where}; "
            "it needs 64-bit CPython 3.12 on x86_64 Linux (glibc), macOS or Windows"
        )
    return (
        f"{reason}. Or use a PostgreSQL you run yourself: --database-url "
        "postgresql://USER:PASSWORD@127.0.0.1:5432/crashtest (see the README's "
        '"Can\'t start the bundled PostgreSQL?")'
    )


def import_pgserver():
    """Import pgserver, or raise BundledDatabaseUnavailable with what to do instead.

    Its runtime folder is fixed first (`ensure_runtime_dir`): pgserver checks it at
    import time, and a refused one (Codespaces, mode 0756) would fail the import.
    """
    # Missing first, before the runtime-folder fix can print a note about a database
    # that is not there (or fail on its behalf).
    if importlib.util.find_spec("pgserver") is None:
        raise BundledDatabaseUnavailable(bundled_database_hint())
    ensure_runtime_dir()
    try:
        import pgserver
    except ImportError as exc:
        # Installed, but it or one of its own dependencies (psutil, fasteners) is broken.
        raise BundledDatabaseUnavailable(
            f"the bundled PostgreSQL is installed but could not be imported ({exc}); "
            "reinstall it with pip install --force-reinstall pgserver, or use "
            "--database-url postgresql://USER:PASSWORD@127.0.0.1:5432/crashtest"
        ) from exc
    return pgserver


# Transport name -> (stateless, json_response) for the MCP server.
TRANSPORTS: dict[str, tuple[bool, bool]] = {
    "stateless_json": (True, True),
    "stateless_sse": (True, False),
    "stateful_json": (False, True),
    "stateful_sse": (False, False),
}
DEFAULT_TRANSPORT = "stateless_json"

# Experiment 007: the stateful SSE server again, with an in-memory event store so
# its streams can be resumed. Kept apart from TRANSPORTS so that "all" in
# experiments 001 to 003 still means the four servers they were run on.
EVENT_STORE_TRANSPORTS: dict[str, tuple[bool, bool]] = {
    "stateful_sse_store": (False, False),
}

# Experiment 008: the stateful SSE servers of 007 again, with a tool that sends one
# progress notification and then pauses this long before it calls the sink, so
# that a connection can be cut mid-stream before the commit. Kept apart for the
# same reason as above.
PROGRESS_DELAY_S = 3.0
PROGRESS_TRANSPORTS: dict[str, tuple[bool, bool]] = {
    "stateful_sse_progress": (False, False),
    "stateful_sse_store_progress": (False, False),
}
SERVED_TRANSPORTS: dict[str, tuple[bool, bool]] = {
    **TRANSPORTS,
    **EVENT_STORE_TRANSPORTS,
    **PROGRESS_TRANSPORTS,
}


def _has_event_store(name: str) -> bool:
    return name in EVENT_STORE_TRANSPORTS or name == "stateful_sse_store_progress"


@dataclass
class Stack:
    sink_url: str
    mcp_url: str  # the default transport
    database_url: str
    mcp_urls: dict[str, str] = field(default_factory=dict)  # one MCP server per transport
    # What the sink requires on /control/*. Never given to the agent under test.
    control_token: str = ""

    def __post_init__(self) -> None:
        self.mcp_urls.setdefault(DEFAULT_TRANSPORT, self.mcp_url)


_ISSUED_PORTS: set[int] = set()


def _free_port() -> int:
    """A port that is free now and has not been handed out before in this process.

    The port is closed before a server binds it, so another process could still
    take it in between; but the five servers of one stack can no longer be given
    the same port, which the operating system may otherwise do because none of
    them has bound it yet.
    """
    while True:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        if port not in _ISSUED_PORTS:
            _ISSUED_PORTS.add(port)
            return port


def check_fixed_ports(sink_port: int | None, mcp_port: int | None) -> None:
    """Reject a fixed port that is invalid, repeated or already taken, before anything starts.

    A RuntimeError names the port and what to do; `crashtest serve` reports it as an
    environment error (exit code 2).
    """
    given = {
        name: port
        for name, port in (("--sink-port", sink_port), ("--mcp-port", mcp_port))
        if port is not None
    }
    for name, port in given.items():
        if not 1 <= port <= 65535:
            raise RuntimeError(f"{name} {port} is not a port number (1 to 65535)")
    if len(set(given.values())) < len(given):
        raise RuntimeError("--sink-port and --mcp-port must be different ports")
    for name, port in given.items():
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", port))
            except OSError as exc:
                raise RuntimeError(
                    f"{name} {port}: the port is not free on 127.0.0.1 ({exc.strerror or exc}); "
                    f"stop what uses it, choose another port, or leave {name} out for a free one"
                ) from exc
        _ISSUED_PORTS.add(port)  # so _free_port never hands it to another server


# Said only when a server of the local stack is still running but did not answer in time.
TOO_BUSY = (
    "This machine may be too busy for it to start in time: close other programs, or wait a "
    "moment, and run the command again"
)


SINK_NAME = "the sink (the refund service crashtest starts)"
MCP_NAME = "the MCP server (the refund tool crashtest starts)"


def _exited(name: str, proc: subprocess.Popen) -> str:
    return (
        f"{name or 'the server'} exited with code {proc.returncode} before it answered; "
        "its error is printed above"
    )


def _wait_for_http(
    url: str, timeout_s: float = 30.0, proc: subprocess.Popen | None = None, name: str = ""
) -> None:
    """Wait until `url` answers below 500; `proc` is the server that should answer.

    Says which way it failed: the server exited (with its code), it kept answering with
    an error status, or it never answered in time (only then may the machine be too busy).
    """
    deadline = time.monotonic() + timeout_s
    last = "no answer"
    answered = False  # with an error status, the last time it was asked
    while time.monotonic() < deadline:
        if proc is not None and proc.poll() is not None:
            raise RuntimeError(_exited(name, proc))
        try:
            status = httpx.get(url, timeout=2.0).status_code
            if status < 500:
                return
            last, answered = f"it answered HTTP {status}", True
        except httpx.HTTPError as exc:
            last, answered = (
                f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__,
                False,
            )
        time.sleep(0.2)
    if proc is not None and proc.poll() is not None:
        raise RuntimeError(_exited(name, proc))
    who = name or url
    if answered:
        raise RuntimeError(
            f"{who} did not become ready within {timeout_s:g} s at {url}: {last}; its error "
            "is printed above"
        )
    busy = f" {TOO_BUSY}" if name else ""
    raise RuntimeError(f"{who} did not answer {url} within {timeout_s:g} s ({last}).{busy}")


# How long to wait for PostgreSQL to finish crash recovery after pg_ctl gave up.
PG_RECOVERY_WAIT_S = 180.0


_DATABASE_URL_HINT = (
    "skip the bundled PostgreSQL: give crashtest one you run yourself, over TCP, with "
    "--database-url postgresql://USER:PASSWORD@HOST:PORT/DBNAME (an empty database used "
    "only by crashtest)"
)


def _running_as_root() -> bool:
    """True on Linux or macOS when the effective user is root (never on Windows)."""
    geteuid = getattr(os, "geteuid", None)
    return geteuid is not None and geteuid() == 0


def _postgres_start_error(pgdata_path: Path, exc: BaseException) -> str:
    """Name the component, the failed operation and what to try (tester report, Dec 2026).

    The bare error ("Operation not permitted") said nothing about which part failed.
    """
    where = f"the bundled PostgreSQL (the pgserver package) could not start in {pgdata_path}"
    if isinstance(exc, subprocess.CalledProcessError):
        cmd = exc.cmd if isinstance(exc.cmd, str) else " ".join(map(str, exc.cmd or []))
        output = exc.stderr or exc.output or b""
        if isinstance(output, bytes):
            output = output.decode("utf-8", "replace")
        last = [line for line in str(output).splitlines() if line.strip()][-1:] or [""]
        what = f"`{cmd}` exited with code {exc.returncode}" + (f": {last[0]}" if last[0] else "")
    else:
        reason = exc.strerror or str(exc) if isinstance(exc, OSError) else str(exc)
        target = getattr(exc, "filename", None)
        what = f"{type(exc).__name__}: {reason}" + (f" (on {target})" if target else "")
    hints = []
    if _running_as_root():
        # PostgreSQL refuses to run as root, so pgserver then creates a "pgserver" user
        # (useradd), chowns the data directory to it and starts PostgreSQL as that user
        # (setuid). A container or sandbox that maps no such user makes chown or setuid
        # fail, often with "Invalid argument" (a tester's report, December 2026).
        hints.append(
            "crashtest is running as root: pgserver then creates a 'pgserver' system user, "
            "changes the data directory's owner to it (chown) and starts PostgreSQL as that "
            "user (setuid), because PostgreSQL refuses to run as root; a container or "
            "sandbox that does not allow that fails here, often with 'Invalid argument'. "
            "Run crashtest as a normal, non-root user, or " + _DATABASE_URL_HINT
        )
    elif isinstance(exc, PermissionError) or getattr(exc, "errno", None) in (1, 13):
        # pgserver on Linux and macOS turns TCP off (-h "") and serves only a Unix socket
        # in a directory it picks itself, so the data directory is not the whole story.
        hints.append(
            "on Linux and macOS pgserver serves PostgreSQL only over a Unix socket (no "
            "TCP), so an environment that forbids Unix sockets or starting processes (some "
            "sandboxes and containers) causes this whatever the data directory; if a fresh, "
            "writable --data-dir gives the same error, run crashtest where Unix sockets are "
            "allowed (a normal user shell, a VM, or a container that permits them), or "
            + _DATABASE_URL_HINT
        )
    elif _half_made_data(pgdata_path):
        hints.append(
            "an earlier start was interrupted before the database was made, and the folder "
            "is no longer empty: delete that folder (it holds only test data) and start again"
        )
    else:
        hints.append("try --data-dir on a local disk you own")
    log = pgdata_path / "log"
    if log.exists():
        hints.append(f"PostgreSQL's own log is in {log}")
    return f"{where}: {what}. " + "; ".join(hints) + "."


def forget_dead_handles(pgdata_path: Path) -> list[int]:
    """Drop from pgserver's list of users of this data directory those that no longer run.

    pgserver stops the server only when the process that exits is the last one on the
    list (`.handle_pids.json` in the data directory). A process that was killed, or whose
    terminal was closed, never removes itself, so every later run saw "someone else is
    still using it" and left PostgreSQL running when it ended. Returns the pids dropped.
    A live process stays on the list: its server is not stopped under it.
    """
    import psutil
    from pgserver.postgres_server import PostgresServer
    from pgserver.utils import DiskList

    def running(pid: int) -> bool:
        try:
            return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
        except psutil.Error:
            return False

    pids = DiskList(pgdata_path / ".handle_pids.json")
    with PostgresServer._lock:  # pgserver's own lock: nobody adds or removes meanwhile
        try:
            before = pids.get()
        except ValueError:  # a half-written file: pgserver cannot read it either
            return []
        alive = [p for p in before if running(p)]
        if alive != before:
            pids.put(alive)
    return [p for p in before if p not in alive]


# How long to wait for an interrupted initdb to end. It takes seconds.
INITDB_WAIT_S = 30.0


def _wait_for_initdb(pgdata_path: Path) -> None:
    """Wait, within INITDB_WAIT_S, for an initdb that still works on this data folder.

    A Ctrl+C ends crashtest at once, but initdb lives on for a moment and then deletes
    what it made: from under the next start, if the user was quick.
    """
    import psutil

    with _ctrl_c_held():  # a second Ctrl+C is acted on after the wait
        psutil.wait_procs(
            [
                p
                for p in psutil.process_iter(["name", "cmdline"])
                if (p.info["name"] or "").startswith("initdb")
                and str(pgdata_path) in (p.info["cmdline"] or [])
            ],
            timeout=INITDB_WAIT_S,
        )


# What a first start leaves if initdb never finished: our own files and no database.
_HALF_MADE = {"crashtest-password", "log", ".handle_pids.json"}


def _half_made_data(pgdata_path: Path) -> bool:
    """Whether the folder holds only those files, so that initdb refuses it for good."""
    try:
        entries = list(pgdata_path.iterdir())
        # Our password file must be there: a folder with only a "log" could be anyone's.
        return all(e.name in _HALF_MADE and e.is_file() for e in entries) and any(
            e.name == PASSWORD_FILE for e in entries
        )
    except OSError:
        return False


def _start_postgres(pgserver, pgdata_path: Path, recovery_wait_s: float | None = None):
    """Start (or reuse) PostgreSQL in `pgdata_path`, surviving a slow crash recovery.

    pgserver waits only 10 s for `pg_ctl start`. After an unclean shutdown (a closed
    terminal, Ctrl+C at the wrong moment) PostgreSQL first syncs and recovers the data
    directory, which on Windows can take longer; pg_ctl then times out although the
    server keeps starting in the background. Here we wait until postmaster.pid shows
    a ready server and connect to it, instead of failing.
    """
    from pgserver.postgres_server import PostgresServer
    from pgserver.utils import PostmasterInfo

    forget_dead_handles(pgdata_path)
    try:
        try:
            return pgserver.get_server(str(pgdata_path), cleanup_mode="stop")
        except BaseException:  # Ctrl+C included
            _wait_for_initdb(pgdata_path)
            raise
    except subprocess.TimeoutExpired:
        pass
    except (OSError, subprocess.CalledProcessError) as exc:
        raise RuntimeError(_postgres_start_error(pgdata_path, exc)) from exc
    # pgserver cached the half-started handle; drop it so the retry builds a new one.
    PostgresServer._instances.pop(pgdata_path, None)
    wait_s = PG_RECOVERY_WAIT_S if recovery_wait_s is None else recovery_wait_s
    print(
        f"PostgreSQL is still recovering from an unclean shutdown; waiting up to {wait_s:.0f} s...",
        file=sys.stderr,
        flush=True,
    )
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        info = PostmasterInfo.read_from_pgdata(pgdata_path)
        if info is not None and info.is_running() and info.status == "ready":
            return pgserver.get_server(str(pgdata_path), cleanup_mode="stop")
        time.sleep(1.0)
    raise RuntimeError(
        f"PostgreSQL in {pgdata_path} did not become ready within {wait_s:.0f} s; "
        f"see {pgdata_path / 'log'}"
    )


PGSERVER_RUNTIME_APP = "python_PostgresServer"  # the name pgserver asks platformdirs for


def ensure_runtime_dir() -> str | None:
    """Give pgserver a usable runtime directory before it is imported.

    pgserver asks platformdirs for a per-user runtime directory when it is
    imported. Without a usable XDG_RUNTIME_DIR, platformdirs falls back to
    `<tmp>/runtime-<uid>`, and newer releases refuse that folder when other users
    can write to it (or it is a symlink, or someone else owns it). Some machines
    (GitHub Codespaces, for one) already have it
    with mode 0756, so importing pgserver fails. In that case point
    XDG_RUNTIME_DIR at a private folder of our own and check again.

    Returns the folder it set, or None when nothing had to change.
    """
    if sys.platform == "win32":
        return None
    try:
        import platformdirs
    except ImportError:  # pgserver is not installed; its own import will say so
        return None
    try:
        platformdirs.user_runtime_path(PGSERVER_RUNTIME_APP)
        return None
    except PermissionError as exc:
        # Drop platformdirs' instruction: it is handled here, so it would only read as
        # if the run had failed.
        reason = str(exc).removesuffix("; set XDG_RUNTIME_DIR instead")
    path = _private_runtime_dir()
    os.environ["XDG_RUNTIME_DIR"] = path
    try:
        platformdirs.user_runtime_path(PGSERVER_RUNTIME_APP)
    except PermissionError as exc:
        raise RuntimeError(
            f"no usable runtime directory for the bundled PostgreSQL ({reason}; "
            f"then {exc}). Set XDG_RUNTIME_DIR to a folder you own with mode 0700."
        ) from exc
    print(
        f"note: the default runtime folder is unusable ({reason}); the bundled "
        f"PostgreSQL uses {path} instead. Nothing to do.",
        file=sys.stderr,
    )
    return path


def _private_runtime_dir() -> str:
    """A folder only this user can use: `<tmp>/crashtest-runtime-<uid>`, mode 0700.

    The name is stable, so every crashtest process shares pgserver's lock file.
    If someone else owns that name, or it is not a real folder, a fresh
    `mkdtemp` folder is used instead.
    """
    uid: int = getattr(os, "geteuid")()  # noqa: B009 - Unix only; os.geteuid is absent on Windows
    path = os.path.join(tempfile.gettempdir(), f"crashtest-runtime-{uid}")
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        pass
    except OSError:
        return tempfile.mkdtemp(prefix="crashtest-runtime-")
    # Check and fix the folder through a descriptor that refuses symlinks, so the
    # name cannot be swapped for a symlink between the check and the chmod.
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError:  # a symlink, or not a folder, at that name
        return tempfile.mkdtemp(prefix="crashtest-runtime-")
    try:
        info = os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != uid:
            return tempfile.mkdtemp(prefix="crashtest-runtime-")
        if info.st_mode & 0o777 != 0o700:
            getattr(os, "fchmod")(fd, 0o700)  # noqa: B009 - Unix only
    finally:
        os.close(fd)
    return path


# pgserver creates its data directory with trust authentication: any process that
# reaches the server (TCP on 127.0.0.1 on Windows, a Unix socket elsewhere) could
# connect as the superuser with no password, and so change the refunds the verdict
# is read from (audit, 9 December 2026). On first start crashtest creates a random
# password, kept in this file in the data directory (this user only, where the OS
# allows); on every start it applies that password and requires it for every
# connection.
PASSWORD_FILE = "crashtest-password"
PG_HBA = (
    "# Written by agent-crashtest: every connection needs the password in "
    f"{PASSWORD_FILE}.\n"
    "local all all scram-sha-256\n"
    "host all all 127.0.0.1/32 scram-sha-256\n"
    "host all all ::1/128 scram-sha-256\n"
)


def _with_password(uri: str, password: str) -> str:
    """pgserver's URI (`postgresql://user:@...`) with the password filled in."""
    from urllib.parse import quote

    scheme, rest = uri.split("://", 1)
    userinfo, sep, tail = rest.partition("@")
    if not sep:
        raise RuntimeError("unexpected PostgreSQL URI from pgserver (no user part)")
    user = userinfo.split(":", 1)[0]
    return f"{scheme}://{user}:{quote(password, safe='')}@{tail}"


def _read_or_create_password(pgdata_path: Path) -> str:
    import secrets

    path = pgdata_path / PASSWORD_FILE
    if path.is_file():
        password = path.read_text(encoding="utf-8").strip()
        if password:
            return password
    # Write a private temp file, then link it into place: the link fails if another
    # crashtest created the file meanwhile, and then that one's password is used.
    # The file is never seen half-written.
    password = secrets.token_urlsafe(24)
    tmp = pgdata_path / f"{PASSWORD_FILE}.{os.getpid()}.{secrets.token_hex(4)}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(password)
    try:
        if path.is_file() and not path.read_text(encoding="utf-8").strip():
            os.replace(tmp, path)  # an empty file (an interrupted older write)
            return password
        os.link(tmp, path)
    except FileExistsError:
        return path.read_text(encoding="utf-8").strip()
    finally:
        tmp.unlink(missing_ok=True)
    return password


def secure_postgres(pg, pgdata_path: Path, check_timeout_s: float = 10.0) -> str:
    """Require a password for the bundled PostgreSQL; return the URL that carries it.

    Sets the role's password, writes a pg_hba.conf that accepts only password
    (scram-sha-256) connections, reloads, and then checks that a connection without
    the password is refused. Runs on every start, so a data directory made by an
    earlier version is converted too.
    """
    import psycopg

    bare = pg.get_uri()
    password = _read_or_create_password(pgdata_path)
    url = _with_password(bare, password)
    try:
        with psycopg.connect(url, autocommit=True, connect_timeout=10) as conn:
            conn.execute("SET password_encryption = 'scram-sha-256'")
            user = conn.execute("SELECT current_user").fetchone()[0]  # type: ignore[index]
            # ALTER ROLE takes no bind parameters; the password is URL-safe base64.
            conn.execute(f"ALTER ROLE \"{user}\" PASSWORD '{password}'")  # noqa: S608
            hba = pgdata_path / "pg_hba.conf"
            if not hba.is_file() or hba.read_text(encoding="utf-8") != PG_HBA:
                hba.write_text(PG_HBA, encoding="utf-8")
            # Always: a server left running by a crashtest that was killed between
            # the write and the reload still has the old rules loaded.
            conn.execute("SELECT pg_reload_conf()")
    except psycopg.OperationalError as exc:
        raise RuntimeError(
            f"cannot connect to the bundled PostgreSQL in {pgdata_path} with the password "
            f"in {pgdata_path / PASSWORD_FILE} ({type(exc).__name__}). If that file was "
            f"deleted or changed, stop crashtest and delete {pgdata_path}; it holds only "
            "test data, and crashtest creates it again"
        ) from exc
    deadline = time.monotonic() + check_timeout_s
    while True:
        try:
            psycopg.connect(bare, connect_timeout=5).close()
        except psycopg.OperationalError:
            return url  # refused without the password, as intended
        if time.monotonic() >= deadline:
            raise RuntimeError(
                f"the bundled PostgreSQL in {pgdata_path} still accepts connections "
                "without a password after its pg_hba.conf was replaced; refusing to run "
                "a test whose refunds the agent could change"
            )
        time.sleep(0.2)


# The sink's own tables (crashtest/sink/schema.sql). An external database must hold
# nothing else, so a test refund can never land in a real `refunds` table.
SINK_TABLES = frozenset({"refunds", "request_log", "faults", "sink_meta"})
SINK_REFUNDS_COLUMNS = frozenset({"order_id", "amount_cents", "idempotency_key", "request_hash"})


# What may be shown of a database URL. Everything else in it (passwords, options) stays out.
SHOWN_URL_PARTS = ("service", "host", "hostaddr", "port", "user", "password", "dbname")
UNSHOWN_URL = (
    "(URL not shown: it cannot be read safely; check the port, and percent-encode any "
    "@ / ? # % in the password)"
)


def _url_parts(url: str) -> dict[str, str] | None:
    """libpq's own reading of the URL (either form), or None when it cannot be trusted.

    An unescaped "@", "/" or "?" in a password moves a piece of it into the host, the
    port or another value, so then nothing of the URL may be shown.
    """
    from psycopg import Error
    from psycopg.conninfo import conninfo_to_dict

    try:
        parts = {k: str(v) for k, v in conninfo_to_dict(url).items() if v is not None}
    except (Error, ValueError):
        return None
    if any("@" in v for k, v in parts.items() if k not in ("password", "user")):
        return None
    if ":" in parts.get("user", ""):  # "user:password" percent-encoded as one name
        return None
    if not all(c in "0123456789," for c in parts.get("port", "")):
        return None
    return parts


def redact_url(url: str) -> str:
    """The URL for messages and logs, rebuilt from its parts, any password as ***.

    The text the user gave is never repeated: only the host, port, user and database
    name, as libpq reads them.
    """
    parts = _url_parts(url)
    if parts is None:
        return UNSHOWN_URL
    if "://" not in url:  # the key=value form
        shown = [(k, "***" if k == "password" else parts[k]) for k in SHOWN_URL_PARTS if k in parts]
        return " ".join(f"{k}={v}" for k, v in shown)
    user = parts.get("user", "") + (":***" if "password" in parts else "")
    host = parts.get("host", parts.get("hostaddr", ""))
    if ":" in host and "," not in host:
        host = f"[{host}]"
    port = f":{parts['port']}" if parts.get("port") else ""
    where = f"{host}{port}/{parts.get('dbname', '')}"
    if "service" in parts:
        where += f"?service={parts['service']}"
    return f"postgresql://{user}@{where}" if user else f"postgresql://{where}"


def _driver_says(url: str, exc: Exception) -> str:
    """The first line of the driver's error, unless it could repeat a secret."""
    parts = _url_parts(url)
    first = (str(exc).strip().splitlines() or [""])[0]
    # A password equal to a part that is shown anyway (crashtest:crashtest) gives nothing away.
    known = {v for k, v in (parts or {}).items() if k in SHOWN_URL_PARTS and k != "password"}
    secrets = [
        v for k, v in (parts or {}).items() if ("password" in k or "secret" in k) and v not in known
    ]
    if parts is None or any(v and v in first for v in secrets):
        return type(exc).__name__
    return f"{type(exc).__name__}: {first}"


def check_dedicated_database(database_url: str, connect_timeout_s: int = 10) -> None:
    """Refuse a database that is not dedicated to crashtest (RuntimeError, with why).

    The sink creates `refunds`, `request_log` and `faults` and writes test refunds
    into them; in a database that holds anything else they could mix with real data.
    So the database may hold only those tables, and an existing `refunds` must be
    the sink's own.
    """
    import psycopg

    where = f"the PostgreSQL database at {redact_url(database_url)}"
    try:
        with psycopg.connect(database_url, connect_timeout=connect_timeout_s) as conn:
            row = conn.execute("SELECT current_schema()").fetchone()
            schema = row[0] if row else None
            # pg_class, not information_schema.tables: that lists only what the connecting
            # user has rights on, so another user's tables were not seen. Tables, views,
            # materialized views and foreign tables.
            tables = conn.execute(
                "SELECT n.nspname, c.relname FROM pg_catalog.pg_class c "
                "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
                "WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f') "
                "AND n.nspname NOT IN ('pg_catalog', 'information_schema') "
                "AND n.nspname NOT LIKE 'pg\\_%' "
                "AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_depend d "
                "WHERE d.classid = 'pg_catalog.pg_class'::regclass "
                "AND d.objid = c.oid AND d.deptype = 'e')"
            ).fetchall()
            columns = {
                r[0]
                for r in conn.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = %s AND table_name = 'refunds'",
                    (schema,),
                ).fetchall()
            }
            # pg_attribute lists the columns even of a table this user has no rights on.
            made = {
                r[0]
                for r in conn.execute(
                    "SELECT a.attname FROM pg_catalog.pg_attribute a "
                    "JOIN pg_catalog.pg_class c ON c.oid = a.attrelid "
                    "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE n.nspname = %s AND c.relname = 'refunds' "
                    "AND a.attnum > 0 AND NOT a.attisdropped",
                    (schema,),
                ).fetchall()
            }
    except (psycopg.Error, ValueError, OSError) as exc:
        raise RuntimeError(
            f"cannot use {where}: {_driver_says(database_url, exc)}. Check the host, port, "
            "user, password and database name, and that the server accepts TCP connections"
        ) from None  # the driver's own text may hold the password
    if schema is None:
        raise RuntimeError(f"{where} has no current schema (check its search_path)")
    others = sorted(f"{s}.{t}" for s, t in tables if not (s == schema and t in SINK_TABLES))
    if others:
        shown = ", ".join(others[:5]) + (f" and {len(others) - 5} more" if len(others) > 5 else "")
        raise RuntimeError(
            f"{where} is not dedicated to crashtest: it holds other tables ({shown}). "
            "The sink creates refunds, request_log, faults and sink_meta there and writes test "
            "refunds into them, so give it an empty database of its own, for example "
            "CREATE DATABASE crashtest; never a database with real data"
        )
    if any(t == "refunds" for s, t in tables if s == schema) and not (
        columns >= SINK_REFUNDS_COLUMNS
    ):
        if made >= SINK_REFUNDS_COLUMNS:
            raise RuntimeError(
                f"{where} has crashtest's tables, made by another user, and this user cannot "
                "use them; connect as that user, or use an empty database"
            )
        raise RuntimeError(
            f"{where} has a refunds table that is not the sink's (it lacks "
            f"{', '.join(sorted(SINK_REFUNDS_COLUMNS - columns))}); use an empty database"
        )


def _wait_for_port(
    port: int, timeout_s: float = 30.0, proc: subprocess.Popen | None = None, name: str = ""
) -> None:
    """Wait until something listens on `port`; `proc` is the server that should.

    A server that exits first, or a port still closed at the deadline, is a RuntimeError
    that says which (`name`, the server's description).
    """
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if proc is not None and proc.poll() is not None:
            raise RuntimeError(_exited(name, proc))
        with socket.socket() as s:
            s.settimeout(0.5)
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return
        time.sleep(0.2)
    if proc is not None and proc.poll() is not None:
        raise RuntimeError(_exited(name, proc))
    raise RuntimeError(
        f"{name} did not start: port {port} did not open within {timeout_s:g} s. {TOO_BUSY}"
        if name
        else f"port {port} did not open within {timeout_s:g} s"
    )


def _stop_postgres(pg) -> None:
    """Stop the bundled PostgreSQL; that it has already stopped is not a failure.

    A console Ctrl+C reaches it too, and it then shuts down while pgserver stops it.
    """
    try:
        pg.cleanup()
    except Exception as exc:
        import psutil  # comes with pgserver

        if not isinstance(exc, psutil.NoSuchProcess):
            raise


@contextmanager
def _ctrl_c_held() -> Iterator[None]:
    """A Ctrl+C that arrives in this block is acted on at its end.

    For stopping the servers, so that all of them are stopped, and for starting one:
    Python would otherwise raise KeyboardInterrupt inside Popen, after the process exists
    and before the code that stops it knows of it.
    """
    interrupted: list[int] = []
    # Only the main thread gets signals; a caller's own handler is left as it is.
    hold = (
        threading.current_thread() is threading.main_thread()
        and signal.getsignal(signal.SIGINT) is signal.default_int_handler
    )
    if hold:
        signal.signal(signal.SIGINT, lambda signum, frame: interrupted.append(signum))
    try:
        yield
    finally:
        if hold:
            signal.signal(signal.SIGINT, signal.default_int_handler)
        if interrupted:
            raise KeyboardInterrupt


@contextmanager
def local_stack(
    pgdata: str | os.PathLike[str] | None = None,
    transports: Iterable[str] = (DEFAULT_TRANSPORT,),
    *,
    sink_port: int | None = None,
    mcp_port: int | None = None,
    database_url: str | None = None,
) -> Iterator[Stack]:
    """Start PostgreSQL, the sink, and one MCP server per requested transport.

    `sink_port` and `mcp_port` fix the sink's port and the default transport's MCP
    server port (the URL an HTTP client is configured with); every other server gets a
    free port. Fixed ports are checked before anything starts.

    `database_url` uses an existing PostgreSQL (over TCP, for example) instead of
    starting the bundled one; it must be a database dedicated to crashtest
    (`check_dedicated_database`), and pgserver is then not needed.
    """
    names = list(dict.fromkeys([DEFAULT_TRANSPORT, *transports]))
    unknown = [n for n in names if n not in SERVED_TRANSPORTS]
    if unknown:
        raise ValueError(f"unknown transports: {unknown}")
    check_fixed_ports(sink_port, mcp_port)

    pg = None
    if database_url:
        check_dedicated_database(database_url)
    else:
        # Imported here so the Docker and external-database paths need not have it.
        pgserver = import_pgserver()

        pgdata_path = Path(pgdata or os.environ.get("CRASHTEST_PGDATA", ".pgdata")).resolve()
        pgdata_path.mkdir(parents=True, exist_ok=True)
        pg = _start_postgres(pgserver, pgdata_path)
        database_url = secure_postgres(pg, pgdata_path)

    # This process's own requests to the stack too (its children get agent_env's).
    control_token.bypass_proxy_for_loopback(os.environ)
    sink_port = sink_port or _free_port()
    sink_url = f"http://127.0.0.1:{sink_port}"
    token = control_token.new_token()
    # The MCP servers get no token: they only call POST /refunds.
    env = {
        **control_token.agent_env(),
        "DATABASE_URL": database_url,
        "SINK_URL": sink_url,
        "SINK_HOST": "127.0.0.1",
        "SINK_PORT": str(sink_port),
        "MCP_HOST": "127.0.0.1",
    }

    procs: list[subprocess.Popen] = []
    # Registered for this process only (crashtest.control_token.control_headers);
    # not put in os.environ, so agent subprocesses do not inherit it.
    control_token.register(sink_url, token)
    try:
        with _ctrl_c_held():
            procs.append(
                subprocess.Popen(
                    [sys.executable, "-P", "-m", "crashtest.sink"],
                    env={**env, control_token.SINK_ENV: token},
                )
            )
        _wait_for_http(f"{sink_url}/health", proc=procs[0], name=SINK_NAME)
        mcp_ports: dict[str, int] = {}
        mcp_procs: dict[str, subprocess.Popen] = {}
        for name in names:
            stateless, json_response = SERVED_TRANSPORTS[name]
            mcp_ports[name] = mcp_port if (name == DEFAULT_TRANSPORT and mcp_port) else _free_port()
            with _ctrl_c_held():
                mcp_procs[name] = subprocess.Popen(
                    [sys.executable, "-P", "-m", "crashtest.refund_mcp.server"],
                    env={
                        **env,
                        "MCP_PORT": str(mcp_ports[name]),
                        "MCP_STATELESS": str(stateless).lower(),
                        "MCP_JSON_RESPONSE": str(json_response).lower(),
                        "MCP_EVENT_STORE": str(_has_event_store(name)).lower(),
                        "MCP_PROGRESS_DELAY_S": (
                            str(PROGRESS_DELAY_S) if name in PROGRESS_TRANSPORTS else ""
                        ),
                    },
                )
                procs.append(mcp_procs[name])
        for name, port in mcp_ports.items():
            _wait_for_port(port, proc=mcp_procs[name], name=MCP_NAME)
        mcp_urls = {name: f"http://127.0.0.1:{port}/mcp" for name, port in mcp_ports.items()}
        yield Stack(
            sink_url=sink_url,
            mcp_url=mcp_urls[DEFAULT_TRANSPORT],
            database_url=database_url,
            mcp_urls=mcp_urls,
            control_token=token,
        )
    finally:
        # A Ctrl+C in here would leave the servers that are not stopped yet running.
        with _ctrl_c_held():
            control_token.unregister(sink_url)
            for p in reversed(procs):
                p.terminate()
            for p in procs:
                try:
                    p.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    p.kill()
            if pg is not None:
                _stop_postgres(pg)
