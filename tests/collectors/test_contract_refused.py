"""Sources that break the contract: each rule has a small bad source that it must refuse.

The first part is `check_fixtures` and refused schema versions (W43). A refused version
(`refused_schema_versions` in `source.toml`) is one the collector names but refuses on purpose, so
it has no fixture that parses. The contract asks instead for a `parse_error` fixture that the
collector's sniff names with it. The rule for declared versions is unchanged: each needs a fixture
that parses.

The second part is what a source that publishes must have besides its reader (W7): a country, a
decision for every mark, a count and a second reading that notice a broken file. Each bad source
is the toy source with one fault in it.
"""

import json
from collections.abc import Callable
from itertools import pairwise
from pathlib import Path

import pytest

from lawc.collectors.contract import (
    CHECKS,
    ContractError,
    check_broken_files,
    check_country,
    check_fixtures,
    check_golden_replay,
    check_marks,
    check_second_reading,
)
from lawc.collectors.contract_marks import EXEMPT, PLACES, _spread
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


# --- what a source that publishes has besides its reader (W7) --------------------------- #

type Check = Callable[[RegisteredSource], None]
type Broken = Callable[..., RegisteredSource]

COUNT = "return dict(Counter(_BEGIN.findall(body.decode())))"
COMPARE = "    data = json.loads(body)\n"
KINDS = "return Reading({kind: count for kind, count in kinds.items() if count})"
NO_READER = "checks = CHECKS\n"


@pytest.fixture
def broken(tmp_path: Path, toy_copy: Callable[[], RegisteredSource]) -> Broken:
    """The toy source with one piece of one of its files replaced, before it is loaded."""

    def load(old: str, new: str, file: str = "second_reading.py") -> RegisteredSource:
        path = tmp_path / "toy_source" / file
        text = path.read_text(encoding="utf-8")
        assert text.count(old) == 1, f"{old!r} is not once in {file}"
        path.write_text(text.replace(old, new), encoding="utf-8")
        return toy_copy()

    return load


def test_the_toy_source_itself_is_good(toy: RegisteredSource) -> None:
    for check in CHECKS:
        check(toy)


