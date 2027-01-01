"""`check_fixtures` and refused schema versions (W43).

A refused version (`refused_schema_versions` in `source.toml`) is one the collector names
but refuses on purpose, so it has no fixture that parses. The contract asks instead for a
`parse_error` fixture that the collector's sniff names with it. The rule for declared
versions is unchanged: each needs a fixture that parses.
"""

import json
from collections.abc import Callable
from pathlib import Path

import pytest

from lawc.collectors.contract import ContractError, check_fixtures, check_golden_replay
from lawc.collectors.registry import RegisteredSource

REFUSED = "toy-0"


def _refuse(source: RegisteredSource, *names: str) -> None:
    """Add `refused_schema_versions` to the copy's source.toml."""
    path = source.path / "source.toml"
    text = path.read_text(encoding="utf-8")
    listed = ", ".join(f'"{name}"' for name in names)
    old = 'schema_versions = ["toy-1", "toy-2"]'
    path.write_text(
        text.replace(old, f"{old}\nrefused_schema_versions = [{listed}]"), encoding="utf-8"
    )


def _add_fixture(directory: Path, case: str, schema: str, expected: object) -> None:
    raw = {"schema": schema, "id": "TOY-9", "language": "nl", "valid_from": "2026-01-01"}
    (directory / f"{case}.raw.json").write_text(json.dumps(raw), encoding="utf-8")
    meta = {
        "ref": {"native_id": "TOY-9", "url": "https://toy.example.test/docs/TOY-9.json"},
        "source_url": "https://toy.example.test/docs/TOY-9.json",
        "retrieved_at": "2026-12-23T00:00:00+00:00",
        "media_type": "application/json",
    }
    (directory / f"{case}.meta.json").write_text(json.dumps(meta), encoding="utf-8")
    (directory / f"{case}.expected.json").write_text(json.dumps(expected), encoding="utf-8")


def test_a_refused_version_without_a_parse_error_fixture_fails(
    toy_copy: Callable[[], RegisteredSource],
) -> None:
    source = toy_copy()
    _refuse(source, REFUSED)
    with pytest.raises(ContractError, match=r"refused schema versions \['toy-0'\]"):
        check_fixtures(toy_copy())


def test_a_refused_version_with_its_parse_error_fixture_passes(
    toy_copy: Callable[[], RegisteredSource],
) -> None:
    source = toy_copy()
    _refuse(source, REFUSED)
    _add_fixture(source.fixtures_dir, "refused", REFUSED, {"parse_error": "unknown toy schema"})
    loaded = toy_copy()
    check_fixtures(loaded)
    check_golden_replay(loaded)  # the fixture's parse really fails with that message


def test_a_parse_error_fixture_of_another_version_does_not_cover_a_refused_one(
    toy_copy: Callable[[], RegisteredSource],
) -> None:
    """The fixture must be sniffed as the refused name itself (`challenge_page`, sniffed
    as None, and a fixture of another unknown version do not count)."""
    source = toy_copy()
    _refuse(source, REFUSED)
    _add_fixture(source.fixtures_dir, "other", "toy-9", {"parse_error": "unknown toy schema"})
    with pytest.raises(ContractError, match="toy-0"):
        check_fixtures(toy_copy())


def test_the_rule_for_declared_versions_is_unchanged(
    toy_copy: Callable[[], RegisteredSource],
) -> None:
    """A declared version still needs a fixture that parses: a parse_error fixture sniffed
    as that name does not cover it."""
    source = toy_copy()
    (source.fixtures_dir / "schema_v2.raw.json").unlink()
    (source.fixtures_dir / "schema_v2.meta.json").unlink()
    (source.fixtures_dir / "schema_v2.expected.json").unlink()
    _add_fixture(source.fixtures_dir, "broken_v2", "toy-2", {"parse_error": "sections"})
    with pytest.raises(ContractError, match=r"declared schema versions \['toy-2'\]"):
        check_fixtures(toy_copy())
