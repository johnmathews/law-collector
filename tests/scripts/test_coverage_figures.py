"""Tests for scripts/coverage_figures.py, which counts the updates page's figures.

The counters read source text, so they are held against the code itself here: the fields
of the real models, the real checks and the real registry. Git and Prometheus are stood in
for: CI's checkout has one commit, and neither is on its network.
"""

from __future__ import annotations

import importlib.util
import io
import json
import subprocess
import sys
import urllib.request
from datetime import date, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from lawc.api import provenance
from lawc.api.schemas import common, works
from lawc.collectors.registry import Registry
from lawc.health.checks import Check

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "coverage_figures.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("coverage_figures", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["coverage_figures"] = module
    spec.loader.exec_module(module)
    return module


figures = _load()


def _tree() -> dict[str, str]:
    """The files of this checkout that the script counts."""
    return {
        path.relative_to(REPO_ROOT).as_posix(): path.read_text(encoding="utf-8")
        for folder in ("src/lawc/api", "src/lawc/health", "src/lawc/collectors", "tests")
        for path in (REPO_ROOT / folder).rglob("*")
        if path.suffix in {".py", ".toml"} and path.is_file()
    }


def test_the_counters_agree_with_the_code() -> None:
    counts = figures.count_code(_tree())
    modules = (common, works, provenance)
    described = {
        name: len(model.model_fields)
        for module in modules
        for name in figures.DESCRIBING
        if (model := getattr(module, name, None)) is not None
    }
    assert described.keys() == figures.DESCRIBING, "a class was renamed: update DESCRIBING"
    assert counts.fields == sum(described.values())
    assert counts.checks == len(Check)
    live = {s.key for s in Registry.discover().enabled() if not s.config.collect_only}
    assert counts.enabled == live
    assert counts.tests > 3000


@pytest.mark.parametrize("reading", ["", "read_copies = true\n"])
def test_a_source_that_only_keeps_copies_is_not_live(reading: str) -> None:
    """Its daily runs publish nothing, so the page cannot count it as a portal yet."""
    copying = f"enabled = true\ncollect_only = true\n{reading}"
    tree = {
        "src/lawc/collectors/xx_a/source.toml": copying,
        "src/lawc/collectors/xx_b/source.toml": "enabled = true\ncollect_only = false\n",
    }
    assert figures.count_code(tree).enabled == {"xx_b"}


def test_tests_are_counted_in_python_and_in_the_web_app() -> None:
    python = (
        "def test_a(): ...\n\nclass TestB:\n    async def test_b(self): ...\n\ndef helper(): ..."
    )
    web = "test('a', () => {})\n  it('b', () => {})\n  it.each([1, 2])('c', () => {})\ntesting('d')"
    counts = figures.count_code(
        {
            "tests/test_a.py": python,
            "web/e2e/a.spec.ts": web,
            "web/src/a.ts": web,
            "src/lawc/b.py": python,
        }
    )
    assert counts.tests == 5


