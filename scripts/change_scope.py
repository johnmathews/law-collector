#!/usr/bin/env python3
"""Say whether a change touches code or only documentation.

CI (`.github/workflows/ci.yml`, job `changes`) and `make check` both ask this script,
so they agree on what a docs-only change is. A docs-only change skips lint, types, tests
and the Docker build; the docs gates (`.github/workflows/docs.yml`) still run on it.

A path is documentation when it is:

- under `docs/` or `journal/`
- a Markdown file at the repository root (`README.md`, `CLAUDE.md`)
- `lychee.toml`, the link checker's config

Anything else is code, and so is an empty change: when in doubt, run everything.

Usage:

    python3 scripts/change_scope.py --base REF [--head REF]   # committed changes only
    python3 scripts/change_scope.py --base REF --worktree     # plus uncommitted and untracked

It prints `docs` or `code`. It runs on the runner's own Python (3.12 on ubuntu-latest),
so it uses the standard library only.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from collections.abc import Iterable, Sequence

DOCS = "docs"
CODE = "code"

_DOC_DIRS = ("docs/", "journal/")
_DOC_FILES = frozenset({"lychee.toml"})


def is_doc(path: str) -> bool:
    """True when `path` (relative to the repository root, `/`-separated) is documentation."""
    if path.startswith(_DOC_DIRS) or path in _DOC_FILES:
        return True
    return "/" not in path and path.endswith(".md")


def classify(paths: Iterable[str]) -> str:
    """`docs` when every path is documentation and there is at least one; else `code`."""
    changed = [p for p in paths if p]
    if changed and all(is_doc(p) for p in changed):
        return DOCS
    return CODE


def _git(*args: str) -> list[str]:
    out = subprocess.run(  # noqa: S603  (fixed git subcommands; refs come from the caller)
        ["git", *args],  # noqa: S607  (git from PATH, as every developer and runner has it)
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return [line for line in out.splitlines() if line]


def changed_paths(base: str, head: str, *, worktree: bool) -> list[str]:
    """The paths that differ from the merge base of `base` and `head`.

    With `worktree`, the comparison is against the working tree instead of `head`, and
    untracked files count too.
    """
    merge_base = _git("merge-base", base, head)[0]
    if worktree:
        paths = _git("diff", "--name-only", merge_base)
        paths += _git("ls-files", "--others", "--exclude-standard")
    else:
        paths = _git("diff", "--name-only", merge_base, head)
    return paths


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base", required=True, help="what the change is compared with")
    parser.add_argument("--head", default="HEAD", help="the change's last commit")
    parser.add_argument(
        "--worktree", action="store_true", help="include uncommitted and untracked files"
    )
    args = parser.parse_args(argv)
    try:
        paths = changed_paths(args.base, args.head, worktree=args.worktree)
    except subprocess.CalledProcessError as error:
        detail = error.stderr.strip() if isinstance(error.stderr, str) else ""
        print(
            f"change_scope: git could not compare {args.base} with {args.head}: {detail}\n"
            "Fetch the base first (git fetch origin main) or pass another --base.",
            file=sys.stderr,
        )
        return 2
    print(classify(paths))
    return 0


if __name__ == "__main__":
    sys.exit(main())
