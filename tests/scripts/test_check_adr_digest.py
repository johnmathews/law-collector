"""Tests for scripts/check_adr_digest.py, the gate that keeps docs/adr/in-force.md whole.

The cases are the self-test cases of the engineering-team skill's portable checker,
carried over one for one, plus D5 (two ADR files sharing a number). Each failure
code has a case that raises it, and the cases that must stay green are pinned too,
because a gate tested on one happy path passes loudest when it is blind.
"""

from __future__ import annotations

import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "check_adr_digest.py"
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "adr_digest"
GOOD = (FIXTURES / "good-in-force.md").read_text(encoding="utf-8")
FOUR = ["0001", "0002", "0003", "0004"]


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_adr_digest", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["check_adr_digest"] = module
    spec.loader.exec_module(module)
    return module


digest = _load()

# name -> (ADR file names on disk, digest text or None, expected code or None for green)
CASES: dict[str, tuple[list[str], str | None, str | None]] = {
    "good": (FOUR, GOOD, None),
    "good_no_log_needs_no_digest": ([], None, None),
    "good_year_is_not_an_adr": (FOUR, GOOD.replace("2026-12-02", "in 2026"), None),
    "d1_log_without_digest": (["0001"], None, "D1"),
    "d2_new_adr_unaccounted": ([*FOUR, "0005"], GOOD, "D2"),
    "d2_prose_mention_is_not_accounting": (
        [*FOUR, "0005"],
        GOOD + "\nSee 0005 for the next step.\n",
        "D2",
    ),
    "d3_two_statuses": (
        FOUR,
        GOOD.replace("- **Superseded:** 0002", "- **Superseded:** 0002, 0003"),
        "D3",
    ),
    "d3_twice_on_one_line": (FOUR, GOOD.replace("0001, 0003", "0001, 0003, 0001"), "D3"),
    "d4_dead_citation_in_prose": (
        FOUR,
        GOOD.replace("(0001, 0003)", "(0001, 0003, 0009)"),
        "D4",
    ),
    "d4_dead_adr_prefixed_citation": (FOUR, GOOD + "\nSee ADR-0007.\n", "D4"),
    "d5_two_files_share_a_number": ([*FOUR, "0004-b"], GOOD, "D5"),
}


def _tree(root: Path, numbers: list[str], text: str | None) -> None:
    adr = root / "docs" / "adr"
    adr.mkdir(parents=True)
    for n in numbers:
        number, _, suffix = n.partition("-")
        (adr / f"{number}-a-decision{suffix}.md").write_text("# ADR\n", encoding="utf-8")
    if text is not None:
        (adr / "in-force.md").write_text(text, encoding="utf-8")


@pytest.mark.parametrize("name", list(CASES))
def test_case(name: str, tmp_path: Path) -> None:
    numbers, text, expected = CASES[name]
    _tree(tmp_path, numbers, text)
    codes = {f.split()[0] for f in digest.check(tmp_path)}
    if expected is None:
        assert codes == set()
    else:
        assert expected in codes


def test_the_real_digest_accounts_for_the_real_log() -> None:
    assert digest.check(REPO_ROOT) == []


def test_dropping_one_number_from_a_copy_of_the_real_digest_goes_red(tmp_path: Path) -> None:
    """Proven on the project's own digest, as the gate's spec asks."""
    shutil.copytree(REPO_ROOT / "docs" / "adr", tmp_path / "docs" / "adr")
    in_force = tmp_path / "docs" / "adr" / "in-force.md"
    text = in_force.read_text(encoding="utf-8")
    line = next(ln for ln in text.splitlines() if ln.startswith("- **In force:** "))
    first = line.removeprefix("- **In force:** ").split(",")[0].strip()
    rest = ", ".join(n.strip() for n in line.removeprefix("- **In force:** ").split(",")[1:])
    in_force.write_text(text.replace(line, f"- **In force:** {rest}"), encoding="utf-8")
    failures = digest.check(tmp_path)
    assert any(f.startswith(f"D2 ADR-{first} ") for f in failures), failures


def _cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603  (runs the gate under test)
        [sys.executable, str(SCRIPT), *args],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )


def test_cli_known_bad_ci_fixture_is_red() -> None:
    """The exact invocation docs.yml runs to prove the gate goes red."""
    result = _cli("tests/scripts/fixtures/adr_digest/bad")
    assert result.returncode == 1, result.stdout + result.stderr
    assert "D2 ADR-0002" in result.stdout


def test_cli_exits_0_on_the_real_tree() -> None:
    result = _cli()
    assert result.returncode == 0, result.stdout + result.stderr


def test_cli_exits_2_on_bad_usage() -> None:
    assert _cli("a", "b").returncode == 2


def test_cli_selftest_passes() -> None:
    result = _cli("--selftest")
    assert result.returncode == 0, result.stdout
