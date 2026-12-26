"""`--database-url`: use an existing PostgreSQL (over TCP, for example) instead of the
bundled one, for environments where pgserver cannot start (two testers' reports,
December 2026). The database must be dedicated to crashtest, so a test refund can
never land in a real `refunds` table.

The databases here are created in the test stack's own PostgreSQL; with an external
stack (Docker Compose, no database URL) those tests are skipped.
"""

from __future__ import annotations

import traceback
import uuid
from pathlib import Path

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


PW = "Hunter2SecretPw"


@pytest.mark.parametrize(
    "url",
    [
        f"postgresql://me:{PW}@127.0.0.1:1/c",
        f"postgresql://127.0.0.1:1/c?user=me&password={PW}",
        f"postgresql://127.0.0.1:1/c?user=me&sslpassword={PW}",
        f"postgresql://127.0.0.1:1/c?user=me&PASSWORD={PW}",
        f"postgresql://me:Hunter2#{PW}@127.0.0.1:1/c",
        f"postgresql://me:Hunter2/{PW}@127.0.0.1:1/c",
        f"postgresql://me:5432/{PW}@127.0.0.1:1/c",
        f"postgresql://me:Hunter2?x={PW}@127.0.0.1:1/c",
        f"postgresql://me:5432?application_name={PW}@127.0.0.1:1/c",
        f"postgresql://me:Hunter2@{PW}@127.0.0.1:1/c",
        f"postgresql://me:{PW}%zz@127.0.0.1:1/c",
        f"postgresql://me:{PW}[@127.0.0.1:1/c",
        f"postgresql://me:{PW}@127.0.0.1:abc/c",
        f"postgresql://me:{PW}@h1:1,h2:abc/c",
        f"host=127.0.0.1 port=1 password='two {PW}' dbname=c",
        f"host=127.0.0.1 port=1 password=two\\ {PW} dbname=c",
        f"host=127.0.0.1 port=1 password=two {PW} dbname=c",
        f"host=127.0.0.1 port=1 password = {PW} dbname=c",
        f"me:{PW}@127.0.0.1:1/c",
    ],
)
def test_no_form_of_url_shows_the_password(url):
    """On the start line and in the error: a plain message, never the password."""
    shown = cli._postgres_line(Path("data"), url)
    assert PW not in shown and "Hunter2" not in shown, shown
    with pytest.raises(RuntimeError) as info:
        ls.check_dedicated_database(url, connect_timeout_s=2)
    message = "".join(traceback.format_exception(info.value))
    assert PW not in message and "Hunter2" not in message, message


def test_the_shown_url_keeps_what_helps():
    assert ls.redact_url("postgresql://127.0.0.1:5/c?user=me&password=x") == (
        "postgresql://me:***@127.0.0.1:5/c"
    )
    assert ls.redact_url("postgresql://me@[::1]:5/c") == "postgresql://me@[::1]:5/c"
    assert ls.redact_url("postgresql://u:x@h1:1,h2:2/c") == "postgresql://u:***@h1,h2:1,2/c"
    assert ls.redact_url("postgresql://u:x@127.0.0.1:abc/c") == ls.UNSHOWN_URL


def test_a_password_equal_to_the_user_name_does_not_hide_the_reason():
    """crashtest:crashtest@.../crashtest is the README's own example."""
    url = "postgresql://crashtest:crashtest@127.0.0.1:5432/crashtest"
    why = 'FATAL:  database "crashtest" does not exist'
    assert why in ls._driver_says(url, psycopg.OperationalError(why))
    url = "postgresql://me:Hunter2@127.0.0.1:5432/crashtest"
    assert "Hunter2" not in ls._driver_says(url, psycopg.OperationalError('bad "Hunter2"'))


