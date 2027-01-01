#!/usr/bin/env python3
"""Count the figures of the updates page and write them to one file.

The landing page and the coverage guide show how much Constanto holds and how fast it
grows (docs/landing-page.md §7). Every number on them comes from
`src/lawc/api/landing/coverage_figures.json`, and this script writes that file:

- **From git, per day:** the metadata fields, the checks, the automated tests, the updates
  shipped, and the day each portal was switched on. A day is an Amsterdam day, and its
  figure is what main held at the end of it.
- **From Prometheus:** the documents of each source per day, and the texts and the kinds of
  document today. Withdrawn documents are not counted, so a total can go down.

Usage, from a checkout with its full history:

    uv run python scripts/coverage_figures.py --prometheus http://HOST:9090
    uv run python scripts/coverage_figures.py --check

The first counts the days since the last recorded one and today, and leaves the earlier
days as they are. The second counts every day again from git, writes nothing, and exits 1
when the file says something else.
"""

from __future__ import annotations

import argparse
import ast
import io
import json
import re
import subprocess
import sys
import tarfile
import tomllib
import urllib.parse
import urllib.request
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Final
from zoneinfo import ZoneInfo

ROOT: Final = Path(__file__).resolve().parents[1]
FIGURES: Final = ROOT / "src" / "lawc" / "api" / "landing" / "coverage_figures.json"
ZONE: Final = ZoneInfo("Europe/Amsterdam")
COUNTED_PATHS: Final = ("src/lawc", "tests", "web")

# The classes that describe a law in an answer: the law, its versions and its articles.
DESCRIBING: Final = frozenset(
    {
        "Work",
        "Version",
        "Provenance",
        "Licence",
        "Identifier",
        "Provision",
        "UnappliedEffect",
        "MissingVersion",
    }
)
SOURCE_TOML: Final = re.compile(r"src/lawc/collectors/([a-z]\w*)/source\.toml")
PYTHON_TEST: Final = re.compile(r"^\s*(?:async )?def test_", re.MULTILINE)
WEB_TEST: Final = re.compile(r"^\s*(?:it|test)(?:\.each\([^)]*\))?\(", re.MULTILINE)
MERGED: Final = re.compile(r"\(#\d+\)$", re.MULTILINE)


@dataclass(frozen=True, slots=True)
class CodeCounts:
    """What one state of the repository holds."""

    fields: int
    checks: int
    tests: int
    enabled: frozenset[str]
    """The sources whose daily runs publish: not those that only keep copies."""


def count_code(files: Mapping[str, str]) -> CodeCounts:
    """The counts for a tree, given as its text files by path."""
    fields = checks = tests = 0
    enabled = set()
    for path, text in files.items():
        if path.startswith("tests/") and path.endswith(".py"):
            tests += len(PYTHON_TEST.findall(text))
        elif path.startswith("web/") and path.endswith((".spec.ts", ".test.ts")):
            tests += len(WEB_TEST.findall(text))
        elif path.startswith("src/lawc/api/") and path.endswith(".py"):
            fields += sum(
                isinstance(statement, ast.AnnAssign)
                for node in ast.parse(text).body
                if isinstance(node, ast.ClassDef) and node.name in DESCRIBING and node.bases
                for statement in node.body
            )
        elif path == "src/lawc/health/checks.py":
            checks = sum(
                isinstance(statement, ast.Assign)
                for node in ast.parse(text).body
                if isinstance(node, ast.ClassDef) and node.name == "Check"
                for statement in node.body
            )
        elif match := SOURCE_TOML.fullmatch(path):
            config = tomllib.loads(text)
            if config.get("enabled") and not config.get("collect_only"):
                enabled.add(match.group(1))
    return CodeCounts(fields, checks, tests, frozenset(enabled))


def _git(*args: str) -> bytes:
    return subprocess.run(  # noqa: S603  (fixed git subcommands; the ref comes from the caller)
        ["git", *args],  # noqa: S607  (git from PATH, as every developer has it)
        check=True,
        capture_output=True,
        cwd=ROOT,
    ).stdout


def _files_at(commit: str) -> dict[str, str]:
    """The counted text files of `commit`, read in one pass."""
    top = _git("ls-tree", "--name-only", commit, *COUNTED_PATHS).decode().split()
    if not top:
        return {}
    with tarfile.open(fileobj=io.BytesIO(_git("archive", commit, *top))) as archive:
        return {
            member.name: handle.read().decode("utf-8")
            for member in archive
            if member.name.endswith((".py", ".ts", ".toml"))
            and (handle := archive.extractfile(member)) is not None
        }


def _end_of(day: date) -> datetime:
    return datetime.combine(day + timedelta(days=1), time(), ZONE)