def _commit(repo: Path, when: str, subject: str, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    who = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com"}
    who |= {"GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
    dates = {"GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when}
    for command in (["add", "-A"], ["commit", "-q", "--no-verify", "-m", subject]):
        subprocess.run(  # noqa: S603
            ["git", "-c", "commit.gpgsign=false", *command],  # noqa: S607
            cwd=repo,
            check=True,
            env={"PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin", **who, **dates},
        )


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A repository with a commit late on one Amsterdam day and one early on the next."""
    subprocess.run(["git", "init", "-q", "-b", "main", str(tmp_path)], check=True)  # noqa: S603, S607
    monkeypatch.setattr(figures, "ROOT", tmp_path)
    one = "def test_one(): ...\n"
    _commit(tmp_path, "2026-12-20T22:30:00Z", "First (#1)", {"tests/test_a.py": one})
    enabled = {"src/lawc/collectors/nl_x/source.toml": "enabled = true\n"}
    _commit(
        tmp_path,
        "2026-12-20T23:30:00Z",
        "Second (#2)",
        {"tests/test_b.py": one, **enabled},
    )
    return tmp_path


def test_a_day_is_what_main_held_at_its_end_in_amsterdam(repo: Path) -> None:
    """23:30 UTC on the 20th is 00:30 on the 21st in Amsterdam."""
    code, updates = figures.count_git(date(2026, 12, 20), "main")
    assert (code.tests, code.enabled, updates) == (1, frozenset(), 1)
    code, updates = figures.count_git(date(2026, 12, 21), "main")
    assert (code.tests, code.enabled, updates) == (2, {"nl_x"}, 2)


def test_a_day_before_the_history_stops_the_script(repo: Path) -> None:
    with pytest.raises(SystemExit, match="shallow"):
        figures.count_git(date(2026, 12, 1), "main")


def test_a_shallow_checkout_is_refused(
    repo: Path, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It has the newest commits, so it would count without a word and count too few."""
    clone = tmp_path_factory.mktemp("shallow") / "clone"
    subprocess.run(["git", "clone", "-q", "--depth=1", repo.as_uri(), str(clone)], check=True)  # noqa: S603, S607
    monkeypatch.setattr(figures, "ROOT", clone)
    with pytest.raises(SystemExit, match="unshallow"):
        figures.prepare("origin/main", fetch=False)


def test_a_count_fetches_main_first(
    repo: Path, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    clone = tmp_path_factory.mktemp("full") / "clone"
    subprocess.run(["git", "clone", "-q", repo.as_uri(), str(clone)], check=True)  # noqa: S603, S607
    _commit(repo, "2026-12-21T10:00:00Z", "Third (#3)", {"tests/test_c.py": "def test_c(): ...\n"})
    monkeypatch.setattr(figures, "ROOT", clone)
    day = date(2026, 12, 21)
    figures.prepare("origin/main", fetch=False)
    assert figures.count_git(day, "origin/main")[1] == 2
    figures.prepare("origin/main", fetch=True)
    assert figures.count_git(day, "origin/main")[1] == 3


def _row(day: str, **changed: int) -> dict[str, Any]:
    counts = {"fields": 0, "checks": 0, "tests": 1, "updates": 1}
    return {"day": day, "documents": {"nl_x": 5}, **counts, **changed}


def test_an_update_counts_the_last_day_again_and_every_day_since(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[tuple[str, str]] = []

    def answer(_url: str, query: str, at: datetime) -> dict[str, int]:
        asked.append((query, at.isoformat()))
        return {"nl_x": 7}

    monkeypatch.setattr(figures, "_by_source", answer)
    data: dict[str, Any] = {"counted_at": "", "live": {}, "texts": {}, "kinds": {}}
    data |= {"days": [_row("2026-12-19"), _row("2026-12-20", tests=0)]}
    now = datetime(2026, 12, 21, 15, 0, tzinfo=figures.ZONE)
    figures.update(data, prometheus="http://p", ref="main", now=now)
    rows = data["days"]
    assert rows[0] == _row("2026-12-19"), "an earlier day stays as it was counted"
    assert [(r["day"], r["tests"], r["documents"]) for r in rows[1:]] == [
        ("2026-12-20", 1, {"nl_x": 7}),
        ("2026-12-21", 2, {"nl_x": 7}),
    ]
    assert (data["live"], data["off"]) == ({"nl_x": "2026-12-21"}, [])
    assert data["counted_at"] == "2026-12-21T15:00+01:00"
    documents = [at for query, at in asked if query.startswith("sum by (source) (lawc_source_doc")]
    assert documents == ["2026-12-21T00:00:00+01:00", "2026-12-21T15:00:00+01:00"]


def test_a_portal_that_stops_is_marked_until_a_count_finds_it_on_again(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It keeps the day it first went live, and the check accepts the days between."""
    monkeypatch.setattr(figures, "_by_source", lambda *_: {"nl_x": 7})
    toml = "src/lawc/collectors/nl_x/source.toml"
    _commit(repo, "2026-12-22T10:00:00Z", "Off (#3)", {toml: "enabled = false\n"})
    _commit(repo, "2026-12-24T10:00:00Z", "On (#4)", {toml: "enabled = true\n"})
    data: dict[str, Any] = {"counted_at": "", "live": {}, "off": [], "days": [_row("2026-12-20")]}
    for day, off in ((21, []), (23, ["nl_x"]), (25, [])):
        now = datetime(2026, 12, day, 15, 0, tzinfo=figures.ZONE)
        figures.update(data, prometheus="http://p", ref="main", now=now)
        assert (data["live"], data["off"]) == ({"nl_x": "2026-12-21"}, off), day
        assert figures.differences(data, "main") == [], day


def test_the_check_names_each_difference(repo: Path) -> None:
    rows = [_row("2026-12-20"), _row("2026-12-21", tests=2, updates=2), _row("2026-12-22")]
    data = {"live": {"nl_x": "2026-12-21"}, "days": rows}
    assert figures.differences(data, "main") == []
    data = {"live": {}, "days": [_row("2026-12-20", tests=9), *rows[1:]]}
    found = figures.differences(data, "main")
    assert found[0] == "2026-12-20: tests is 9 in the file and 1 in git"
    assert "portals went live" in found[1]


def test_prometheus_is_asked_for_one_moment(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[str] = []
    result: list[dict[str, Any]] = [{"metric": {"source": "nl_x"}, "value": [0, "12"]}]

    def urlopen(url: str, timeout: float) -> io.BytesIO:
        asked.append(url)
        return io.BytesIO(json.dumps({"data": {"result": result}}).encode())

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    at = datetime(2027, 1, 1, tzinfo=figures.ZONE)
    assert figures._by_source("http://p:9090/", "sum(x)", at) == {"nl_x": 12}
    assert asked == [f"http://p:9090/api/v1/query?query=sum%28x%29&time={at.timestamp()}"]


def test_a_moment_without_a_value_takes_the_last_one_of_the_day_before_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A worker that restarts at midnight must not stop every later count."""
    answers: dict[str, dict[str, int]] = {"sum(last_over_time(lawc_source_texts[1d]))": {"a": 4}}
    monkeypatch.setattr(figures, "_ask", lambda _url, query, _at: answers.get(query, {}))
    at = datetime(2027, 1, 1, tzinfo=figures.ZONE)
    assert figures._by_source("http://p", "sum(lawc_source_texts)", at) == {"a": 4}
    answers["sum(lawc_source_texts)"] = {"a": 5}
    assert figures._by_source("http://p", "sum(lawc_source_texts)", at) == {"a": 5}
    answers.clear()
    with pytest.raises(SystemExit, match="no value in the day before"):
        figures._by_source("http://p", "sum(lawc_source_texts)", at)


def test_the_file_is_written_as_the_script_writes_it() -> None:
    text = figures.FIGURES.read_text(encoding="utf-8")
    assert figures.dump(json.loads(text)) == text, "edited by hand? run the script"
