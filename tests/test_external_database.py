"""`--database-url`: use an existing PostgreSQL (over TCP, for example) instead of the
bundled one, for environments where pgserver cannot start (two testers' reports,
December 2026). The database must be dedicated to crashtest, so a test refund can
never land in a real `refunds` table.

The databases here are created in the test stack's own PostgreSQL; with an external
stack (Docker Compose, no database URL) those tests are skipped.
"""

from __future__ import annotations

import uuid

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from crashtest import cli, control_token
from crashtest.experiment import local_stack as ls


def test_a_password_never_appears_in_messages():
    assert ls.redact_url("postgresql://u:s3cret@127.0.0.1:5432/c") == (
        "postgresql://u:***@127.0.0.1:5432/c"
    )
    assert ls.redact_url("postgresql://127.0.0.1/c") == "postgresql://127.0.0.1/c"
    assert ls.redact_url("host=x password=s3cret dbname=c") == "host=x password=*** dbname=c"


def test_the_agent_never_gets_the_database_url(monkeypatch):
    """An agent that could reach the sink's database could write refunds past it."""
    env = control_token.agent_env({"CRASHTEST_DATABASE_URL": "postgresql://x", "PATH": "p"})
    assert {k: v for k, v in env.items() if k.upper() != "NO_PROXY"} == {"PATH": "p"}


def test_an_unreachable_database_is_named_without_its_password():
    with pytest.raises(RuntimeError) as info:
        ls.check_dedicated_database("postgresql://u:s3cret@127.0.0.1:1/c", connect_timeout_s=3)
    msg = str(info.value)
    assert msg.startswith("cannot use the PostgreSQL database at postgresql://u:***@127.0.0.1:1/c")
    assert "s3cret" not in msg


@pytest.fixture
def fresh_db(stack):
    """An empty database in the test stack's PostgreSQL; dropped afterwards."""
    if not stack.database_url:
        pytest.skip("an external stack gives no database URL to create databases in")
    name = f"ct_ext_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(stack.database_url, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
    yield make_conninfo(stack.database_url, dbname=name)
    with psycopg.connect(stack.database_url, autocommit=True) as admin:
        admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def test_a_database_with_other_tables_is_refused(fresh_db):
    with psycopg.connect(fresh_db, autocommit=True) as conn:
        conn.execute("CREATE TABLE customers (id INT)")
    with pytest.raises(RuntimeError, match=r"not dedicated to crashtest.*customers"):
        ls.check_dedicated_database(fresh_db)


def test_a_refunds_table_that_is_not_the_sinks_is_refused(fresh_db):
    with psycopg.connect(fresh_db, autocommit=True) as conn:
        conn.execute("CREATE TABLE refunds (id INT, order_id TEXT)")
    with pytest.raises(RuntimeError, match="refunds table that is not the sink's"):
        ls.check_dedicated_database(fresh_db)


def test_selftest_runs_on_a_dedicated_database_twice(fresh_db, capsys):
    """The first run creates the sink's tables; the second finds only those and runs."""
    assert cli.main(["selftest", "--trials", "2", "--database-url", fresh_db]) == 0
    with psycopg.connect(fresh_db) as conn:
        tables = {r[0] for r in conn.execute("SELECT tablename FROM pg_tables "
                                              "WHERE schemaname = current_schema()")}  # fmt: skip
        refunds = conn.execute("SELECT count(*) FROM refunds").fetchone()[0]
    assert tables == set(ls.SINK_TABLES)
    assert refunds == 2 * 2 + 2  # naive: two per trial; stable key: one per trial
    assert cli.main(["selftest", "--trials", "2", "--database-url", fresh_db]) == 0
    assert "Using PostgreSQL at" in capsys.readouterr().err


def test_run_refuses_a_shared_database_before_starting_anything(fresh_db, capsys):
    with psycopg.connect(fresh_db, autocommit=True) as conn:
        conn.execute("CREATE TABLE invoices (id INT)")
    code = cli.main(["run", "refunds", "--agent", "stable_key", "--database-url", fresh_db])
    assert code == 2
    err = capsys.readouterr().err
    assert "not dedicated to crashtest" in err and "invoices" in err