def count_git(day: date, ref: str) -> tuple[CodeCounts, int]:
    """What `ref` held at the end of `day`, and the updates merged into it by then."""
    commit = (
        _git("rev-list", "-1", "--first-parent", f"--before={_end_of(day).isoformat()}", ref)
        .decode()
        .strip()
    )
    if not commit:
        msg = f"{ref} has no commit by the end of {day}: is this a shallow checkout?"
        raise SystemExit(msg)
    subjects = _git("log", "--first-parent", "--format=%s", commit).decode()
    return count_code(_files_at(commit)), len(MERGED.findall(subjects))


def _by_source(prometheus: str, query: str, at: datetime) -> dict[str, int]:
    """One Prometheus query at one moment: a whole number per `source`."""
    parameters = urllib.parse.urlencode({"query": query, "time": at.timestamp()})
    url = f"{prometheus.rstrip('/')}/api/v1/query?{parameters}"
    with urllib.request.urlopen(url, timeout=20) as response:  # noqa: S310  (the caller's own host)
        answer = json.load(response)
    found = {r["metric"]["source"]: int(r["value"][1]) for r in answer["data"]["result"]}
    if not found:
        msg = f"Prometheus has no value at {at.isoformat()} for: {query}"
        raise SystemExit(msg)
    return dict(sorted(found.items()))


def _days(first: date, last: date) -> Iterator[date]:
    while first <= last:
        yield first
        first += timedelta(days=1)


def update(figures: dict[str, Any], *, prometheus: str, ref: str, now: datetime) -> None:
    """Count from the last recorded day up to `now`. That day was counted before it ended,
    so it is counted again."""
    rows: dict[str, dict[str, Any]] = {row["day"]: row for row in figures["days"]}
    for day in _days(date.fromisoformat(max(rows)), now.date()):
        code, updates = count_git(day, ref)
        at = min(_end_of(day), now)
        rows[day.isoformat()] = {
            "day": day.isoformat(),
            "documents": _by_source(prometheus, "sum by (source) (lawc_source_documents)", at),
            "fields": code.fields,
            "checks": code.checks,
            "tests": code.tests,
            "updates": updates,
        }
        for key in sorted(code.enabled - figures["live"].keys()):
            figures["live"][key] = day.isoformat()
    figures["counted_at"] = now.isoformat(timespec="minutes")
    figures["texts"] = _by_source(prometheus, "sum by (source) (lawc_source_texts)", now)
    figures["kinds"] = _by_source(prometheus, "count by (source) (lawc_source_documents > 0)", now)
    figures["days"] = [rows[day] for day in sorted(rows)]


def differences(figures: Mapping[str, Any], ref: str) -> list[str]:
    """Where the file and git disagree: one line for each. The last day was counted before
    it ended, so only the days before it are compared."""
    found: list[str] = []
    live: dict[str, str] = {}
    for row in figures["days"][:-1]:
        code, updates = count_git(date.fromisoformat(row["day"]), ref)
        for key in code.enabled:
            live.setdefault(key, row["day"])
        counted = {
            "fields": code.fields,
            "checks": code.checks,
            "tests": code.tests,
            "updates": updates,
        }
        found += [
            f"{row['day']}: {name} is {row[name]} in the file and {value} in git"
            for name, value in counted.items()
            if row[name] != value
        ]
    last = figures["days"][-1]["day"]
    recorded = {key: day for key, day in figures["live"].items() if day < last}
    if live != recorded:
        found.append(f"portals went live on {recorded} in the file and on {live} in git")
    return found


def dump(figures: Mapping[str, Any]) -> str:
    """The file's text: one line per day, so a count shows as one changed line."""
    head = {name: value for name, value in figures.items() if name != "days"}
    lines = [f"  {json.dumps(name)}: {json.dumps(value)}," for name, value in head.items()]
    days = ",\n".join(f"    {json.dumps(row)}" for row in figures["days"])
    return "\n".join(["{", *lines, '  "days": [', days, "  ]", "}", ""])


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Count the updates page's figures.")
    what = parser.add_mutually_exclusive_group(required=True)
    what.add_argument("--prometheus", metavar="URL", help="count the new days and today")
    what.add_argument("--check", action="store_true", help="compare the file with git")
    parser.add_argument("--ref", default="origin/main", help="the branch to count")
    args = parser.parse_args(argv)
    figures: dict[str, Any] = json.loads(FIGURES.read_text(encoding="utf-8"))
    if args.check:
        problems = differences(figures, args.ref)
        print("\n".join(problems) or f"OK: {len(figures['days']) - 1} days agree with git")
        return 1 if problems else 0
    update(figures, prometheus=args.prometheus, ref=args.ref, now=datetime.now(ZONE))
    FIGURES.write_text(dump(figures), encoding="utf-8")
    last = figures["days"][-1]
    print(f"{FIGURES.relative_to(ROOT)}: {sum(last['documents'].values()):,} documents")
    return 0


if __name__ == "__main__":
    sys.exit(main())
