#!/usr/bin/env python3
"""Gate: the digest of decisions in force accounts for every ADR.

An ADR log is append-only, so "what is decided now?" means following
supersession chains across every file in it. The digest, `docs/adr/in-force.md`,
answers that by topic (`references/documentation-model.md` §1.3). A digest that
silently misses an ADR is worse than none, because a reader trusts it to be the
whole answer. So every ADR file must be accounted for on exactly one of the
digest's accounting lines, bullets of the form

    - **In force:** 0003, 0011
    - **In force in part:** 0016
    - **Superseded:** 0020, 0021
    - **Proposed, in force:** 0040
    - **Proposed, not in force:** 0041

This gate is the digest's freshness mechanism. A status stamp would not work:
the digest lives in `docs/adr/`, which is exempt from stamps, and a
`Covers: docs/adr/` line would mark it stale on every new ADR. Instead a new ADR
cannot merge until its number is on a line.

Hard failures, each mechanically fixable:

  D1  the log has ADRs and there is no digest
  D2  an ADR is on no accounting line
  D3  an ADR is on more than one accounting line, or twice on one
  D4  the digest cites a number with no ADR file (a dead citation)
  D5  two ADR files share a number (`0013-a.md` and `0013-b.md`)

A project with no ADR files passes with no digest: the rule costs nothing until
the first ADR. Copy this file into a project's scripts and call it from CI, or
port `check()` into the project's existing docs check. It is stdlib only.

Ported into law-collector from the engineering-team skill's
`scripts/check_adr_digest.py` on 2026-12-14. Changes from the original: D5, and
the self-test case that raises it. The pytest suite in
`tests/scripts/test_check_adr_digest.py` carries the same cases.

Numbers. ADR files are `<digits>-<slug>.md`; the log's width is the width of
those numbers (4 for `0042-...`). On an accounting line every token of that
width is read as an ADR. Elsewhere in the digest a token is read as an ADR only
if it starts with `0` or follows `ADR-`, so a year such as 2026 is never taken
for one. Once the log passes 0999, cite ADRs outside accounting lines as
`ADR-1000`.

Usage:
    python3 check_adr_digest.py [repo-root] [--adr-dir docs/adr]
    python3 check_adr_digest.py --selftest

Exit status: 0 if the digest accounts for the log, 1 if not, 2 on bad usage.
"""

from __future__ import annotations

import pathlib
import re
import sys
import tempfile

DIGEST_NAME = "in-force.md"
STATES = (
    "In force",
    "In force in part",
    "Superseded",
    "Proposed, in force",
    "Proposed, not in force",
)
_LINE = re.compile(r"^- \*\*(" + "|".join(map(re.escape, STATES)) + r"):\*\*(.*)$")
_FILE = re.compile(r"^(\d{3,5})-[^/]+\.md$")


def _files(adr_dir: pathlib.Path) -> dict[str, list[str]]:
    """ADR number -> the file names that carry it."""
    if not adr_dir.is_dir():
        return {}
    files: dict[str, list[str]] = {}
    for p in sorted(adr_dir.iterdir()):
        if p.is_file() and (m := _FILE.match(p.name)):
            files.setdefault(m.group(1), []).append(p.name)
    return files


def check(root: pathlib.Path, adr_dir: str = "docs/adr") -> list[str]:
    """Return the failures, one line each, prefixed with their code."""
    directory = root / adr_dir
    files = _files(directory)
    numbers = set(files)
    if not numbers:
        return []
    shared = [
        f"D5 ADR-{n} is the number of {len(names)} files ({', '.join(names)}); "
        "renumber all but one to the next free number"
        for n, names in sorted(files.items())
        if len(names) > 1
    ]
    digest = directory / DIGEST_NAME
    rel = f"{adr_dir}/{DIGEST_NAME}"
    if not digest.is_file():
        return [f"D1 {rel} does not exist, and the log has {len(numbers)} ADRs", *shared]

    width = max(len(n) for n in numbers)
    on_line = re.compile(rf"(?<!\w)(\d{{{width}}})(?!\w)")
    cited = re.compile(rf"(?:ADR-(\d{{{width}}})|(?<![\w-])(0\d{{{width - 1}}}))(?!\w)")

    text = digest.read_text(encoding="utf-8")
    accounted: dict[str, list[str]] = {}
    for line in text.splitlines():
        if m := _LINE.match(line):
            for n in on_line.findall(m.group(2)):
                accounted.setdefault(n, []).append(m.group(1))

    failures = [
        f"D2 ADR-{n} is on no accounting line of {rel}; add it under its topic as one of: "
        + ", ".join(STATES)
        for n in sorted(numbers - accounted.keys())
    ]
    failures += [
        f"D3 ADR-{n} is accounted for {len(s)} times ({'; '.join(s)}); one ADR, one status"
        for n, s in sorted(accounted.items())
        if len(s) > 1
    ]
    all_cited = {a or b for a, b in cited.findall(text)} | set(accounted)
    failures += [
        f"D4 {rel} cites ADR-{n}, which has no file in {adr_dir}"
        for n in sorted(all_cited - numbers)
    ]
    return failures + shared


