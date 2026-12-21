"""Several sinks (or result loaders) that start at once on one empty database.

`CREATE ... IF NOT EXISTS` is not safe against another session that creates the same
thing, so one of two sinks starting together failed with a unique violation. Nothing here
depends on timing: the first session runs the schema and is held before its commit, and
the second one is only released once PostgreSQL reports that it waits.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
import uuid

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from crashtest.experiment import local_stack as ls
from crashtest.results import __main__ as results_cli
from crashtest.results import store
from crashtest.sink import app as sink_app


@pytest.fixture
def empty_db(stack):
    if not stack.database_url:
        pytest.skip("an external stack gives no database URL to create databases in")
    name = f"ct_race_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(stack.database_url, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
    yield make_conninfo(stack.database_url, dbname=name)
    with psycopg.connect(stack.database_url, autocommit=True) as admin:
        admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


class _Start(threading.Thread):
    """Runs `target` in a thread and keeps its exception for `result`."""

    def __init__(self, target) -> None:
        super().__init__(daemon=True)
        self._call = target
        self.error: BaseException | None = None
        self.start()

    def run(self) -> None:
        try:
            self._call()
        except BaseException as exc:
            self.error = exc

    def result(self) -> None:
        self.join(60)
        assert not self.is_alive(), "the start never finished"
        if self.error is not None:
            raise self.error


def _start_sink() -> None:
    """The sink's own startup and shutdown (it reads DATABASE_URL)."""

    async def once() -> None:
        async with sink_app.lifespan(sink_app.FastAPI()):
            pass

    # psycopg's async mode needs a selector loop on Windows (crashtest.sink.__main__).
    asyncio.run(once(), loop_factory=asyncio.SelectorEventLoop)


def _load_results(url: str) -> None:
    with results_cli._connect(url) as conn:
        store.ensure_schema(conn)


def _wait_until_blocked_by(url: str, holder_pid: int, start: _Start) -> None:
    """Return once some session waits for a lock that `holder_pid` holds."""
    deadline = time.monotonic() + 60
    with psycopg.connect(url, autocommit=True) as conn:
        while time.monotonic() < deadline:
            row = conn.execute(
                "SELECT count(*) FROM pg_stat_activity WHERE %s = ANY(pg_blocking_pids(pid))",
                (holder_pid,),
            ).fetchone()
            if row[0]:
                return
            assert start.is_alive(), f"the second start did not wait: {start.error!r}"
            time.sleep(0.02)
    pytest.fail("the second start never waited for the first")


def _tables(url: str) -> set[str]:
    with psycopg.connect(url) as conn:
        rows = conn.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname IN ('public', 'results')"
        )
        return {r[0] for r in rows}


def _default_isolation(url: str, level: str) -> None:
    """Make `level` what every later connection to this database uses unless it says otherwise."""
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(
            f"ALTER DATABASE \"{conn.info.dbname}\" SET default_transaction_isolation = '{level}'"
        )


ISOLATION = pytest.mark.parametrize(
    "isolation", ["read committed", "repeatable read", "serializable"]
)


@ISOLATION
def test_a_second_sink_waits_for_the_first_ones_tables(empty_db, monkeypatch, isolation):
    _default_isolation(empty_db, isolation)
    monkeypatch.setenv("DATABASE_URL", empty_db)
    with psycopg.connect(empty_db) as first:
        first.execute(sink_app._schema_sql())
        second = _Start(_start_sink)
        _wait_until_blocked_by(empty_db, first.info.backend_pid, second)
        # The setup is one transaction: a run that checks the database now sees no part of it.
        ls.check_dedicated_database(empty_db)
        assert _tables(empty_db) == set()
        first.commit()
        second.result()
    assert _tables(empty_db) == set(ls.SINK_TABLES)
    with psycopg.connect(empty_db) as conn:
        assert conn.execute("SELECT count(*) FROM sink_meta").fetchone()[0] == 1


def test_a_sink_that_dies_during_the_setup_does_not_block_the_next(empty_db, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", empty_db)
    first = psycopg.connect(empty_db)
    first.execute(sink_app._schema_sql())
    second = _Start(_start_sink)
    _wait_until_blocked_by(empty_db, first.info.backend_pid, second)
    with psycopg.connect(empty_db, autocommit=True) as admin:
        admin.execute("SELECT pg_terminate_backend(%s)", (first.info.backend_pid,))
    second.result()
    first.close()
    assert _tables(empty_db) == set(ls.SINK_TABLES)


def test_a_sink_stops_waiting_and_says_why(empty_db, monkeypatch):
    schema = sink_app._schema_sql()
    short = schema.replace("lock_timeout = '20s'", "lock_timeout = '200ms'")
    assert short != schema
    monkeypatch.setattr(sink_app, "_schema_sql", lambda: short)
    monkeypatch.setenv("DATABASE_URL", empty_db)
    with psycopg.connect(empty_db) as first:
        first.execute(schema)
        with pytest.raises(RuntimeError, match="Another sink may still be starting"):
            _Start(_start_sink).result()


@ISOLATION
def test_a_second_results_loader_waits_for_the_first(empty_db, isolation):
    _default_isolation(empty_db, isolation)
    with psycopg.connect(empty_db) as first:
        store.ensure_schema(first)
        second = _Start(lambda: _load_results(empty_db))
        _wait_until_blocked_by(empty_db, first.info.backend_pid, second)
        first.commit()
        second.result()
    assert _tables(empty_db) == {"runs", "trials"}


def _results_file(folder, verdict: str):
    path = folder / "run.json"
    trial = {"order_id": "o", "effects_committed": 1, "verdict": verdict}
    started = "2026-12-19T00:00:00+00:00"
    path.write_text(
        json.dumps({"experiment": "dbos_crash", "started_at": started, "trials": [trial]})
    )
    return path


@ISOLATION
@pytest.mark.parametrize("same_contents", [True, False])
def test_two_loads_of_one_file_store_it_once(empty_db, tmp_path, isolation, same_contents):
    """The second load finds the file not loaded, then meets the first one's row."""
    _default_isolation(empty_db, isolation)
    _load_results(empty_db)  # the tables exist, so only the files can collide
    path = _results_file(tmp_path, "correct")
    statuses = []

    def load_again() -> None:
        with results_cli._connect(empty_db) as conn:
            statuses.append(store.load_file(conn, path, tmp_path))

    with psycopg.connect(empty_db) as first:
        assert store.load_file(first, path, tmp_path) == ("loaded", 1)
        if not same_contents:
            _results_file(tmp_path, "duplicate")
        second = _Start(load_again)
        _wait_until_blocked_by(empty_db, first.info.backend_pid, second)
        first.commit()
        if same_contents:
            second.result()
            assert statuses == [("already loaded", 1)]
        else:
            with pytest.raises(store.ChangedResultsFile):
                second.result()
    with psycopg.connect(empty_db) as conn:
        assert conn.execute("SELECT verdict FROM results.trials").fetchall() == [("correct",)]


def test_a_results_loader_stops_waiting_and_says_why(empty_db, tmp_path, monkeypatch):
    schema = store.SCHEMA.read_text(encoding="utf-8")
    short = tmp_path / "schema.sql"
    short.write_text(schema.replace("lock_timeout = '20s'", "lock_timeout = '200ms'"))
    assert short.read_text() != schema
    with psycopg.connect(empty_db) as first:
        first.execute(schema)
        monkeypatch.setattr(store, "SCHEMA", short)
        # In a thread with a time limit: without the lock, this would wait for `first`.
        with pytest.raises(RuntimeError, match="Another load may still be"):
            _Start(lambda: _load_results(empty_db)).result()
