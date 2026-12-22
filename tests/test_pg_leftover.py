"""A killed run must not make later runs leave the bundled PostgreSQL running.

pgserver stops the server only when the exiting process is the last one in the data
directory's `.handle_pids.json`. A process that was killed never removed itself.
"""

from __future__ import annotations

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
