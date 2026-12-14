"""Tests for scripts/check_doc_stamps.py, the living-document status-stamp gate.

One test per hole the gate exists to close, plus the pins that must stay green.
The pin that carries the design is `test_untouched_repo_keeps_an_old_stamp_green`:
a calendar-based gate fails it, a change-driven gate passes it.

Tests that need history build a throwaway git repository in `tmp_path` with
fixed commit dates, so they never depend on the real repository's history.
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
from datetime import date
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "check_doc_stamps.py"
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "stamps"
TODAY = date(2026, 12, 14)


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_doc_stamps", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["check_doc_stamps"] = module
    spec.loader.exec_module(module)
    return module


stamps = _load()


# --- helpers ------------------------------------------------------------------ #


def _git_env(when: str | None = None) -> dict[str, str]:
    env = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    if when is not None:
        env["GIT_AUTHOR_DATE"] = when
        env["GIT_COMMITTER_DATE"] = when
    return env


def _git(repo: Path, *args: str, when: str | None = None) -> None:
    subprocess.run(  # noqa: S603  (fixed arguments, throwaway repo)
        ["git", "-C", str(repo), *args],  # noqa: S607
        check=True,
        capture_output=True,
        env=_git_env(when),
    )


def _commit(repo: Path, rel: str, content: str, when: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    _git(repo, "add", rel)
    _git(repo, "commit", "-q", "-m", f"touch {rel}", when=when)


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    return repo


def _place(root: Path, fixture: str, as_name: str | None = None) -> Path:
    """Copy a fixture into `<root>/docs/` and return its path."""
    target = root / "docs" / (as_name or fixture)
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(FIXTURES / fixture, target)
    return target


def _codes(root: Path, today: date = TODAY) -> set[str]:
    return {f.code for f in stamps.check(root, ("docs",), today)}


# --- green: the shapes the real docs use --------------------------------------- #


def test_not_yet_within_its_window_is_green(tmp_path: Path) -> None:
    _place(tmp_path, "good-not-yet.md")
    assert _codes(tmp_path) == set()


def test_body_prose_after_a_blank_line_is_not_charged_to_the_stamp(tmp_path: Path) -> None:
    _place(tmp_path, "long-body.md")
    assert _codes(tmp_path) == set()


def test_point_in_time_paths_are_excluded(tmp_path: Path) -> None:
    _place(tmp_path, "good-not-yet.md")
    for sub in ("adr", "rfc", "archive"):
        _place(tmp_path, "no-stamp.md", f"{sub}/0001-a-record.md")
    assert _codes(tmp_path) == set()


def test_undeclared_doc_inside_the_long_clock_is_green(tmp_path: Path) -> None:
    _place(tmp_path, "undeclared-recent.md")
    assert _codes(tmp_path) == set()


# --- red: one test per hole ---------------------------------------------------- #


def test_living_doc_without_a_stamp_is_red(tmp_path: Path) -> None:
    _place(tmp_path, "no-stamp.md")
    assert _codes(tmp_path) == {"S1"}


def test_doc_without_a_title_is_red(tmp_path: Path) -> None:
    _place(tmp_path, "no-title.md")
    assert _codes(tmp_path) == {"S1"}


def test_stamp_missing_a_field_is_red(tmp_path: Path) -> None:
    _place(tmp_path, "missing-supersedes.md")
    assert _codes(tmp_path) == {"S2"}


def test_unparseable_last_updated_is_red(tmp_path: Path) -> None:
    _place(tmp_path, "banana-updated.md")
    assert "S3" in _codes(tmp_path)


def test_unparseable_last_verified_is_red(tmp_path: Path) -> None:
    _place(tmp_path, "banana-verified.md")
    assert _codes(tmp_path) == {"S3"}


def test_date_not_on_the_calendar_is_red(tmp_path: Path) -> None:
    _place(tmp_path, "impossible-date.md")
    assert "S3" in _codes(tmp_path)


def test_date_in_the_future_is_red(tmp_path: Path) -> None:
    _place(tmp_path, "future-date.md")
    assert _codes(tmp_path) == {"S4"}


def test_dated_verification_without_evidence_is_red(tmp_path: Path) -> None:
    _place(tmp_path, "no-evidence.md")
    assert _codes(tmp_path) == {"S5"}


def test_not_yet_without_a_reason_is_red(tmp_path: Path) -> None:
    _place(tmp_path, "not-yet-no-reason.md")
    assert _codes(tmp_path) == {"S6"}


def test_not_yet_past_its_window_is_red(tmp_path: Path) -> None:
    _place(tmp_path, "not-yet-expired.md")
    assert _codes(tmp_path) == {"S7"}


def test_undeclared_doc_past_the_long_clock_is_red(tmp_path: Path) -> None:
    _place(tmp_path, "undeclared-old.md")
    assert _codes(tmp_path) == {"S10"}


def test_runtime_claims_past_the_long_clock_are_red(tmp_path: Path) -> None:
    _place(tmp_path, "runtime-old.md")
    assert _codes(tmp_path) == {"S10"}


def test_stamp_soft_wrapped_past_the_budget_is_red(tmp_path: Path) -> None:
    doc = _place(tmp_path, "oversize-wrapped.md")
    longest_line = max(len(line) for line in doc.read_text(encoding="utf-8").splitlines())
    assert longest_line < stamps.STAMP_BUDGET  # each line alone fits: only the paragraph overflows
    assert _codes(tmp_path) == {"S11"}


# --- change-driven staleness (needs git history) -------------------------------- #


def test_untouched_repo_keeps_an_old_stamp_green(tmp_path: Path) -> None:
    """The pin: verified in 2020, nothing it covers changed since, still green in 2026."""
    repo = _repo(tmp_path)
    _commit(repo, "src/app.py", "x = 1\n", "2020-01-01T12:00:00+00:00")
    _place(repo, "good-verified-covers.md")
    _commit(
        repo,
        "docs/good-verified-covers.md",
        (FIXTURES / "good-verified-covers.md").read_text(),
        "2020-01-02T12:00:00+00:00",
    )
    assert _codes(repo) == set()


def test_change_to_a_covered_path_after_verification_is_red(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _commit(repo, "src/app.py", "x = 1\n", "2020-01-01T12:00:00+00:00")
    _place(repo, "good-verified-covers.md")
    _commit(repo, "src/app.py", "x = 2\n", "2026-12-10T12:00:00+00:00")
    assert _codes(repo) == {"S8"}


def test_change_on_the_verification_day_is_covered_by_it(tmp_path: Path) -> None:
    """Re-stamping today must clear a change made today, or the doc can never go green."""
    repo = _repo(tmp_path)
    _commit(repo, "src/app.py", "x = 1\n", "2020-01-01T12:00:00+00:00")
    _commit(repo, "src/app.py", "x = 2\n", "2020-01-02T23:30:00+00:00")
    _place(repo, "good-verified-covers.md")
    assert _codes(repo) == set()


def test_change_outside_the_covered_paths_is_ignored(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _commit(repo, "src/app.py", "x = 1\n", "2020-01-01T12:00:00+00:00")
    _commit(repo, "tests/test_app.py", "y = 1\n", "2026-12-10T12:00:00+00:00")
    _place(repo, "good-verified-covers.md")
    assert _codes(repo) == set()


def test_not_yet_doc_is_due_once_its_covered_paths_change(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _place(repo, "good-not-yet-covers.md")
    assert _codes(repo) == set()  # nothing built yet: green
    _commit(repo, "src/app.py", "x = 1\n", "2026-11-20T12:00:00+00:00")
    assert _codes(repo) == {"S8"}


def test_covers_matching_no_file_is_red_for_a_dated_verification(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _commit(repo, "src/app.py", "x = 1\n", "2026-11-01T12:00:00+00:00")
    _place(repo, "covers-nothing.md")
    assert _codes(repo) == {"S9"}


def test_shallow_clone_is_an_error_not_a_pass(tmp_path: Path) -> None:
    origin = _repo(tmp_path)
    _commit(origin, "src/app.py", "x = 1\n", "2020-01-01T12:00:00+00:00")
    _commit(origin, "src/app.py", "x = 2\n", "2026-12-10T12:00:00+00:00")
    clone = tmp_path / "clone"
    subprocess.run(  # noqa: S603  (fixed arguments, throwaway repo)
        ["git", "clone", "-q", "--depth", "1", f"file://{origin}", str(clone)],  # noqa: S607
        check=True,
        capture_output=True,
        env=_git_env(),
    )
    _place(clone, "good-verified-covers.md")
    with pytest.raises(stamps.GateError, match="shallow"):
        stamps.check(clone, ("docs",), TODAY)


def test_covers_outside_a_git_repository_is_an_error(tmp_path: Path) -> None:
    _place(tmp_path, "good-verified-covers.md")
    with pytest.raises(stamps.GateError, match="git"):
        stamps.check(tmp_path, ("docs",), TODAY)


def test_scanning_a_missing_directory_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(stamps.GateError, match="does not exist"):
        stamps.check(tmp_path, ("docs",), TODAY)


def test_scanning_no_living_docs_is_an_error(tmp_path: Path) -> None:
    """A scanner that matches nothing passes loudest when it is blind."""
    _place(tmp_path, "no-stamp.md", "adr/0001-a-record.md")
    with pytest.raises(stamps.GateError, match="no living docs"):
        stamps.check(tmp_path, ("docs",), TODAY)


# --- the command line, as CI calls it ------------------------------------------- #


def _cli(*args: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603  (runs the gate under test)
        [sys.executable, str(SCRIPT), *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        env=_git_env(),
    )


def test_cli_exits_0_on_green(tmp_path: Path) -> None:
    _place(tmp_path, "good-not-yet.md")
    result = _cli("--today", TODAY.isoformat(), cwd=tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr


def test_cli_exits_1_and_names_the_doc_on_red(tmp_path: Path) -> None:
    _place(tmp_path, "no-stamp.md")
    result = _cli("--today", TODAY.isoformat(), cwd=tmp_path)
    assert result.returncode == 1
    assert "docs/no-stamp.md: S1" in result.stdout


def test_cli_exits_2_on_bad_usage(tmp_path: Path) -> None:
    result = _cli("--today", "banana", cwd=tmp_path)
    assert result.returncode == 2


def test_cli_known_bad_ci_fixture_is_red() -> None:
    """The exact invocation docs.yml runs to prove the gate goes red."""
    result = _cli("--docs", "tests/scripts/fixtures/stamps/docs-no-stamp", cwd=REPO_ROOT)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "docs-no-stamp/living.md: S1" in result.stdout
    assert "adr/0001-example.md" not in result.stdout