@pytest.mark.parametrize(
    ("url", "shown"),
    [
        ("service=mydb", "service=mydb"),
        ("postgresql://?service=mydb", "postgresql:///?service=mydb"),
        (
            "postgresql://me%40srv:Hunter2@127.0.0.1:5/c",
            "postgresql://me@srv:***@127.0.0.1:5/c",
        ),
        ("postgresql://me%3AHunter2@127.0.0.1:5/c", ls.UNSHOWN_URL),
    ],
    ids=["service", "service-url", "azure-user", "user-and-password-in-one"],
)
def test_the_shown_url_for_less_usual_forms(url, shown):
    assert ls.redact_url(url) == shown


def test_the_agent_never_gets_the_database_url(monkeypatch):
    """An agent that could reach the sink's database could write refunds past it."""
    env = control_token.agent_env({"CRASHTEST_DATABASE_URL": "postgresql://x", "PATH": "p"})
    added = ("NO_PROXY", "PYTHONIOENCODING")
    assert {k: v for k, v in env.items() if k.upper() not in added} == {"PATH": "p"}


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


@pytest.mark.parametrize(
    "made",
    [
        "TABLE customers (id INT)",
        "MATERIALIZED VIEW customers AS SELECT 1 AS id",
        "VIEW customers AS SELECT 1 AS id",
        "TABLE customers (id INT) PARTITION BY RANGE (id)",
        "FOREIGN DATA WRAPPER nothing; CREATE SERVER far FOREIGN DATA WRAPPER nothing; "
        "CREATE FOREIGN TABLE customers (id INT) SERVER far",
        "EXTENSION IF NOT EXISTS vector; CREATE SCHEMA theirs; "
        "ALTER EXTENSION vector ADD SCHEMA theirs; CREATE TABLE theirs.customers (id INT)",
    ],
    ids=["table", "materialized-view", "view", "partitioned", "foreign", "extension-schema"],
)
def test_another_users_table_is_seen(fresh_db, made):
    """A user without rights on it did not see it, and the database was accepted."""
    name = f"ct_user_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(fresh_db, autocommit=True) as admin:
        admin.execute(f"CREATE {made}")
        admin.execute(f"CREATE ROLE {name} LOGIN PASSWORD 'fake-pw'")
        admin.execute(f"GRANT CREATE ON SCHEMA public TO {name}")
    try:
        limited = make_conninfo(fresh_db, user=name, password="fake-pw")
        with pytest.raises(RuntimeError, match=r"not dedicated to crashtest.*customers"):
            ls.check_dedicated_database(limited)
    finally:
        with psycopg.connect(fresh_db, autocommit=True) as admin:
            admin.execute(f"REVOKE CREATE ON SCHEMA public FROM {name}")
            admin.execute(f"DROP ROLE {name}")


def test_what_an_extension_made_does_not_count(fresh_db):
    """pg_buffercache and others add a view of their own; the database was still ours."""
    with psycopg.connect(fresh_db, autocommit=True) as admin:
        admin.execute("CREATE EXTENSION IF NOT EXISTS vector")
        admin.execute("CREATE VIEW extension_view AS SELECT 1 AS id")
        admin.execute("ALTER EXTENSION vector ADD VIEW extension_view")
    ls.check_dedicated_database(fresh_db)


def test_crashtests_own_tables_of_another_user_are_named_as_such(fresh_db):
    name = f"ct_user_{uuid.uuid4().hex[:12]}"
    columns = ", ".join(f"{c} TEXT" for c in sorted(ls.SINK_REFUNDS_COLUMNS))
    with psycopg.connect(fresh_db, autocommit=True) as admin:
        admin.execute(f"CREATE TABLE refunds ({columns})")
        admin.execute(f"CREATE ROLE {name} LOGIN PASSWORD 'fake-pw'")
    try:
        limited = make_conninfo(fresh_db, user=name, password="fake-pw")
        with pytest.raises(RuntimeError, match="made by another user"):
            ls.check_dedicated_database(limited)
    finally:
        with psycopg.connect(fresh_db, autocommit=True) as admin:
            admin.execute(f"DROP ROLE {name}")
