"""Tests for scripts/change_scope.py, which decides whether CI runs the code legs.

A wrong `docs` answer skips the tests on a code change, so the code side is pinned
hardest: anything outside the documented docs paths, and an empty change, is `code`.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "change_scope.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("change_scope", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["change_scope"] = module
    spec.loader.exec_module(module)
    return module


scope = _load()


@pytest.mark.parametrize(
    "path",
    [
        "docs/README.md",
        "docs/adr/0001-python-and-uv-toolchain.md",
        "docs/sources/diagram.png",
        "journal/261214-m1-foundations.md",
        "README.md",
        "CLAUDE.md",
        "lychee.toml",
    ],
)
def test_documentation_paths(path: str) -> None:
    assert scope.is_doc(path)


@pytest.mark.parametrize(
    "path",
    [
        "src/lawc/cli.py",
        "src/lawc/collectors/_template/README.md",  # shipped in the package
        "tests/scripts/fixtures/stamps/no-stamp.md",  # read by tests
        "scripts/check_doc_stamps.py",  # the docs gates are code
        ".github/workflows/docs.yml",
        "pyproject.toml",
        "uv.lock",
        "Makefile",
        "Dockerfile",
        "docker-compose.yml",
        "migrations/versions/0001_m1_schema.py",
        "deploy/garage/init.py",
        "docsearch/notes.md",  # a prefix of docs/, not under it
        "journal.md.py",
    ],
)
def test_code_paths(path: str) -> None:
    assert not scope.is_doc(path)


def test_only_docs_is_docs() -> None:
    assert scope.classify(["docs/README.md", "journal/x.md", "README.md"]) == "docs"


def test_one_code_file_makes_it_code() -> None:
    assert scope.classify(["docs/README.md", "src/lawc/cli.py"]) == "code"


def test_empty_change_is_code() -> None:
    assert scope.classify([]) == "code"
    assert scope.classify([""]) == "code"


def _repo(tmp_path: Path) -> Path:
    def git(*args: str) -> None:
        subprocess.run(  # noqa: S603  (fixed arguments, throwaway repo)
            ["git", "-C", str(tmp_path), *args],  # noqa: S607
            check=True,
            capture_output=True,
        )

    git("init", "-q", "-b", "main")
    git("config", "user.email", "test@example.invalid")
    git("config", "user.name", "test")
    git("config", "commit.gpgsign", "false")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "a.md").write_text("a\n")
    (tmp_path / "app.py").write_text("x = 1\n")
    git("add", ".")
    git("commit", "-q", "-m", "base")
    git("switch", "-q", "-c", "feature")
    (tmp_path / "docs" / "a.md").write_text("b\n")
    git("commit", "-q", "-am", "docs only")
    return tmp_path


def _run(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603  (runs the script under test)
        [sys.executable, str(SCRIPT), *args], cwd=repo, capture_output=True, text=True
    )


def test_cli_committed_docs_change(tmp_path: Path) -> None:
    result = _run(_repo(tmp_path), "--base", "main")
    assert (result.returncode, result.stdout.strip()) == (0, "docs")


def test_cli_worktree_counts_uncommitted_and_untracked(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "new_module.py").write_text("y = 2\n")
    assert _run(repo, "--base", "main").stdout.strip() == "docs"
    assert _run(repo, "--base", "main", "--worktree").stdout.strip() == "code"


def test_cli_unknown_base_fails_with_a_hint(tmp_path: Path) -> None:
    result = _run(_repo(tmp_path), "--base", "no-such-ref")
    assert result.returncode == 2
    assert "could not compare no-such-ref" in result.stderr
    assert "git fetch origin main" in result.stderr
