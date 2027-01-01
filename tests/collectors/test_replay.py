"""The golden replay harness compares field values, shows a readable diff, and can update.

The acceptance check of W5: changing one expected field value in a toy fixture turns the
replay red, and the failure names the field and both values.
"""

import contextlib
import json
import socket
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from lawc.collectors.base import NormalizedDocument, RawSnapshot
from lawc.collectors.registry import RegisteredSource
from lawc.runs.replay import (
    FixtureError,
    ImpureParseError,
    Mismatch,
    compare,
    fixtures_of,
    format_report,
    parse_guarded,
    replay_source,
)


def test_the_toy_fixtures_replay_clean(toy: RegisteredSource) -> None:
    results = replay_source(toy)
    assert [r.fixture.name for r in results] == [
        "basic",
        "challenge_page",
        "future_dated",
        "marked",
        "schema_v2",
    ]
    assert all(r.ok for r in results), format_report(results)


def test_changing_one_expected_value_turns_replay_red(
    toy_copy: Callable[[], RegisteredSource],
) -> None:
    source = toy_copy()
    expected_path = source.fixtures_dir / "basic.expected.json"
    expected = json.loads(expected_path.read_text(encoding="utf-8"))
    expected["provisions"][1]["text"] = "Speelgoed is gevaarlijk."
    expected_path.write_text(json.dumps(expected), encoding="utf-8")

    results = replay_source(source)
    failed = [r for r in results if not r.ok]
    assert [r.fixture.name for r in failed] == ["basic"]
    assert failed[0].mismatches == [
        Mismatch(
            path="provisions[1].text",
            expected="Speelgoed is gevaarlijk.",
            actual="Speelgoed is veilig.",
        )
    ]
    report = format_report(results)
    assert "basic" in report
    assert "provisions[1].text" in report
    assert "'Speelgoed is gevaarlijk.'" in report
    assert "'Speelgoed is veilig.'" in report


def test_a_schema_valid_but_wrong_date_is_caught(
    toy_copy: Callable[[], RegisteredSource],
) -> None:
    # F24: a replay that only validated the schema would pass this.
    source = toy_copy()
    path = source.fixtures_dir / "future_dated.expected.json"
    expected = json.loads(path.read_text(encoding="utf-8"))
    expected["expression"]["valid_from"] = "2030-07-02"
    path.write_text(json.dumps(expected), encoding="utf-8")
    [result] = [r for r in replay_source(source) if r.fixture.name == "future_dated"]
    assert [m.path for m in result.mismatches] == ["expression.valid_from"]


def test_update_rewrites_expected_files_deliberately(
    toy_copy: Callable[[], RegisteredSource],
) -> None:
    source = toy_copy()
    path = source.fixtures_dir / "basic.expected.json"
    path.write_text('{"stale": true}', encoding="utf-8")
    updated = replay_source(source, update=True)
    assert all(r.ok for r in updated)
    assert all(r.ok for r in replay_source(source))
    assert json.loads(path.read_text(encoding="utf-8"))["work"]["native_id"] == "TOY-1"
    # An expected parse failure is a decision, not output: update leaves it alone.
    error_file = source.fixtures_dir / "challenge_page.expected.json"
    assert json.loads(error_file.read_text(encoding="utf-8")) == {"parse_error": "not JSON"}


def test_update_writes_a_missing_expected_file(toy_copy: Callable[[], RegisteredSource]) -> None:
    source = toy_copy()
    (source.fixtures_dir / "schema_v2.expected.json").unlink()
    [missing] = [r for r in replay_source(source) if r.fixture.name == "schema_v2"]
    assert not missing.ok
    assert "no expected file" in (missing.error or "")
    replay_source(source, update=True)
    assert (source.fixtures_dir / "schema_v2.expected.json").exists()


def test_an_expected_parse_error_must_happen(toy_copy: Callable[[], RegisteredSource]) -> None:
    source = toy_copy()
    path = source.fixtures_dir / "basic.expected.json"
    path.write_text('{"parse_error": "not JSON"}', encoding="utf-8")
    [result] = [r for r in replay_source(source) if r.fixture.name == "basic"]
    assert not result.ok
    assert "expected a ParseError" in (result.error or "")


def test_an_unexpected_parse_error_is_reported(toy_copy: Callable[[], RegisteredSource]) -> None:
    source = toy_copy()
    raw = source.fixtures_dir / "basic.raw.json"
    raw.write_text("{not json", encoding="utf-8")
    [result] = [r for r in replay_source(source) if r.fixture.name == "basic"]
    assert not result.ok
    assert "ParseError" in (result.error or "")


def test_a_raw_file_without_meta_is_a_fixture_error(
    toy_copy: Callable[[], RegisteredSource],
) -> None:
    source = toy_copy()
    (source.fixtures_dir / "basic.meta.json").unlink()
    with pytest.raises(FixtureError, match=r"basic\.meta\.json"):
        fixtures_of(source)


def test_an_orphan_expected_file_is_a_fixture_error(
    toy_copy: Callable[[], RegisteredSource],
) -> None:
    source = toy_copy()
    (source.fixtures_dir / "ghost.expected.json").write_text("{}", encoding="utf-8")
    with pytest.raises(FixtureError, match="ghost"):
        fixtures_of(source)


