"""What the database itself guarantees, whatever the code above it does.

db/roles.sql says the API role is bound by row level security and owns nothing, and
the publisher sweeps the outbox and nothing else; SPEC-003 fixes what an account
may hold. These tests go straight to the throwaway PostgreSQL, past the API.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import psycopg
import pytest

SCHEMA = "finance_accounts"
API, PUBLISHER, MIGRATOR = (
    "finance_accounts_api",
    "finance_accounts_publisher",
    "finance_accounts_migrator",
)
TABLE = f"{SCHEMA}.accounts"
# A row with only what a caller must say; the database fills in the rest.
ROW = {"account_type": "bank"}


# Workspaces whose rows were committed, to take out again after each test.
COMMITTED: list[uuid.UUID] = []


@pytest.fixture(autouse=True)
def forget_committed(harness):
    """Other tests count what is left in the outbox of the session's database."""
    yield
    with harness.cluster.connect("postgres") as conn:
        for table in ("accounts", "create_keys", "outbox"):
            conn.execute(
                f"DELETE FROM {SCHEMA}.{table} WHERE workspace_id = ANY(%s)",
                (COMMITTED,),
            )
    COMMITTED.clear()


@contextmanager
def session(
    harness, role: str, workspace: uuid.UUID | None = None
) -> Iterator[psycopg.Connection[Any]]:
    """A connection as ``role``, bound to ``workspace`` as the API binds it; never committed."""
    conn = harness.cluster.connect(role)
    try:
        if workspace:
            conn.execute(
                "SELECT set_config('app.workspace_id', %s, true)", (str(workspace),)
            )
        yield conn
    finally:
        conn.rollback()
        conn.close()


def insert(conn, table: str, **values: Any) -> Any:
    names, marks = ", ".join(values), ", ".join(["%s"] * len(values))
    return conn.execute(
        f"INSERT INTO {table} ({names}) VALUES ({marks}) RETURNING *",
        list(values.values()),
    ).fetchone()


def row(workspace: uuid.UUID, **values: Any) -> dict[str, Any]:
    named = {"name": uuid.uuid4().hex}
    return {"workspace_id": workspace, **ROW, **named, **values}


def test_the_database_fills_in_what_the_caller_left_out(harness):
    workspace = uuid.uuid4()
    with session(harness, API, workspace) as conn:
        made = conn.execute(
            f"INSERT INTO {TABLE} (workspace_id, name, account_type) VALUES (%s, 'a', 'cash')"
            " RETURNING currency, scope, status, version, created_at = updated_at, id >= 1000000",
            (workspace,),
        ).fetchone()
    assert made == ("THB", "", "active", 1, True, True)


@pytest.mark.parametrize(
    "bad",
    [
        {"name": None},
        {"name": "n" * 201},
        {"account_type": None},
        {"account_type": "loan"},
        {"currency": None},
        {"currency": "thb"},
        {"currency": "BAHT"},
        {"scope": None},
        {"scope": "s" * 65},
        {"status": None},
        {"status": "gone"},
        {"version": None},
        {"created_at": None},
        {"updated_at": None},
        {"metadata": "[1]"},
        {"metadata": '"text"'},
        {"workspace_id": None},
    ],
)
def test_the_database_refuses_a_value_an_account_may_not_hold(harness, bad):
    workspace = uuid.uuid4()
    with session(harness, API, workspace) as conn:
        # Past row level security: a row without a workspace is nobody's.
        refused = (psycopg.errors.IntegrityError, psycopg.errors.InsufficientPrivilege)
        with pytest.raises(refused):
            insert(conn, TABLE, **row(workspace, **bad))


def test_a_name_is_used_once_in_a_scope_of_a_workspace(harness):
    workspace = uuid.uuid4()
    with session(harness, API, workspace) as conn:
        insert(conn, TABLE, **row(workspace, name="a"))
        insert(conn, TABLE, **row(workspace, name="a", scope="s"))
        with pytest.raises(psycopg.errors.UniqueViolation):
            insert(conn, TABLE, **row(workspace, name="a"))