# --- selftest ------------------------------------------------------------------- #

_GOOD = """# Decisions in force

Written 2026-12-02 against ADRs 0001 to 0004.

## 1. Data

- **One database per service.** (0001, 0003) Replaced: 0002 → 0003.

- **In force:** 0001, 0003
- **Superseded:** 0002

## 2. Deploy

- **Proposed, not in force:** 0004
"""

# name -> (ADR numbers on disk, digest text or None, expected code or None for green).
# A number written `0004-b` makes a second file carrying 0004.
_CASES: dict[str, tuple[list[str], str | None, str | None]] = {
    "good": (["0001", "0002", "0003", "0004"], _GOOD, None),
    "good_no_log_needs_no_digest": ([], None, None),
    "good_year_is_not_an_adr": (
        ["0001", "0002", "0003", "0004"],
        _GOOD.replace("2026-12-02", "in 2026"),
        None,
    ),
    "d1_log_without_digest": (["0001"], None, "D1"),
    "d2_new_adr_unaccounted": (["0001", "0002", "0003", "0004", "0005"], _GOOD, "D2"),
    "d2_prose_mention_is_not_accounting": (
        ["0001", "0002", "0003", "0004", "0005"],
        _GOOD + "\nSee 0005 for the next step.\n",
        "D2",
    ),
    "d3_two_statuses": (
        ["0001", "0002", "0003", "0004"],
        _GOOD.replace("- **Superseded:** 0002", "- **Superseded:** 0002, 0003"),
        "D3",
    ),
    "d3_twice_on_one_line": (
        ["0001", "0002", "0003", "0004"],
        _GOOD.replace("0001, 0003", "0001, 0003, 0001"),
        "D3",
    ),
    "d4_dead_citation_in_prose": (
        ["0001", "0002", "0003", "0004"],
        _GOOD.replace("(0001, 0003)", "(0001, 0003, 0009)"),
        "D4",
    ),
    "d4_dead_adr_prefixed_citation": (
        ["0001", "0002", "0003", "0004"],
        _GOOD + "\nSee ADR-0007.\n",
        "D4",
    ),
    "d5_two_files_share_a_number": (["0001", "0002", "0003", "0004", "0004-b"], _GOOD, "D5"),
}


def selftest() -> int:
    """Each failure has a case that raises it, and the cases that must stay green
    are pinned too: a gate tested on one happy path passes loudest when blind."""
    failed = 0
    for name, (numbers, digest, expected) in _CASES.items():
        with tempfile.TemporaryDirectory() as tmp:
            adr = pathlib.Path(tmp, "docs/adr")
            adr.mkdir(parents=True)
            for n in numbers:
                number, _, suffix = n.partition("-")
                (adr / f"{number}-a-decision{suffix}.md").write_text("# ADR\n", encoding="utf-8")
            if digest is not None:
                (adr / DIGEST_NAME).write_text(digest, encoding="utf-8")
            codes = {f.split()[0] for f in check(pathlib.Path(tmp))}
        if expected is None and not codes:
            print(f"ok   {name}: green")
        elif expected is not None and expected in codes:
            print(f"ok   {name}: {expected} raised")
        else:
            print(f"FAIL {name}: expected {expected or 'green'}, got {sorted(codes) or 'green'}")
            failed += 1
    print()
    if failed:
        print(f"FAIL: {failed} case(s) did not behave as specified")
        return 1
    print("OK: every case behaves as specified")
    return 0


def main(argv: list[str]) -> int:
    args = argv[1:]
    if args == ["--selftest"]:
        return selftest()
    adr_dir = "docs/adr"
    if "--adr-dir" in args:
        i = args.index("--adr-dir")
        if i + 1 >= len(args):
            print(
                "usage: check_adr_digest.py [repo-root] [--adr-dir DIR] | --selftest",
                file=sys.stderr,
            )
            return 2
        adr_dir = args[i + 1]
        del args[i : i + 2]
    if len(args) > 1:
        print(
            "usage: check_adr_digest.py [repo-root] [--adr-dir DIR] | --selftest",
            file=sys.stderr,
        )
        return 2
    root = pathlib.Path(args[0] if args else ".")
    failures = check(root, adr_dir)
    for f in failures:
        print(f)
    if failures:
        print(f"\nFAIL: {len(failures)} way(s) the digest and the ADR log disagree")
        return 1
    print("OK: the digest accounts for every ADR")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