def test_compare_reports_every_kind_of_difference() -> None:
    expected: dict[str, Any] = {"a": 1, "b": [1, 2], "c": {"d": "x"}, "gone": True}
    actual: dict[str, Any] = {"a": 2, "b": [1], "c": {"d": "x"}, "new": None}
    assert compare(expected, actual) == [
        Mismatch(path="a", expected=1, actual=2),
        Mismatch(path="b", expected="2 items", actual="1 items"),
        Mismatch(path="b[1]", expected=2, actual="<missing>"),
        Mismatch(path="gone", expected=True, actual="<missing>"),
        Mismatch(path="new", expected="<missing>", actual=None),
    ]
    assert compare({"x": [1, {"y": 2}]}, {"x": [1, {"y": 2}]}) == []


def test_long_text_mismatches_show_a_line_diff() -> None:
    long_expected = "\n".join(f"line {n}" for n in range(30))
    long_actual = long_expected.replace("line 17", "line seventeen")
    [mismatch] = compare({"t": long_expected}, {"t": long_actual})
    described = mismatch.describe()
    assert "-line 17" in described
    assert "+line seventeen" in described


# --- purity ------------------------------------------------------------------------- #


def _raw(toy: RegisteredSource) -> RawSnapshot:
    [fixture] = [f for f in fixtures_of(toy) if f.name == "basic"]
    return fixture.raw_snapshot()


def test_a_pure_parse_passes_the_guard(toy: RegisteredSource) -> None:
    collector = toy.create()
    doc = parse_guarded(collector, _raw(toy))
    assert doc.work.native_id == "TOY-1"


def _impure_collector(toy: RegisteredSource, body: Callable[[], object]) -> Any:
    base = toy.collector_class

    class Impure(base):  # type: ignore[misc, valid-type]
        def parse(self, raw: RawSnapshot) -> NormalizedDocument:
            body()
            return super().parse(raw)  # type: ignore[no-any-return]

    return Impure(toy.config, toy.create().http)


def test_the_guard_refuses_network_access(toy: RegisteredSource) -> None:
    def connect() -> None:
        with socket.create_connection(("127.0.0.1", 9), timeout=0.1):
            pass

    with pytest.raises(ImpureParseError, match=r"socket"):
        parse_guarded(_impure_collector(toy, connect), _raw(toy))


def test_the_guard_refuses_the_clock(toy: RegisteredSource) -> None:
    with pytest.raises(ImpureParseError, match="clock"):
        # Looked up at call time, as collector code does.
        parse_guarded(_impure_collector(toy, lambda: time.time()), _raw(toy))


def test_the_guard_refuses_datetime_now(toy: RegisteredSource) -> None:
    with pytest.raises(ImpureParseError, match="clock"):
        parse_guarded(_impure_collector(toy, lambda: datetime.now()), _raw(toy))


def test_the_guard_sees_an_error_the_parser_swallowed(toy: RegisteredSource) -> None:
    def sneaky() -> None:
        with contextlib.suppress(Exception):  # swallowing the error is the point
            time.time()

    with pytest.raises(ImpureParseError, match="clock"):
        parse_guarded(_impure_collector(toy, sneaky), _raw(toy))


def test_the_guard_restores_the_clock(toy: RegisteredSource) -> None:
    with pytest.raises(ImpureParseError):
        parse_guarded(_impure_collector(toy, lambda: datetime.now()), _raw(toy))
    assert datetime.now().year >= 2026
    assert time.time() > 0


def test_the_guard_refuses_subprocesses(toy: RegisteredSource) -> None:
    import subprocess

    def spawn() -> None:
        subprocess.run(["/usr/bin/true"], check=False)

    with pytest.raises(ImpureParseError, match="subprocess"):
        parse_guarded(_impure_collector(toy, spawn), _raw(toy))


def test_the_guard_is_off_outside_parse(tmp_path: Path) -> None:
    # The audit hook stays installed for the process, but only bites inside a guard.
    time.time()
    (tmp_path / "f").write_text("x", encoding="utf-8")


# --- schema versions (F15) ------------------------------------------------------- #


def test_the_schema_sniff_must_agree_with_the_document(toy: RegisteredSource) -> None:
    base = toy.collector_class

    class Disagrees(base):  # type: ignore[misc, valid-type]
        def declared_schema_version(self, raw: RawSnapshot) -> str | None:
            return "toy-9"

    from lawc.runs.replay import replay_fixture

    collector = Disagrees(toy.config, toy.create().http)
    [fixture] = [f for f in fixtures_of(toy) if f.name == "basic"]
    result = replay_fixture(toy, collector, fixture)
    assert result.error is not None
    assert "declared_schema_version" in result.error


def test_the_toy_sniffs_its_schema_version_without_parsing(toy: RegisteredSource) -> None:
    collector = toy.create()
    versions = {
        f.name: collector.declared_schema_version(f.raw_snapshot()) for f in fixtures_of(toy)
    }
    assert versions == {
        "basic": "toy-1",
        "challenge_page": None,
        "future_dated": "toy-1",
        "marked": "toy-1",
        "schema_v2": "toy-2",
    }