def test_two_workspaces_can_hold_the_same_imported_id(harness):
    """An import keeps the old id, so ids are unique in a workspace only."""
    first, second = uuid.uuid4(), uuid.uuid4()
    COMMITTED.extend((first, second))
    for workspace in (first, second):
        with harness.cluster.connect(API) as conn:
            conn.execute(
                "SELECT set_config('app.workspace_id', %s, true)", (str(workspace),)
            )
            insert(conn, TABLE, **row(workspace, id=4242, legacy_id=4242))


def test_an_imported_id_is_used_once_in_a_workspace(harness):
    workspace = uuid.uuid4()
    with session(harness, API, workspace) as conn:
        insert(conn, TABLE, **row(workspace, legacy_id=7))
        with pytest.raises(psycopg.errors.UniqueViolation):
            insert(conn, TABLE, **row(workspace, legacy_id=7))


def test_a_create_key_belongs_to_one_actor_in_one_workspace(harness):
    workspace, actor = uuid.uuid4(), uuid.uuid4()
    key = {"actor": actor, "kind": "account", "key": "k" * 8, "record_id": 1}
    with session(harness, API, workspace) as conn:
        insert(conn, f"{SCHEMA}.create_keys", workspace_id=workspace, **key)
        other = {**key, "actor": uuid.uuid4()}
        insert(conn, f"{SCHEMA}.create_keys", workspace_id=workspace, **other)
        with pytest.raises(psycopg.errors.UniqueViolation):
            insert(conn, f"{SCHEMA}.create_keys", workspace_id=workspace, **key)
    for bad in ({"key": "k" * 7}, {"key": "k" * 201}, {"kind": "other"}):
        with (
            session(harness, API, workspace) as conn,
            pytest.raises(psycopg.errors.CheckViolation),
        ):
            insert(
                conn,
                f"{SCHEMA}.create_keys",
                workspace_id=workspace,
                **{**key, **bad},
            )


def committed(harness, workspace: uuid.UUID) -> None:
    """One row of each workspace table, so another session has something it must not see."""
    COMMITTED.append(workspace)
    with harness.cluster.connect(API) as conn:
        conn.execute(
            "SELECT set_config('app.workspace_id', %s, true)", (str(workspace),)
        )
        insert(conn, TABLE, **row(workspace))
        insert(
            conn,
            f"{SCHEMA}.create_keys",
            workspace_id=workspace,
            actor=uuid.uuid4(),
            kind="account",
            key=uuid.uuid4().hex,
            record_id=1,
        )
        insert(
            conn,
            f"{SCHEMA}.outbox",
            workspace_id=workspace,
            type="t",
            subject="s",
            payload="{}",
        )


def seen(conn, table: str, workspace: uuid.UUID) -> int:
    query = f"SELECT count(*) FROM {SCHEMA}.{table} WHERE workspace_id = %s"
    return int(conn.execute(query, (workspace,)).fetchone()[0])


@pytest.mark.parametrize("table", ["accounts", "create_keys", "outbox"])
def test_a_workspace_is_invisible_outside_it(harness, table):
    workspace = uuid.uuid4()
    committed(harness, workspace)
    with session(harness, API, workspace) as conn:
        assert seen(conn, table, workspace) == 1
    # Not even the migrator, which owns the tables, reads without a workspace.
    for role, bound in ((API, uuid.uuid4()), (API, None), (MIGRATOR, None)):
        with session(harness, role, bound) as conn:
            assert seen(conn, table, workspace) == 0, (role, bound)


def test_a_workspace_cannot_write_into_another(harness):
    mine, theirs = uuid.uuid4(), uuid.uuid4()
    committed(harness, theirs)
    with (
        session(harness, API, mine) as conn,
        pytest.raises(psycopg.errors.InsufficientPrivilege),
    ):
        insert(conn, TABLE, **row(theirs))
    with session(harness, API, mine) as conn:
        assert conn.execute(f"DELETE FROM {TABLE}").rowcount == 0


