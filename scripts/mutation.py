"""Mutation testing of the money, permission and data-loss rules; not part of the normal test run.

    .venv/bin/python scripts/mutation.py [--jobs 4] [--min 70] [--only cell.yaml]

The service code is the pinned platform-cellkit package; what this repository owns is
its rules: ``cell.yaml``, the migrations and the roles. Each mutant changes one of them
in a throw-away copy of the repository and runs the tests there (``pytest -x``). A mutant
is caught when a test fails. One whose database cannot even be built says nothing about
the tests, so it is left out of the score and listed: caught is never counted for a
mutant that was not tested (score = caught / (caught + survived)).
"""

from __future__ import annotations

import argparse
import copy
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent
SPEC = "cell.yaml"
SQL_FILES = (
    "db/roles.sql",
    "migrations/0001_*.sql",
    "migrations/0002_*.sql",
)
# Builds the database of the copy, as the test fixtures do.
BUILD = """
import pathlib, shutil, sys, tempfile
from cellkit.db import LocalCluster, Names, migrate
from cellkit.spec import load
cell = load(pathlib.Path('cell.yaml').resolve())
tmp = pathlib.Path(tempfile.mkdtemp(prefix='mu-'))
cluster = LocalCluster(Names(cell), tmp / 'data', tmp / 'sock')
try:
    cluster.init(); cluster.start(); cluster.bootstrap(); migrate(cluster)
finally:
    cluster.stop(); shutil.rmtree(tmp, ignore_errors=True)
"""
Mutant = tuple[str, str, str]  # file, what changed, the file's new text


def spec_mutants(text: str) -> Iterator[Mutant]:
    """One rule of cell.yaml loosened, tightened or dropped."""
    spec: dict[str, Any] = yaml.safe_load(text)

    def mutant(what: str, change: Any) -> Mutant:
        other = copy.deepcopy(spec)
        change(other["resources"])
        return SPEC, what, yaml.safe_dump(other, sort_keys=False, allow_unicode=True)

    for name, resource in spec["resources"].items():
        for field, rules in resource["fields"].items():
            at = f"{name}.{field}"

            def edit(key: str, value: Any, n: str = name, f: str = field) -> Any:
                def change(resources: Any) -> None:
                    if value is None:
                        del resources[n]["fields"][f][key]
                    else:
                        resources[n]["fields"][f][key] = value

                return change

            required = not rules.get("required", False)
            yield mutant(f"{at}: required = {required}", edit("required", required))
            for key in ("min", "references", "json"):
                if key in rules:
                    yield mutant(f"{at}: no {key}", edit(key, None))
            if rules["type"] == "money":
                yield mutant(f"{at}: money -> decimal", edit("type", "decimal"))
            if rules["type"] == "currency":
                yield mutant(f"{at}: currency -> text", edit("type", "text"))
            if "max_length" in rules:
                longer = rules["max_length"] + 1
                yield mutant(f"{at}: max_length + 1", edit("max_length", longer))
            if "default" in rules:
                other = "XXX" if rules["default"] != "XXX" else "YYY"
                yield mutant(f"{at}: default {other}", edit("default", other))
            for key in ("values", "refuse_status"):
                for value in rules.get(key, []):
                    rest = [v for v in rules[key] if v != value]
                    yield mutant(f"{at}: {key} without {value}", edit(key, rest))
        for key in ("filters", "graph"):
            for value in resource.get(key, []):

                def drop(
                    resources: Any, n: str = name, k: str = key, v: str = value
                ) -> None:
                    resources[n][k].remove(v)

                yield mutant(f"{name}: {key} without {value}", drop)
        for field, rules in resource["fields"].items():
            # Events carry reference data only: no amounts, names or notes.
            if field not in resource.get("graph", []) and rules["type"] in (
                "money",
                "text",
            ):

                def leak(resources: Any, n: str = name, f: str = field) -> None:
                    resources[n]["graph"].append(f)

                yield mutant(f"{name}: graph also sends {field}", leak)


def closing(text: str, opening: int) -> int:
    """The index of the parenthesis that closes the one at ``opening``."""
    depth = 0
    for index in range(opening, len(text)):
        depth += {"(": 1, ")": -1}.get(text[index], 0)
        if not depth:
            return index
    raise ValueError(f"unbalanced parenthesis at {opening}")