@pytest.mark.parametrize(
    ("check", "old", "new", "says"),
    [
        pytest.param(check_marks, *fault, id=name)
        for name, fault in {
            "an empty list": (
                "    marks={\n",
                "    marks={} and {\n",
                "list of marks is empty",
            ),
            "a word that is no decision": (
                '"secret": Decision.REFUSE',
                '"secret": "refuse",  # type: ignore[dict-item]',
                "secret.*Decision",
            ),
            "a mark of a fixture without a decision": (
                '"ins": Decision.SHOW,',
                "",
                r"marked.*unknown mark: ins \(2\)",
            ),
            "a hard case that is not there": (
                'HardCase.FORMULA: "a toy is not calculated",',
                "",
                "a formula",
            ),
            "a hard case without a reason": (
                '"a toy is not calculated"',
                '" "',
                "a formula.*reason",
            ),
            "a hard case in a fixture that does not exist": (
                'Example("marked", "table")',
                'Example("tables", "table")',
                "a table.*tables",
            ),
            "a hard case whose mark is not in the fixture": (
                'Example("marked", "table")',
                'Example("basic", "table")',
                "a table.*basic",
            ),
            "one mark for two hard cases": (
                'Example("marked", "table")',
                'Example("marked", "annex")',
                "annex.*two",
            ),
            "a deletion that is shown": (
                'Example("marked", "del")',
                'Example("marked", "ins")',
                "a deletion.*ins.*shown",
            ),
        }.items()
    ]
    + [
        pytest.param(check_second_reading, *fault, id=name)
        for name, fault in {
            "no second reading of a fixture": (
                COMPARE,
                f"{COMPARE}    return None  # type: ignore[return-value]\n",
                "basic.*no second reading",
            ),
            "a second reading that is not clean": (
                KINDS,
                'return Reading({"missing": 1})',
                "basic.*missing",
            ),
            "a second reading that fails": (
                COMPARE,
                f"{COMPARE}    raise RuntimeError\n",
                "basic.*RuntimeError",
            ),
            "a count that fails": (
                COUNT,
                "raise RuntimeError",
                "basic.*RuntimeError",
            ),
            "a count with the reader's code": (
                COUNT,
                "from .collector import _without_marks\n"
                "    _without_marks(body.decode())\n"
                f"    {COUNT}",
                "_without_marks",
            ),
            "a second reading with the reader's code": (
                COMPARE,
                f"    from .collector import _without_marks\n    _without_marks('')\n{COMPARE}",
                "_without_marks",
            ),
        }.items()
    ]
    + [
        pytest.param(check_broken_files, *fault, id=name)
        for name, fault in {
            "a second reading that always says good": (KINDS, "return Reading()", "removed"),
            "a second reading that only looks for too much": (
                KINDS,
                'return Reading({"extra": kinds["extra"]} if kinds["extra"] else {})',
                "removed",
            ),
            "a second reading that only looks for too little": (
                KINDS,
                'return Reading({"missing": kinds["missing"]} if kinds["missing"] else {})',
                "doubled",
            ),
            "a second reading that compares which words there are": (
                KINDS,
                "same = set(in_file) == set(ours) and len(units) == len(list(shown))\n"
                "    return Reading({} if same else {'words': 1})",
                "doubled in the (heading|text)",
            ),
            "a second reading that does not see that a whole article is gone": (
                KINDS,
                "gone = len(units) > len(list(shown))\n"
                "    return Reading({} if in_file == ours or gone else {'words': 1})",
                "art.* removed",
            ),
            "a second reading that gives up on what is wrong": (
                KINDS,
                "return Reading() if in_file == ours else None  # type: ignore[return-value]",
                "does not notice",
            ),
            "a second reading that skips the headings": (
                KINDS,
                "headings = {w for u in units for w in (u.get('heading') or '').split()}\n"
                "    odd = (set(in_file) ^ set(ours)) - headings\n"
                "    odd |= {w for w in set(ours) if in_file.count(w) < ours.count(w)} - headings\n"
                "    return Reading({'words': len(odd)} if odd else {})",
                "in the heading",
            ),
            "a second reading that looks at the beginning only": (
                KINDS,
                "return Reading({} if in_file[:9] == ours[:9] else {'words': 1})",
                "removed|doubled",
            ),
            "a count that finds nothing": (COUNT, "return {}", "unknown mark"),
            "a count of the known names only": (
                COUNT,
                "return dict(Counter(n for n in _BEGIN.findall(body.decode())"
                " if n in CHECKS.marks))",
                "unknown mark",
            ),
            "a count that finds an unknown mark only where a known one is not": (
                COUNT,
                "found = re.findall(r'\\{\\{(\\w+):(?=(.))', body.decode())\n"
                "    return dict(Counter(n for n, c in found if n in CHECKS.marks or c != ' '))",
                "in the place of 'del'",
            ),
            "a count that says only that there is a mark": (
                COUNT,
                "return dict.fromkeys(_BEGIN.findall(body.decode()), 1)",
                "twice",
            ),
            "a mark that the count does not see": (
                'unknown_mark="{{{name}:{passage}}}"',
                'unknown_mark="[{name}:{passage}]"',
                "unknown mark",
            ),
            "a mark without its name": (
                'unknown_mark="{{{name}:{passage}}}"',
                'unknown_mark="{passage}"',
                "unknown_mark.*{name}",
            ),
            "a file in which the text is not found": (
                '    unknown_mark="',
                '    open=lambda body: {"": b""},\n    unknown_mark="',
                "word for word",
            ),
        }.items()
    ],
)
def test_a_source_with_this_fault_is_refused(
    broken: Broken, check: Check, old: str, new: str, says: str
) -> None:
    with pytest.raises(ContractError, match=f"(?s){says}"):
        check(broken(old, new))


def test_a_check_and_the_reader_may_not_share_a_function_of_ours_either(
    broken: Broken, tmp_path: Path
) -> None:
    """Shared code that both call has one fault for both."""
    use = "from lawc.runs.failures import storable\n"
    (tmp_path / "toy_source" / "collector.py").write_text(
        (tmp_path / "toy_source" / "collector.py")
        .read_text(encoding="utf-8")
        .replace("import json\n", f"import json\n{use}", 1)
        .replace("json.loads(raw.body)", "storable(json.loads(raw.body))"),
        encoding="utf-8",
    )
    source = broken(COMPARE, f"    {use}    data = storable(json.loads(body))\n")
    with pytest.raises(ContractError, match="code of the reader: storable"):
        check_second_reading(source)


def test_a_second_reading_that_knows_the_fixtures_and_not_the_file_is_refused(
    broken: Broken,
) -> None:
    """It remembers the right text, and never looks whether the file says the same."""
    source = broken(
        KINDS,
        "first = _KNOWN.setdefault(data['id'], ours)\n"
        "    return Reading({} if first == ours else {'words': 1})\n\n\n"
        "_KNOWN: dict[str, list[str]] = {}",
    )
    check_second_reading(source)
    with pytest.raises(ContractError, match="removed in the file"):
        check_broken_files(source)