def test_a_row_is_not_slipped_into_another_workspace_without_reading_it_back(harness):
    # Without RETURNING only the policy's WITH CHECK stands between the two workspaces.
    mine, theirs = uuid.uuid4(), uuid.uuid4()
    COMMITTED.append(theirs)
    values = row(theirs)
    names, marks = ", ".join(values), ", ".join(["%s"] * len(values))
    query = f"INSERT INTO {TABLE} ({names}) VALUES ({marks})"
    with (
        session(harness, API, mine) as conn,
        pytest.raises(psycopg.errors.InsufficientPrivilege),
    ):
        conn.execute(query, list(values.values()))


def test_the_publisher_reads_the_outbox_of_every_workspace(harness):
    first, second = uuid.uuid4(), uuid.uuid4()
    committed(harness, first)
    committed(harness, second)
    with session(harness, PUBLISHER) as conn:
        assert (seen(conn, "outbox", first), seen(conn, "outbox", second)) == (1, 1)


READ, APPEND = {"SELECT"}, {"SELECT", "INSERT"}
# Exactly what each runtime role may do, table by table: no more and no less.
GRANTS = {
    API: {
        "accounts": {"SELECT", "INSERT", "UPDATE", "DELETE"},
        "create_keys": APPEND,
        "outbox": APPEND,
        "ref_targets": READ,
        "ref_sources": READ,
        "ref_offsets": set(),
    },
    PUBLISHER: {
        "accounts": set(),
        "create_keys": set(),
        "outbox": READ,
        "ref_targets": {"SELECT", "INSERT", "UPDATE"},
        "ref_sources": {"SELECT", "INSERT", "UPDATE"},
        "ref_offsets": {"SELECT", "INSERT", "UPDATE"},
    },
}
MARKS = {"published_at", "attempts", "next_attempt_at", "last_error"} | {
    "relayed_at",
    "relay_attempts",
    "relay_next_at",
    "relay_error",
}


@pytest.mark.parametrize("role", [API, PUBLISHER])
def test_a_runtime_role_holds_only_what_it_needs(harness, role):
    for table, expected in GRANTS[role].items():
        held = {
            privilege
            for privilege in (
                "SELECT",
                "INSERT",
                "UPDATE",
                "DELETE",
                "TRUNCATE",
                "REFERENCES",
                "TRIGGER",
            )
            if harness.superuser(
                "SELECT has_table_privilege(%s, %s, %s)",
                (role, f"{SCHEMA}.{table}", privilege),
            )[0][0]
        }
        assert held == expected, table


@pytest.mark.parametrize(
    ("role", "columns"), [(API, MARKS | {"execution_id"}), (PUBLISHER, MARKS)]
)
def test_an_event_once_written_is_only_marked(harness, role, columns):
    changeable = {
        name
        for (name,) in harness.superuser(
            "SELECT column_name FROM information_schema.columns"
            " WHERE table_schema = %s AND table_name = 'outbox'"
            " AND has_column_privilege(%s, %s, column_name, 'UPDATE')",
            (SCHEMA, role, f"{SCHEMA}.outbox"),
        )
    }
    assert changeable == columns


@pytest.mark.parametrize("role", [API, PUBLISHER, MIGRATOR])
def test_no_role_can_get_around_the_rules(harness, role):
    [flags] = harness.superuser(
        "SELECT rolsuper, rolbypassrls, rolcreaterole, rolcreatedb, rolinherit"
        " FROM pg_roles WHERE rolname = %s",
        (role,),
    )
    superuser, bypass, create_role, create_db, inherit = flags
    assert (superuser, bypass, create_role) == (False, False, False)
    if role != MIGRATOR:
        assert (create_db, inherit) == (False, False)