def sql_mutants(file: str, text: str) -> Iterator[Mutant]:
    """One constraint, policy, grant or role option of a SQL file weakened."""
    code = re.sub(r"--[^\n]*", lambda m: " " * len(m[0]), text)  # same offsets

    def mutant(start: int, end: int, new: str) -> Mutant:
        line = text.count("\n", 0, start) + 1
        old = " ".join(text[start:end].split())
        return (
            file,
            f"line {line}: {old[:60]!r} -> {new[:40]!r}",
            (text[:start] + new + text[end:]),
        )

    for keyword in ("CHECK", "USING"):
        for match in re.finditer(rf"\b{keyword} \(", code):
            opening = match.end() - 1
            yield mutant(opening, closing(code, opening) + 1, "(true)")
    swaps = [
        (r" NOT NULL\b(?! DEFAULT now)", ""),
        (r"\bENABLE ROW LEVEL SECURITY", "DISABLE ROW LEVEL SECURITY"),
        (r"(?<!NO )\bFORCE ROW LEVEL SECURITY", "NO FORCE ROW LEVEL SECURITY"),
        (r"\bCREATE UNIQUE INDEX", "CREATE INDEX"),
        (r"(?<=PRIMARY KEY \()workspace_id, (?=\w)", ""),
        (r"(?<=DEFAULT )'[^']*'", "'XXX'"),
        (r"(?<=DEFAULT )1\b", "2"),
        (r"\bNOSUPERUSER\b", "SUPERUSER"),
        (r"\bNOBYPASSRLS\b", "BYPASSRLS"),
        (r"\bNOCREATEDB\b", "CREATEDB"),
        (r"\bNOCREATEROLE\b", "CREATEROLE"),
        (r"\bNOINHERIT\b", "INHERIT"),
    ]
    for pattern, new in swaps:
        for match in re.finditer(pattern, code):
            yield mutant(match.start(), match.end(), new)
    for match in re.finditer(r"\bGRANT [^;']*;", code):
        yield mutant(match.start(), match.end(), "SELECT 1;")
        statement = text[match.start() : match.end()]
        wider = re.sub(r"^GRANT .*? ON (?!SCHEMA|SEQUENCE|FUNCTION|DATABASE)",
                       "GRANT ALL ON ", statement)  # fmt: skip
        if wider != statement:
            yield mutant(match.start(), match.end(), wider)


def mutants(only: str | None) -> list[Mutant]:
    found = list(spec_mutants((ROOT / SPEC).read_text(encoding="utf-8")))
    for pattern in SQL_FILES:
        [path] = ROOT.glob(pattern)
        file = str(path.relative_to(ROOT))
        found += sql_mutants(file, path.read_text(encoding="utf-8"))
    return [m for m in found if not only or only in m[0]]


def run(mutant: Mutant | None) -> str:
    """ "caught", "survived" or "no database" for the repository with one file changed."""
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("PG") and k not in ("DATABASE_URL", "SENTRY_DSN")
    }
    env["CI"] = "1"  # Hypothesis then repeats the same inputs for every mutant
    with tempfile.TemporaryDirectory(prefix="mutant-") as tmp:
        copy_of = Path(tmp) / "repo"
        shutil.copytree(
            ROOT,
            copy_of,
            ignore=shutil.ignore_patterns(".git", ".venv", "node_modules", ".*cache*"),
        )
        if mutant:
            (copy_of / mutant[0]).write_text(mutant[2], encoding="utf-8")

        def passes(*command: str) -> bool:
            done = subprocess.run(
                [sys.executable, "-B", *command],
                cwd=copy_of,
                env=env,
                capture_output=True,
                timeout=900,
            )
            return done.returncode == 0

        if not passes("-c", BUILD):
            return "no database"
        ok = passes("-m", "pytest", "-x", "-q", "-p", "no:cacheprovider", "tests")
        return "survived" if ok else "caught"


def main() -> int:
    parser = argparse.ArgumentParser(description=str(__doc__).splitlines()[0])
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--min", type=float, default=70.0, help="percent caught")
    parser.add_argument("--only", help="only files whose path holds this text")
    args = parser.parse_args()
    # A score means something only when the tests pass on the unchanged rules,
    # written the way the cell.yaml mutants are written.
    spec = yaml.safe_load((ROOT / SPEC).read_text(encoding="utf-8"))
    unchanged = yaml.safe_dump(spec, sort_keys=False, allow_unicode=True)
    for baseline in (None, (SPEC, "rewritten", unchanged)):
        if run(baseline) != "survived":
            print("the tests do not pass on the unchanged repository", file=sys.stderr)
            return 2
    todo = mutants(args.only)
    with ThreadPoolExecutor(args.jobs) as pool:
        results = list(zip(todo, pool.map(run, todo), strict=True))
    total_caught = total = 0
    for file in dict.fromkeys(m[0] for m in todo):
        of_file = [(m, result) for m, result in results if m[0] == file]
        caught = sum(result == "caught" for _, result in of_file)
        counted = sum(result != "no database" for _, result in of_file)
        total_caught, total = total_caught + caught, total + counted
        left_out = len(of_file) - counted
        print(
            f"{file}: {caught}/{counted} caught, {counted - caught} survived, {left_out} left out"
        )
        for (_, what, _), result in of_file:
            if result != "caught":
                print(f"  {result}: {what}")
    score = 100 * total_caught / total if total else 0.0
    print(f"total: {total_caught}/{total} caught ({score:.1f}%), limit {args.min}%")
    return 0 if score >= args.min else 1


if __name__ == "__main__":
    sys.exit(main())
