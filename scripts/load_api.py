"""Load and short soak of this API on this machine, never a live service.

    .venv/bin/python scripts/load_api.py [--users 20] [--seconds 90]

It builds its own throwaway PostgreSQL (Unix socket only), answers for the platform
with the kit's fake and serves the API on 127.0.0.1, so it cannot reach a hosted
database. Locust drives it (run through ``uvx``, so it is not a dependency of the
service). The run fails when a limit below is passed or when the rows do not match
what the callers were told.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from decimal import Decimal
from pathlib import Path

import uvicorn
from cellkit import refs
from cellkit.app import create_app
from cellkit.auth import TokenVerifier
from cellkit.db import LocalCluster, Names, migrate
from cellkit.spec import load
from cellkit.testing import ISSUER, FakePlatform, Harness
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

ROOT = Path(__file__).resolve().parent.parent
LOCUST = "locust==2.49.0"
# The limits: milliseconds at the 95th percentile. A new database connection is
# opened for every request, as in production.
P95_MS = {"read": 500, "write": 1000}
MIN_PER_SECOND = 20
WORKSPACES = 5


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def key_pair() -> tuple[str, str]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    public = key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return private.decode(), public.decode()


def main() -> int:
    parser = argparse.ArgumentParser(description="Load and soak the API locally.")
    parser.add_argument("--users", type=int, default=20)
    parser.add_argument("--seconds", type=int, default=90)
    args = parser.parse_args()

    # Never a real broker or database, whatever the shell exports.
    cell = load(ROOT / "cell.yaml")
    for name in [n for n in os.environ if n.startswith((f"{cell.env}_", "PG"))]:
        del os.environ[name]
    refs.AUTOTRUST = True
    uvx = shutil.which("uvx") or str(Path.home() / ".local/bin/uvx")
    with tempfile.TemporaryDirectory(prefix="load-") as tmp:
        cluster = LocalCluster(Names(cell), Path(tmp) / "data", Path(tmp) / "sock")
        cluster.init()
        cluster.start()
        try:
            cluster.bootstrap()
            migrate(cluster)
            private, public = key_pair()
            harness = Harness(cell, cluster, private, public)
            platform = FakePlatform()
            workspaces = [uuid.uuid4() for _ in range(WORKSPACES)]
            callers = []
            for i in range(args.users):
                actor, workspace = uuid.uuid4(), workspaces[i % WORKSPACES]
                platform.grants[actor] = set(cell.permissions())
                header = harness.token(actor, workspace, ttl=args.seconds + 300)
                callers.append({"workspace": str(workspace), **header})
            app = create_app(
                cell,
                lambda: cluster.connect(cell.role("api")),
                TokenVerifier(public, ISSUER, cell.audience),
                platform,
            )
            port = free_port()
            server = uvicorn.Server(
                uvicorn.Config(app, host="127.0.0.1", port=port, log_level="critical")
            )
            thread = threading.Thread(target=server.run, daemon=True)
            thread.start()
            while not server.started:
                time.sleep(0.05)
            out, tally = Path(tmp) / "stats", Path(tmp) / "tally.json"
            command = [uvx, "--from", LOCUST, "locust", "--headless", "--only-summary"]
            command += ["-f", str(ROOT / "scripts" / "load_api_users.py")]
            command += ["-u", str(args.users), "-r", str(args.users)]
            command += ["-t", f"{args.seconds}s", "-s", "30", "--csv", str(out)]
            command += ["--host", f"http://127.0.0.1:{port}"]
            env = {
                **os.environ,
                "LOAD_CALLERS": json.dumps(callers),
                "LOAD_TALLY": str(tally),
            }
            try:
                run = subprocess.run(command, env=env, capture_output=True, text=True)
            finally:
                server.should_exit = True
                thread.join(30)
            if not tally.exists():
                print(f"LOAD FAILED: no tally\n{run.stderr[-3000:]}", file=sys.stderr)
                return 1
            with open(f"{out}_stats.csv", newline="") as handle:
                stats = {row["Name"]: row for row in csv.DictReader(handle)}
            told = json.loads(tally.read_text())
            found = {
                str(workspace): {str(i): amount for i, amount in rows}
                for workspace in workspaces
                for rows in [
                    harness.superuser(
                        f"SELECT id, {told['money']} FROM {told['table']}"
                        " WHERE workspace_id = %s",
                        (workspace,),
                    )
                ]
            }
            [(left,)] = harness.superuser(
                "SELECT count(*) FROM pg_stat_activity WHERE usename = %s",
                (cell.role("api"),),
            )
        finally:
            cluster.stop()

    total = stats.pop("Aggregated")
    live = {
        workspace: {i: Decimal(a) for i, a in records.items()}
        for workspace, records in told["live"].items()
    }
    summary = {
        "users": args.users,
        "seconds": args.seconds,
        "cpus": os.cpu_count(),
        "requests": int(total["Request Count"]),
        "failures": int(total["Failure Count"]),
        "per_second": round(float(total["Requests/s"]), 1),
        "p95_ms": {name: int(row["95%"]) for name, row in sorted(stats.items())},
        "created": told["created"],
        "deleted": told["deleted"],
        "rows": sum(len(records) for records in found.values()),
        "money": str(sum(sum(r.values(), Decimal(0)) for r in found.values())),
        "connections_left": left,
    }
    print(json.dumps(summary))
    problems = []
    if run.returncode or summary["failures"]:
        problems.append(f"failed requests:\n{run.stderr[-3000:]}")
    if summary["per_second"] < MIN_PER_SECOND:
        problems.append(f"only {summary['per_second']} requests a second")
    for name, p95 in summary["p95_ms"].items():
        limit = P95_MS[name.split()[0]]
        if p95 >= limit:
            problems.append(f"{name}: p95 {p95} ms, limit {limit} ms")
    if not told["created"]:
        problems.append("nothing was created")
    for space, records in found.items():
        expected = live.get(space, {})
        if records != expected:
            wrong = {
                record
                for record in records.keys() | expected.keys()
                if records.get(record) != expected.get(record)
            }
            problems.append(f"{len(wrong)} records differ from what callers were told")
    if left:
        problems.append(f"{left} database connections left open")
    for problem in problems:
        print(f"LOAD FAILED: {problem}", file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
