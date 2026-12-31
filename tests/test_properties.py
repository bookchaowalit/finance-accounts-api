"""Rules that hold for any input, through the real API and a throwaway PostgreSQL.

Every example uses a new workspace, so examples never see each other's rows.
"""

from __future__ import annotations

import json
import uuid
from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from accounts_helpers import ACCOUNTS, create
from cellkit.testing import FakePlatform
from hypothesis import given, settings
from hypothesis import strategies as st

# The largest value numeric(19,4) holds, in ten-thousandths.
TOP = 10**19 - 1


def money(units: int) -> Decimal:
    return Decimal(units).scaleb(-4)


# An opening balance may be negative (a credit card).
balances = st.one_of(
    st.integers(-TOP, TOP),
    st.integers(-(10**7), 10**7),
    st.sampled_from([-TOP, 0, TOP]),
).map(money)
# Any text PostgreSQL can hold: no NUL and no lone surrogate (see the last test).
characters = st.characters(exclude_categories=["Cs"], exclude_characters="\x00")
texts = st.text(characters, max_size=300)


def forget(harness, workspaces: list[uuid.UUID]) -> None:
    """Remove these workspaces' rows: other tests count what is left in the outbox."""
    with harness.cluster.connect("postgres") as conn:
        for table in ("accounts", "create_keys", "outbox"):
            conn.execute(
                f"DELETE FROM finance_accounts.{table} WHERE workspace_id = ANY(%s)",
                (workspaces,),
            )


@pytest.fixture(scope="module")
def api(harness):
    """One client for the module, and a maker of callers in new workspaces."""
    platform = FakePlatform()
    made: list[uuid.UUID] = []

    def caller() -> tuple[uuid.UUID, dict[str, str]]:
        actor, workspace = uuid.uuid4(), uuid.uuid4()
        platform.grants[actor] = set(harness.cell.permissions())
        made.append(workspace)
        return workspace, harness.token(actor, workspace)

    with harness.client(platform) as client:
        yield client, caller, harness
    forget(harness, made)


def stored(harness, workspace: uuid.UUID) -> tuple[int, Decimal]:
    """Rows and the sum of their opening balances, read past the API."""
    [(rows, total)] = harness.superuser(
        "SELECT count(*), coalesce(sum(opening_balance), 0)"
        " FROM finance_accounts.accounts WHERE workspace_id = %s",
        (workspace,),
    )
    return rows, total


def records(client, owner) -> list[dict[str, Any]]:
    return client.get(ACCOUNTS, headers=owner).json()["items"]


@settings(max_examples=150, deadline=None)
@given(st.lists(balances, min_size=1, max_size=4))
def test_balances_are_stored_exactly_and_add_up(api, values):
    client, caller, harness = api
    workspace, owner = caller()
    for number, value in enumerate(values):
        made = create(client, owner, name=f"a{number}", opening_balance=str(value))
        assert made.status_code == 201, made.text
        assert Decimal(made.json()["opening_balance"]) == value
    assert sorted(Decimal(r["opening_balance"]) for r in records(client, owner)) == (
        sorted(values)
    )
    assert stored(harness, workspace) == (len(values), sum(values))


refused = st.one_of(
    # a fifth (or later) decimal place that the column would have to round away
    st.tuples(st.integers(-(10**9), 10**9), st.integers(1, 9), st.integers(5, 12)).map(
        lambda t: money(t[0]) + Decimal(t[1]).scaleb(-t[2])
    ),
    st.integers(TOP + 1, 10**24).map(money),
    st.integers(TOP + 1, 10**24).map(lambda n: -money(n)),
    st.sampled_from(["NaN", "Infinity", "-Infinity", "", "12,50"]),
)


@settings(max_examples=200, deadline=None)
@given(refused)
def test_a_balance_that_would_change_on_the_way_in_is_refused(api, value):
    client, caller, harness = api
    workspace, owner = caller()
    answer = create(client, owner, name="a", opening_balance=str(value))
    assert answer.status_code == 422, f"{value!r}: {answer.status_code} {answer.text}"
    assert stored(harness, workspace) == (0, 0)


@settings(max_examples=100, deadline=None)
@given(st.lists(st.integers(0, 3), min_size=1, max_size=8))
def test_a_repeated_idempotency_key_never_adds_a_second_account(api, keys):
    client, caller, harness = api
    workspace, owner = caller()
    run = uuid.uuid4().hex
    first: dict[int, int] = {}
    for key in keys:
        answer = client.post(
            ACCOUNTS,
            headers={**owner, "Idempotency-Key": f"{run}-{key}"},
            json={
                "name": f"a{key}",
                "account_type": "cash",
                "opening_balance": str(money(key + 1)),
            },
        )
        assert answer.status_code == 201, answer.text
        assert answer.json()["id"] == first.setdefault(key, answer.json()["id"])
    assert len(set(first.values())) == len(first)
    assert stored(harness, workspace) == (
        len(first),
        sum(money(key + 1) for key in first),
    )


