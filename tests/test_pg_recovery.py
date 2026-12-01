"""`crashtest serve` survives PostgreSQL's slow crash recovery (pgserver's 10 s pg_ctl limit)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

pytest.importorskip("pgserver")

from pgserver import postgres_server, utils  # noqa: E402

from crashtest.experiment import local_stack  # noqa: E402


class _Info:
    def __init__(self, status: str) -> None:
        self.status = status

    def is_running(self) -> bool:
        return True


class _FakePgserver:
    """get_server times out once (pg_ctl gave up), then returns a handle."""

    def __init__(self) -> None:
        self.calls = 0

    def get_server(self, pgdata: str, cleanup_mode: str):
        self.calls += 1
        if self.calls == 1:
            postgres_server.PostgresServer._instances[Path(pgdata)] = "half-started"
            raise subprocess.TimeoutExpired(["pg_ctl", "start"], 10)
        return "server"


def test_waits_for_recovery_then_connects(tmp_path, monkeypatch):
    statuses = iter(["starting", "starting", "ready"])
    monkeypatch.setattr(
        utils.PostmasterInfo, "read_from_pgdata", classmethod(lambda cls, p: _Info(next(statuses)))
    )
    monkeypatch.setattr(local_stack.time, "sleep", lambda s: None)
    fake = _FakePgserver()

    assert local_stack._start_postgres(fake, tmp_path, recovery_wait_s=30) == "server"
    assert fake.calls == 2
    assert tmp_path not in postgres_server.PostgresServer._instances


def test_gives_up_with_a_clear_error(tmp_path, monkeypatch):
    monkeypatch.setattr(utils.PostmasterInfo, "read_from_pgdata", classmethod(lambda cls, p: None))
    with pytest.raises(RuntimeError, match="did not become ready"):
        local_stack._start_postgres(_FakePgserver(), tmp_path, recovery_wait_s=0)


def test_normal_start_is_unchanged(tmp_path):
    class _Ok:
        def get_server(self, pgdata, cleanup_mode):
            return "server"

    assert local_stack._start_postgres(_Ok(), tmp_path) == "server"


class _Fails:
    def __init__(self, exc: BaseException) -> None:
        self.exc = exc

    def get_server(self, pgdata, cleanup_mode):
        raise self.exc


def test_a_refused_socket_names_postgres_the_operation_and_a_fix(tmp_path, monkeypatch):
    """Tester report, Dec 2026: a bare "Operation not permitted" named no component."""
    monkeypatch.setattr(local_stack, "_running_as_root", lambda: False)
    exc = PermissionError(1, "Operation not permitted", str(tmp_path / ".s.PGSQL.5432"))
    with pytest.raises(RuntimeError) as info:
        local_stack._start_postgres(_Fails(exc), tmp_path)
    msg = str(info.value)
    assert "bundled PostgreSQL (the pgserver package) could not start" in msg
    assert "PermissionError: Operation not permitted" in msg and ".s.PGSQL.5432" in msg
    assert "Unix socket" in msg and "--data-dir" in msg


def test_a_socket_refused_before_any_path_does_not_promise_a_data_dir_fix(tmp_path, monkeypatch):
    """Sai's retest, Dec 2026: socket creation failed with no file name, and a fresh
    writable --data-dir did not help; the advice must not imply that it would."""
    monkeypatch.setattr(local_stack, "_running_as_root", lambda: False)
    exc = PermissionError(1, "Operation not permitted")  # no filename: before any bind
    with pytest.raises(RuntimeError) as info:
        local_stack._start_postgres(_Fails(exc), tmp_path)
    msg = str(info.value)
    assert "PermissionError: Operation not permitted." in msg  # no invented path
    assert "whatever the data directory" in msg and "where Unix sockets are allowed" in msg
    assert "--database-url postgresql://" in msg  # the way around it, since 0.6.x
    assert "try --data-dir on a local disk you own" not in msg


def test_as_root_a_chown_or_setuid_failure_says_to_run_as_a_normal_user(tmp_path, monkeypatch):
    """A retest, Dec 2026: as root, pgserver's chown and setuid failed with EINVAL."""
    monkeypatch.setattr(local_stack, "_running_as_root", lambda: True)
    exc = OSError(22, "Invalid argument", str(tmp_path))
    with pytest.raises(RuntimeError) as info:
        local_stack._start_postgres(_Fails(exc), tmp_path)
    msg = str(info.value)
    assert "OSError: Invalid argument" in msg
    assert "running as root" in msg and "chown" in msg and "setuid" in msg
    assert "Run crashtest as a normal, non-root user" in msg and "--database-url" in msg
    assert "try --data-dir" not in msg


def test_other_start_errors_keep_the_data_dir_hint(tmp_path, monkeypatch):
    monkeypatch.setattr(local_stack, "_running_as_root", lambda: False)
    exc = OSError(28, "No space left on device", str(tmp_path))
    with pytest.raises(RuntimeError, match="try --data-dir on a local disk you own"):
        local_stack._start_postgres(_Fails(exc), tmp_path)


def test_a_failed_pg_ctl_shows_its_command_and_last_line(tmp_path):
    exc = subprocess.CalledProcessError(1, ["pg_ctl", "start"], stderr=b"x\nFATAL: no space left\n")
    with pytest.raises(
        RuntimeError, match=r"`pg_ctl start` exited with code 1: FATAL: no space left"
    ):
        local_stack._start_postgres(_Fails(exc), tmp_path)