def test_a_fixture_with_an_undecided_mark_does_not_replay(broken: Broken) -> None:
    """Replay has the gate of a run, so the repair agent's replay has it too."""
    with pytest.raises(ContractError, match=r"ParseError: unknown mark: ins \(2\)"):
        check_golden_replay(broken('"ins": Decision.SHOW,', ""))


def test_the_places_are_spread_from_the_first_to_the_last() -> None:
    places = _spread(range(1000))
    assert (len(places), places[0], places[-1]) == (PLACES, 0, 999)
    assert max(after - before for before, after in pairwise(places)) < 1000 / (PLACES - 2)
    assert _spread(range(3)) == [0, 1, 2]


def _settings(source_dir: Path, **changes: str) -> None:
    path = source_dir / "source.toml"
    text = path.read_text(encoding="utf-8")
    for key, value in changes.items():
        lines = [line for line in text.splitlines() if line.startswith(f"{key} = ")]
        assert len(lines) == 1, key
        text = text.replace(f"{lines[0]}\n", f"{key} = {value}\n")
    path.write_text(text, encoding="utf-8")


def test_what_the_template_left_to_do_is_done_before_a_country_is_named(
    broken: Broken, tmp_path: Path, toy_copy: Callable[[], RegisteredSource]
) -> None:
    check_marks(broken('"a toy is not calculated"', '"TODO: look for one"'))
    _settings(tmp_path / "toy_source", jurisdiction='"HR"')
    with pytest.raises(ContractError, match=r"a formula.*reason"):
        check_marks(toy_copy())


@pytest.mark.parametrize("check", [check_marks, check_second_reading, check_broken_files])
def test_a_source_that_publishes_needs_its_checks(
    broken: Broken, tmp_path: Path, toy_copy: Callable[[], RegisteredSource], check: Check
) -> None:
    """Also one that is not enabled: a run by hand publishes too. A source that only keeps copies
    is free of it, until its copies are read."""
    source = broken(NO_READER, "", "collector.py")
    with pytest.raises(ContractError, match=r"toy_source publishes.*`checks`"):
        check(source)
    toml = tmp_path / "toy_source" / "source.toml"
    text = toml.read_text(encoding="utf-8")
    toml.write_text(text.replace("\nenabled = false", "\nenabled = false\ncollect_only = true"))
    check(toy_copy())
    toml.write_text(
        text.replace(
            "\nenabled = false", "\nenabled = false\ncollect_only = true\nread_copies = true"
        )
    )
    with pytest.raises(ContractError, match=r"toy_source publishes.*`checks`"):
        check(toy_copy())


@pytest.mark.parametrize(
    ("changes", "says"),
    [
        ({"jurisdiction": '"UK"', "country": '"United Kingdom"'}, "UK.*ISO 3166"),
        ({"jurisdiction": '"gb"', "country": '"United Kingdom"'}, "gb.*ISO 3166"),
        ({"jurisdiction": '"GB"', "country": '"Great Britain"'}, "United Kingdom"),
        ({"jurisdiction": '"HR"', "country": '"TODO"', "timezone": '"Europe/Zagreb"'}, "name"),
        ({"jurisdiction": '"HR"', "country": '"Croatia"', "timezone": '"UTC"'}, "Europe/Zagreb"),
        ({"enabled": "true"}, "XX.*enabled"),
    ],
)
def test_a_country_without_a_name_or_a_time_zone_is_refused(
    toy_copy: Callable[[], RegisteredSource], tmp_path: Path, changes: dict[str, str], says: str
) -> None:
    _settings(tmp_path / "toy_source", **changes)
    with pytest.raises(ContractError, match=says):
        check_country(toy_copy())


@pytest.mark.parametrize(
    ("code", "name", "zone"),
    [
        ("GB", "United Kingdom", "Europe/London"),
        ("DK", "Denmark", "Europe/Copenhagen"),
        ("HR", "Croatia", "Europe/Zagreb"),
    ],
)
def test_a_country_with_its_name_and_its_zone_is_good(
    toy_copy: Callable[[], RegisteredSource], tmp_path: Path, code: str, name: str, zone: str
) -> None:
    _settings(
        tmp_path / "toy_source",
        jurisdiction=f'"{code}"',
        country=f'"{name}"',
        timezone=f'"{zone}"',
        enabled="true",
    )
    check_country(toy_copy())


def test_the_exceptions_are_these_three_and_no_other() -> None:
    """No source is added here: a new one has its checks before it publishes. W87 and W93 take
    these away."""
    assert {name: (e.until, e.everything) for name, e in EXEMPT.items()} == {
        "nl_bwb": ("W87, W93", True),
        "nl_op": ("W87, W93", True),
        "eu_cellar": ("W93", False),
    }
