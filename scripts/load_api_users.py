"""The callers of ``load_api.py`` (run by Locust, not by itself)."""

from __future__ import annotations

import itertools
import json
import os
import random
import uuid
from decimal import Decimal

from locust import HttpUser, events, task  # type: ignore[import-not-found]

PATH = "/v1/accounts"
# What load_api.py reads back from the database and compares with the tally.
TABLE, MONEY = "finance_accounts.accounts", "opening_balance"


def body(amount: str) -> dict[str, str]:
    return {
        "name": str(uuid.uuid4()),
        "account_type": "bank",
        "opening_balance": amount,
    }


def amount() -> str:
    return str(Decimal(random.randrange(10**10)).scaleb(-4))


callers = json.loads(os.environ["LOAD_CALLERS"])
numbers = itertools.count()
told: dict[str, int] = {"created": 0, "deleted": 0}
# workspace -> record id -> the amount its owner was last told
live: dict[str, dict[str, str]] = {}
# one record id per workspace, for callers of other workspaces to try to read
some: dict[str, str] = {}


class Caller(HttpUser):
    def on_start(self) -> None:
        me = callers[next(numbers) % len(callers)]
        self.workspace = me["workspace"]
        self.client.headers["Authorization"] = me["Authorization"]
        self.mine: dict[str, int] = {}  # record id -> version
        self.create()

    @task(3)
    def create(self) -> None:
        key, sent = str(uuid.uuid4()), body(amount())
        headers = {"Idempotency-Key": key}
        made = self.client.post(PATH, json=sent, headers=headers, name="write create")
        if made.status_code != 201:
            return
        record = str(made.json()["id"])
        told["created"] += 1
        self.mine[record] = 1
        live.setdefault(self.workspace, {})[record] = made.json()[MONEY]
        some[self.workspace] = record
        if random.random() < 0.2:  # a caller that did not hear the answer asks again
            with self.client.post(
                PATH,
                json=sent,
                headers=headers,
                name="write replay",
                catch_response=True,
            ) as again:
                if again.status_code != 201 or str(again.json()["id"]) != record:
                    again.failure(f"replay answered {again.status_code}")

    @task(4)
    def read_list(self) -> None:
        self.client.get(f"{PATH}?limit=20&order=desc", name="read list")

    @task(5)
    def read_one(self) -> None:
        if not self.mine:
            return
        record = random.choice(list(self.mine))
        with self.client.get(
            f"{PATH}/{record}", name="read one", catch_response=True
        ) as read:
            if (
                read.status_code != 200
                or read.json()[MONEY] != live[self.workspace][record]
            ):
                read.failure(f"reads back {read.status_code}")

    @task(1)
    def read_others(self) -> None:
        others = [r for w, r in list(some.items()) if w != self.workspace]
        if not others:
            return
        with self.client.get(
            f"{PATH}/{random.choice(others)}", name="read foreign", catch_response=True
        ) as read:
            if read.status_code == 404:
                read.success()
            else:
                read.failure(f"another workspace's record answered {read.status_code}")

    @task(3)
    def change(self) -> None:
        if not self.mine:
            return
        record = random.choice(list(self.mine))
        done = self.client.patch(
            f"{PATH}/{record}",
            json={MONEY: amount(), "expected_version": self.mine[record]},
            name="write change",
        )
        if done.status_code == 200:
            self.mine[record] = done.json()["version"]
            live[self.workspace][record] = done.json()[MONEY]

    @task(1)
    def remove(self) -> None:
        if len(self.mine) < 2:
            return
        record = random.choice(list(self.mine))
        done = self.client.delete(f"{PATH}/{record}", name="write delete")
        if done.status_code == 204:
            told["deleted"] += 1
            del self.mine[record], live[self.workspace][record]


@events.quitting.add_listener
def write_tally(**_: object) -> None:
    with open(os.environ["LOAD_TALLY"], "w") as handle:
        json.dump({**told, "live": live, "table": TABLE, "money": MONEY}, handle)
