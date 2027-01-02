"""Ctrl+C while the stack's servers are being started leaves none of them running."""

from __future__ import annotations

import signal
import subprocess
import uuid

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from crashtest.experiment import local_stack as ls


@pytest.fixture(scope="module")
def database_url(stack):
    """A database of its own: other tests put tables into the shared one."""
    if not stack.database_url:
        pytest.skip("an external stack gives no database URL to start a sink on")
    name = f"ct_ctrlc_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(stack.database_url, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
    yield make_conninfo(stack.database_url, dbname=name)
    with psycopg.connect(stack.database_url, autocommit=True) as admin:
        admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


@pytest.mark.parametrize("module", ["crashtest.sink", "crashtest.refund_mcp.server"])
def test_ctrl_c_as_a_server_starts_leaves_it_stopped(database_url, monkeypatch, module):
    """The signal lands after the process exists and before `local_stack` has noted it."""
    started: list[subprocess.Popen] = []

    class Interrupted(subprocess.Popen):
        def __init__(self, args, *a, **k):
            super().__init__(args, *a, **k)
            if not started and list(args)[-1] == module:
                started.append(self)
                signal.raise_signal(signal.SIGINT)

    monkeypatch.setattr(ls.subprocess, "Popen", Interrupted)
    try:
        with pytest.raises(KeyboardInterrupt), ls.local_stack(database_url=database_url):
            pass
        [server] = started
        server.wait(timeout=15)  # TimeoutExpired: it was left running
    finally:
        for p in started:
            p.kill()


def test_ctrl_c_during_the_clean_up_still_stops_every_server(database_url, monkeypatch):
    """A second Ctrl+C, as the first server is being stopped: the other was left running."""
    started: list[subprocess.Popen] = []
    interrupted: list[bool] = []

    class Interrupted(subprocess.Popen):
        def __init__(self, args, *a, **k):
            super().__init__(args, *a, **k)
            started.append(self)

        def terminate(self):
            super().terminate()
            if not interrupted:
                interrupted.append(True)
                signal.raise_signal(signal.SIGINT)

    monkeypatch.setattr(ls.subprocess, "Popen", Interrupted)
    try:
        with pytest.raises(KeyboardInterrupt), ls.local_stack(database_url=database_url):
            pass
        assert interrupted and len(started) >= 2
        for server in started:
            server.wait(timeout=15)  # TimeoutExpired: it was left running
    finally:
        for p in started:
            p.kill()


def test_ctrl_c_still_stops_the_stack_when_postgresql_has_already_exited(
    database_url, monkeypatch, tmp_path
):
    """A console Ctrl+C reaches PostgreSQL too: stopping it then fails, which ended in exit 2."""
    psutil = pytest.importorskip("psutil")  # comes with pgserver

    class Gone:
        def cleanup(self):
            raise psutil.NoSuchProcess(1, "postgres")

    monkeypatch.setattr(ls, "import_pgserver", lambda: None)
    monkeypatch.setattr(ls, "_start_postgres", lambda *a, **k: Gone())
    monkeypatch.setattr(ls, "secure_postgres", lambda *a, **k: database_url)
    with pytest.raises(KeyboardInterrupt), ls.local_stack(tmp_path):
        raise KeyboardInterrupt


@pytest.mark.parametrize(
    "theirs", ["mcp/__init__.py", "crashtest/__init__.py", "calendar.py", "httpx.py"]
)
def test_the_servers_do_not_import_the_users_own_files(
    database_url, monkeypatch, tmp_path, theirs
):
    """`python -m` searches the current folder first, so these hid what the servers need."""
    path = tmp_path / theirs
    path.parent.mkdir(exist_ok=True)
    path.write_text("raise ImportError('the user file was imported')\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    with ls.local_stack(database_url=database_url) as running:
        assert running.sink_url and running.mcp_url