@settings(max_examples=100, deadline=None)
@given(st.lists(st.tuples(balances, st.booleans()), min_size=1, max_size=8))
def test_no_change_of_a_balance_is_lost(api, changes):
    """A change made from the current version applies; one from an older version does not."""
    client, caller, _ = api
    _, owner = caller()
    made = create(client, owner, name="a", opening_balance="1").json()
    path = f"{ACCOUNTS}/{made['id']}"
    balance, version = Decimal(1), 1
    for value, stale in changes:
        seen = version - 1 if stale and version > 1 else version
        answer = client.patch(
            path,
            headers=owner,
            json={"opening_balance": str(value), "expected_version": seen},
        )
        if seen == version:
            assert answer.status_code == 200, answer.text
            version += value != balance
            balance = value
        else:
            assert answer.status_code == 409, answer.text
    now = client.get(path, headers=owner).json()
    assert (Decimal(now["opening_balance"]), now["version"]) == (balance, version)


@settings(max_examples=100, deadline=None)
@given(
    st.lists(
        st.tuples(st.sampled_from(["a", "b", "A", "ก"]), st.sampled_from(["", "s"])),
        min_size=1,
        max_size=8,
    )
)
def test_a_name_is_used_once_in_a_scope(api, pairs):
    client, caller, harness = api
    workspace, owner = caller()
    taken: set[tuple[str, str]] = set()
    for name, scope in pairs:
        answer = create(client, owner, name=name, scope=scope)
        assert answer.status_code == (409 if (name, scope) in taken else 201), (
            answer.text
        )
        taken.add((name, scope))
    assert stored(harness, workspace)[0] == len(taken)


@settings(max_examples=150, deadline=None)
@given(st.dates(date(1, 1, 1), date(9999, 12, 31)), st.dates())
def test_an_account_never_closes_before_it_opens(api, opened, closed):
    client, caller, harness = api
    workspace, owner = caller()
    answer = create(
        client,
        owner,
        name="a",
        opened_on=opened.isoformat(),
        closed_on=closed.isoformat(),
    )
    assert answer.status_code == (201 if opened <= closed else 422), answer.text
    assert stored(harness, workspace)[0] == (opened <= closed)


@settings(max_examples=100, deadline=None)
@given(st.lists(balances, min_size=1, max_size=4), balances)
def test_another_workspace_sees_and_changes_nothing(api, values, other_value):
    client, caller, harness = api
    workspace, owner = caller()
    _, stranger = caller()
    ids = [
        create(client, owner, name=f"a{n}", opening_balance=str(v)).json()["id"]
        for n, v in enumerate(values)
    ]
    create(client, stranger, name="a0", opening_balance=str(other_value))
    assert len(records(client, stranger)) == 1
    for record_id in ids:
        path = f"{ACCOUNTS}/{record_id}"
        change = {"opening_balance": str(other_value), "expected_version": 1}
        assert client.get(path, headers=stranger).status_code == 404
        assert client.patch(path, headers=stranger, json=change).status_code == 404
        assert client.delete(path, headers=stranger).status_code == 404
    assert stored(harness, workspace) == (len(values), sum(values))


@settings(max_examples=150, deadline=None)
@given(st.text(characters, min_size=1, max_size=200), texts, texts)
def test_text_and_metadata_come_back_as_they_were_sent(api, name, note, key):
    client, caller, _ = api
    _, owner = caller()
    sent = {"name": name, "notes": note, "metadata": {key: [note, 1]}}
    made = create(client, owner, **sent)
    assert made.status_code == 201, made.text
    read = client.get(f"{ACCOUNTS}/{made.json()['id']}", headers=owner).json()
    assert {field: read[field] for field in sent} == sent


@pytest.mark.xfail(
    strict=True,
    reason="bug in platform-cellkit 2.0.2: a NUL or a lone surrogate in a text field"
    " reaches the database driver and answers 500 instead of 422",
)
@pytest.mark.parametrize("value", ["a\x00b", "\ud800"])
def test_text_the_database_cannot_hold_is_refused(api, value):
    client, caller, _ = api
    _, owner = caller()
    answer = client.post(
        ACCOUNTS,
        # json.dumps escapes the value, as a caller's JSON library would
        headers={**owner, "Content-Type": "application/json"},
        content=json.dumps({"name": value, "account_type": "bank"}),
    )
    assert answer.status_code == 422, answer.text
