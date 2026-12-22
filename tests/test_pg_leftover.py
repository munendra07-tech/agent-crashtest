"""A killed run must not make later runs leave the bundled PostgreSQL running.

pgserver stops the server only when the exiting process is the last one in the data
directory's `.handle_pids.json`. A process that was killed never removed itself.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import subprocess
import sys
from pathlib import Path

import psutil
import pytest

pytest.importorskip("pgserver")

import pgserver  # noqa: E402
from pgserver.postgres_server import pg_ctl  # noqa: E402
from pgserver.utils import PostmasterInfo  # noqa: E402

from crashtest.experiment import local_stack  # noqa: E402
from crashtest.results import __main__ as results_main  # noqa: E402

SRC = str(Path(local_stack.__file__).resolve().parents[2])
# A run that has started the bundled server and then waits, as a long `crashtest run` does.
HOLDER = """
import os, sys, time
from pathlib import Path
import pgserver
from crashtest.experiment.local_stack import _start_postgres
pg = _start_postgres(pgserver, Path(sys.argv[1]))
print(os.getpid(), flush=True)
time.sleep(600)
"""


def _running(pgdata: Path) -> bool:
    info = PostmasterInfo.read_from_pgdata(pgdata)
    return info is not None and info.is_running()


def _hold(pgdata: Path) -> tuple[subprocess.Popen, int]:
    env = {**os.environ, "PYTHONPATH": SRC + os.pathsep + os.environ.get("PYTHONPATH", "")}
    proc = subprocess.Popen(
        [sys.executable, "-c", HOLDER, str(pgdata)], env=env, stdout=subprocess.PIPE, text=True
    )
    assert proc.stdout is not None
    return proc, int(proc.stdout.readline())  # the pid pgserver wrote down: not the launcher's


def _kill(proc: subprocess.Popen, pid: int) -> None:
    for victim in (pid, proc.pid):
        with contextlib.suppress(psutil.Error):
            psutil.Process(victim).kill()
    proc.wait(timeout=30)
    proc.stdout.close()  # type: ignore[union-attr]


@pytest.fixture
def pgdata(tmp_path):
    path = tmp_path / "pg"
    path.mkdir()
    yield path
    if _running(path):  # a failing test must not leave its own server behind
        pg_ctl(["-w", "stop", "-m", "fast"], pgdata=path)


def test_a_server_whose_only_user_was_killed_is_stopped_by_the_next_run(pgdata):
    proc, pid = _hold(pgdata)
    _kill(proc, pid)
    assert _running(pgdata)  # nobody stopped it
    assert json.loads((pgdata / ".handle_pids.json").read_text()) == [pid]

    pg = local_stack._start_postgres(pgserver, pgdata)
    pg.cleanup()  # what `local_stack` does when a run ends

    assert not _running(pgdata)


def test_a_server_another_live_run_uses_is_not_stopped(pgdata):
    proc, pid = _hold(pgdata)
    try:
        pg = local_stack._start_postgres(pgserver, pgdata)
        pg.cleanup()
        assert _running(pgdata)  # the other run still has it
    finally:
        _kill(proc, pid)


def test_only_the_handles_of_processes_that_ended_are_dropped(tmp_path):
    ended = subprocess.Popen([sys.executable, "-c", "pass"])
    ended.wait()
    handles = tmp_path / ".handle_pids.json"
    handles.write_text(json.dumps([ended.pid, os.getpid()]))

    assert local_stack.forget_dead_handles(tmp_path) == [ended.pid]
    assert json.loads(handles.read_text()) == [os.getpid()]
    assert local_stack.forget_dead_handles(tmp_path) == []  # nothing left to drop


def test_a_data_directory_without_a_handle_list_is_left_alone(tmp_path):
    assert local_stack.forget_dead_handles(tmp_path) == []
    assert not (tmp_path / ".handle_pids.json").exists()


def test_the_results_command_stops_a_server_whose_only_user_was_killed(tmp_path, monkeypatch):
    """`python -m crashtest.results --local` starts the server itself, not through local_stack."""
    monkeypatch.setattr(results_main, "REPO", tmp_path)
    pgdata = tmp_path / ".pgdata"
    proc, pid = _hold(pgdata)
    try:
        _kill(proc, pid)
        assert json.loads((pgdata / ".handle_pids.json").read_text()) == [pid]

        with results_main._database(argparse.Namespace(local=True)):
            pass

        assert not _running(pgdata)
        assert pid not in json.loads((pgdata / ".handle_pids.json").read_text())
    finally:
        if _running(pgdata):
            pg_ctl(["-w", "stop", "-m", "fast"], pgdata=pgdata)


def test_the_handle_list_is_rewritten_while_pgservers_lock_is_held(tmp_path, monkeypatch):
    from pgserver.postgres_server import PostgresServer
    from pgserver.utils import DiskList

    events: list[str] = []

    class Lock:
        def __enter__(self):
            events.append("lock")

        def __exit__(self, *exc):
            events.append("unlock")

    def recording(name):
        original = getattr(DiskList, name)

        def wrapper(self, *args):
            events.append(name)
            return original(self, *args)

        return wrapper

    ended = subprocess.Popen([sys.executable, "-c", "pass"])
    ended.wait()
    (tmp_path / ".handle_pids.json").write_text(json.dumps([ended.pid]))
    monkeypatch.setattr(PostgresServer, "_lock", Lock())
    for name in ("get", "put"):
        monkeypatch.setattr(DiskList, name, recording(name))

    local_stack.forget_dead_handles(tmp_path)

    assert events == ["lock", "get", "put", "unlock"]


@pytest.mark.parametrize("content", ["", "[12", "not json"])
def test_a_half_written_handle_list_is_left_for_pgserver_and_does_not_crash(tmp_path, content):
    handles = tmp_path / ".handle_pids.json"
    handles.write_text(content)

    assert local_stack.forget_dead_handles(tmp_path) == []
    assert handles.read_text() == content
