#!/usr/bin/env python3
"""Gate: every living document carries a status stamp that is parseable and not due.

A living document describes current truth and misleads when stale, so it opens
with a status stamp as the first paragraph under its title:

    **Status:** active. **Last updated:** 2026-12-14. **Last verified:** 2026-12-14
    ([evidence](link)). **Covers:** `src/lawc/db/**`. **Supersedes:** none.

`Covers` is optional. `Last verified` is a date followed by a link to its
evidence, or `not yet — <reason>` before the first verification.

Point-in-time documents are exempt by path, never by judgement: anything under
an `adr/`, `rfc/` or `archive/` directory of a scanned tree. `journal/` is not
scanned at all.

Due means changed, not old. A doc that declares `Covers` paths is due when git
shows a commit touching them on a day after `Last verified` (or after `Last
updated`, for a `not yet` stamp). A doc in an untouched repository stays green
however old its stamp is. Wall-clock time applies only where git cannot see
the drift: runtime claims (`Covers: runtime:<name>`) and docs that declare no
`Covers` fall due `LONG_CLOCK_DAYS` after their verification. A `not yet`
stamp expires `NOT_YET_MAX_DAYS` after `Last updated`.

Findings, each mechanically fixable:

  S1   no stamp: the first paragraph under the H1 is not a `**Status:**` line, or no H1
  S2   a required field is missing (Status, Last updated, Last verified, Supersedes)
  S3   a date does not parse, or is not on the calendar
  S4   a date lies in the future
  S5   a dated `Last verified` cites no evidence link
  S6   `not yet` gives no reason
  S7   `not yet` has outlived its window
  S8   a covered path changed after the stamp's date
  S9   a dated verification covers a path that matches no tracked file
  S10  runtime claims, or an undeclared doc, past the long clock
  S11  the stamp paragraph exceeds the character budget

Errors exit 2 and never pass: a scanned directory that does not exist, a scan
that finds no living docs, a shallow clone, or `Covers` outside a git repository.

Usage:
    python3 scripts/check_doc_stamps.py [--root DIR] [--docs DIR ...] [--today YYYY-MM-DD]

Exit status: 0 if every living doc passes, 1 if any is red, 2 on an error.
Stdlib only.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

STAMP_BUDGET = 600
NOT_YET_MAX_DAYS = 90
LONG_CLOCK_DAYS = 365
POINT_IN_TIME_DIRS = frozenset({"adr", "rfc", "archive"})
REQUIRED = ("Status", "Last updated", "Last verified", "Supersedes")
FIELDS = (*REQUIRED, "Covers")

_FIELD = re.compile(
    r"\*\*("
    + "|".join(map(re.escape, FIELDS))
    + r"):\*\*\s*(.*?)\s*(?=\*\*(?:"
    + "|".join(map(re.escape, FIELDS))
    + r"):\*\*|\Z)",
    re.DOTALL,
)
_DATE = re.compile(r"^(\d{4}-\d{2}-\d{2})(?![\d-])")
# "not yet", then an em dash, en dash, hyphen or colon, then the reason.
_NOT_YET = re.compile(r"^not yet\b\s*(?:[\u2014\u2013:-]+\s*)?(.*)$", re.DOTALL | re.IGNORECASE)
_LINK = re.compile(r"\[[^\]]+\]\([^)\s]+\)")


class GateError(Exception):
    """The gate cannot give a verdict. Exits 2, never 0."""


@dataclass(frozen=True)
class Finding:
    path: str
    code: str
    message: str

    def __str__(self) -> str:
        return f"{self.path}: {self.code} {self.message}"


@dataclass(frozen=True)
class Stamp:
    paragraph: str
    fields: dict[str, str]


# --- parsing ------------------------------------------------------------------ #


def _stamp(text: str) -> Stamp | None:
    """The first paragraph under the H1, if it is a stamp."""
    lines = text.splitlines()
    try:
        title = next(i for i, line in enumerate(lines) if line.startswith("# "))
    except StopIteration:
        return None
    rest = iter(lines[title + 1 :])
    first = next((line for line in rest if line.strip()), "")
    if not first.startswith("**Status:**"):
        return None
    paragraph = [first]
    for line in rest:
        if not line.strip():
            break
        paragraph.append(line)
    joined = "\n".join(paragraph)
    flat = " ".join(line.strip() for line in paragraph)
    fields = {m.group(1): m.group(2).rstrip(".").strip() for m in _FIELD.finditer(flat)}
    return Stamp(joined, fields)


def _parse_date(value: str) -> date | None:
    m = _DATE.match(value)
    if not m:
        return None
    try:
        return date.fromisoformat(m.group(1))
    except ValueError:
        return None


def _covers(value: str | None) -> tuple[list[str], list[str]]:
    """Split a Covers value into (path globs, runtime names)."""
    if not value:
        return [], []
    entries = [e.strip().strip("`").strip() for e in value.split(",")]
    entries = [e for e in entries if e]
    runtime = [e for e in entries if e.startswith("runtime:")]
    return [e for e in entries if not e.startswith("runtime:")], runtime


# --- git ---------------------------------------------------------------------- #


class _Git:
    def __init__(self, root: Path) -> None:
        self.root = root
        self._checked = False

    def _run(self, *args: str) -> subprocess.CompletedProcess[str]:
        # The arguments are fixed strings and paths from the repository's own docs.
        return subprocess.run(  # noqa: S603
            ["git", "-C", str(self.root), *args],  # noqa: S607
            capture_output=True,
            text=True,
            check=False,
        )

    def _ensure(self) -> None:
        if self._checked:
            return
        inside = self._run("rev-parse", "--is-inside-work-tree")
        if inside.returncode != 0 or inside.stdout.strip() != "true":
            raise GateError(f"{self.root} is not inside a git work tree, and a doc declares Covers")
        shallow = self._run("rev-parse", "--is-shallow-repository")
        if shallow.stdout.strip() == "true":
            raise GateError(
                "the clone is shallow, so git log cannot see changes to covered paths; "
                "check out with fetch-depth: 0"
            )
        self._checked = True

    def _has_history(self) -> bool:
        return self._run("rev-parse", "--verify", "-q", "HEAD").returncode == 0

    @staticmethod
    def _spec(pattern: str) -> str:
        return f":(glob){pattern}"

    def changed_after(self, day: date, patterns: Sequence[str]) -> list[str]:
        """Short shas of commits touching `patterns` on a day after `day`."""
        self._ensure()
        if not self._has_history():
            return []
        # --since is a coarse prefilter (git reads a bare date at the current time of
        # day); the committer-date comparison below is the exact test.
        since = (day - timedelta(days=1)).isoformat()
        result = self._run(
            "log",
            f"--since={since}",
            "--format=%h %cs",
            "--",
            *map(self._spec, patterns),
        )
        if result.returncode != 0:
            raise GateError(f"git log failed: {result.stderr.strip()}")
        shas = []
        for line in result.stdout.splitlines():
            sha, _, committed = line.partition(" ")
            if committed > day.isoformat():
                shas.append(sha)
        return shas

    def matches_nothing(self, pattern: str) -> bool:
        self._ensure()
        result = self._run("ls-files", "--", self._spec(pattern))
        return result.returncode != 0 or not result.stdout.strip()


# --- the check ---------------------------------------------------------------- #


def _living_docs(root: Path, doc_dirs: Sequence[str]) -> Iterator[tuple[Path, str]]:
    for doc_dir in doc_dirs:
        base = root / doc_dir
        if not base.is_dir():
            raise GateError(f"{doc_dir} does not exist under {root}")
        for path in sorted(base.rglob("*.md")):
            parts = path.relative_to(base).parts[:-1]
            if POINT_IN_TIME_DIRS.intersection(parts):
                continue
            yield path, path.relative_to(root).as_posix()


def _stale(
    git: _Git, day: date, paths: Sequence[str], red: Callable[[str, str], Finding]
) -> list[Finding]:
    """S8: a covered path changed on a day after `day`."""
    if not paths or not (shas := git.changed_after(day, paths)):
        return []
    return [red("S8", f"covered paths changed after {day} ({', '.join(shas[:5])}); re-verify")]


def _check_doc(text: str, rel: str, today: date, git: _Git) -> list[Finding]:
    def red(code: str, message: str) -> Finding:
        return Finding(rel, code, message)

    stamp = _stamp(text)
    if stamp is None:
        return [red("S1", "has no status stamp as the first paragraph under its H1 title")]

    findings: list[Finding] = []
    if len(stamp.paragraph) > STAMP_BUDGET:
        findings.append(
            red(
                "S11",
                f"stamp is {len(stamp.paragraph)} characters, over the {STAMP_BUDGET} budget; "
                "move the narrative to the journal or a verification doc and link it",
            )
        )
    missing = [f for f in REQUIRED if not stamp.fields.get(f)]
    if missing:
        findings.append(red("S2", f"stamp is missing {', '.join(missing)}"))
        return findings

    updated_raw = stamp.fields["Last updated"]
    updated = _parse_date(updated_raw)
    if updated is None:
        findings.append(red("S3", f"Last updated {updated_raw!r} is not a YYYY-MM-DD date"))
    elif updated > today:
        findings.append(red("S4", f"Last updated {updated} is in the future"))

    verified_raw = stamp.fields["Last verified"]
    paths, runtime = _covers(stamp.fields.get("Covers"))
    not_yet = _NOT_YET.match(verified_raw)

    if not_yet:
        if not not_yet.group(1).strip():
            findings.append(
                red("S6", "Last verified is 'not yet' with no reason; write 'not yet — <reason>'")
            )
        if updated is not None and updated <= today:
            age = (today - updated).days
            if age > NOT_YET_MAX_DAYS:
                findings.append(
                    red(
                        "S7",
                        f"'not yet' has stood {age} days since Last updated {updated}, "
                        f"over {NOT_YET_MAX_DAYS}; verify the doc against what it describes",
                    )
                )
            findings += _stale(git, updated, paths, red)
        return findings

    verified = _parse_date(verified_raw)
    if verified is None:
        findings.append(
            red(
                "S3",
                f"Last verified {verified_raw!r} is neither a YYYY-MM-DD date "
                "nor 'not yet — <reason>'",
            )
        )
        return findings
    if verified > today:
        findings.append(red("S4", f"Last verified {verified} is in the future"))
        return findings
    if not _LINK.search(verified_raw):
        findings.append(
            red(
                "S5",
                "Last verified cites no evidence; "
                "add one [link](...) to the run, command or section",
            )
        )

    for pattern in paths:
        if git.matches_nothing(pattern):
            findings.append(
                red(
                    "S9",
                    f"Covers {pattern!r} matches no tracked file, so the gate cannot see it change",
                )
            )
    findings += _stale(git, verified, paths, red)
    if runtime or not paths:
        age = (today - verified).days
        if age > LONG_CLOCK_DAYS:
            why = f"runtime claims ({', '.join(runtime)})" if runtime else "no Covers paths"
            findings.append(
                red(
                    "S10",
                    f"verified {age} days ago with {why}; "
                    f"over the {LONG_CLOCK_DAYS}-day clock, re-verify",
                )
            )
    return findings


def check(
    root: Path, doc_dirs: Sequence[str] = ("docs",), today: date | None = None
) -> list[Finding]:
    """Return the findings for every living doc under `doc_dirs`, relative to `root`."""
    today = today or date.today()
    git = _Git(root)
    findings: list[Finding] = []
    scanned = 0
    for path, rel in _living_docs(root, doc_dirs):
        scanned += 1
        findings += _check_doc(path.read_text(encoding="utf-8"), rel, today, git)
    if scanned == 0:
        raise GateError(
            f"no living docs under {', '.join(doc_dirs)}: a scan that sees nothing proves nothing"
        )
    return findings


def main(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--root", default=".", help="repository root (default: .)")
    parser.add_argument(
        "--docs",
        action="append",
        help="directory of living docs, relative to the root (default: docs)",
    )
    parser.add_argument("--today", help="the date to judge against, YYYY-MM-DD (default: today)")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return 2 if exc.code else 0
    try:
        today = date.fromisoformat(args.today) if args.today else date.today()
    except ValueError:
        print(f"--today {args.today!r} is not a YYYY-MM-DD date", file=sys.stderr)
        return 2
    try:
        findings = check(Path(args.root), args.docs or ["docs"], today)
    except GateError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    for finding in findings:
        print(finding)
    if findings:
        docs = len({f.path for f in findings})
        print(f"\nFAIL: {len(findings)} finding(s) in {docs} living doc(s)")
        return 1
    print("OK: every living doc carries a current status stamp")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
