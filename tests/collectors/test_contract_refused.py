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
import re
from collections.abc import Callable
from dataclasses import replace
from datetime import date
from itertools import pairwise
from pathlib import Path

import pytest

from lawc.collectors import contract
from lawc.collectors.contract import (
    ASYNC_CHECKS,
    CHECKS,
    ContractError,
    check_broken_files,
    check_country,
    check_fixtures,
    check_golden_replay,
    check_marks,
    check_nothing_left_to_do,
    check_second_reading,
)
from lawc.collectors.contract_marks import EXEMPT, PLACES, _spread
from lawc.collectors.marks import Example, HardCase
from lawc.collectors.registry import RegisteredSource, load_source_package
from lawc.collectors.scaffold import scaffold_source
from lawc.runs.replay import fixtures_of, replay_source
from lawc.runs.text_check import second_reader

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
NUMBERS = "nrs = [u.get('number', u.get('nr')) for u in units]\n    "
NO_READER = "checks = CHECKS\n"


def _replaced(path: Path, *pairs: tuple[str, str]) -> None:
    text = path.read_text(encoding="utf-8")
    for old, new in pairs:
        assert text.count(old) == 1, f"{old!r} is not once in {path.name}"
        text = text.replace(old, new)
    path.write_text(text, encoding="utf-8")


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
            "nothing said of two wordings in one file": (
                'HardCase.WORDINGS: Example("marked", "before"),',
                "",
                "two wordings",
            ),
            "a wording of some days that is never shown": (
                '"before": Decision.SHOW',
                '"before": Decision.LEAVE_OUT',
                "before.*two wordings.*decide `show`",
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
            "a second reading that takes no day": (
                "deleted: Collection[str], *, on: date\n",
                "deleted: Collection[str]\n",
                "basic.*TypeError.*'on'",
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
            "a second reading that counts the words": (
                KINDS,
                "return Reading({} if len(in_file) == len(ours) else {'words': 1})",
                "with other words in the",
            ),
            "a second reading that does not look at the order of the words": (
                'kinds["order"] = 1',
                "pass",
                "with its words turned round in the",
            ),
            "a second reading that does not look at the numbers": (
                KINDS,
                f"{NUMBERS}same = [w for w in in_file if w not in nrs] == "
                "[w for w in ours if w not in nrs]\n"
                "    return Reading({} if same else {'words': 1})",
                "art1 has the number '2' in place of '1'",
            ),
            "a second reading that only looks which numbers there are": (
                KINDS,
                f"{NUMBERS}same = [w for w in in_file if w not in nrs] == "
                "[w for w in ours if w not in nrs] and sorted(in_file) == sorted(ours)\n"
                "    return Reading({} if same else {'words': 1})",
                "art1 has the number '2' in place of '1'",
            ),
            "a second reading that fails on a wrong text and does not say what is wrong": (
                KINDS,
                "if in_file != ours:\n        raise ValueError('it differs')\n    return Reading()",
                "second reading fails on .*it differs",
            ),
            "a second reading that calls either of two wordings right": (
                COMPARE,
                "    days = date(2026, 9, 30), date(2026, 10, 1)\n"
                "    if on not in days:\n"
                "        both = [compare(body, shown, deleted, on=day) for day in days]\n"
                f"        return min(both, key=lambda found: len(found.kinds))\n{COMPARE}",
                "marked is two wordings.*does not use `on`",
            ),
            "a second reading that takes a day of its own": (
                COMPARE,
                f"    on = date(2026, 4, 1)\n{COMPARE}",
                "marked is two wordings.*does not use `on`",
            ),
            "two wordings in a fixture that is no document": (
                'Example("marked", "before")',
                'Example("challenge_page", "before")',
                "challenge_page.*does not parse",
            ),
            "two wordings that are one on every day": (
                'Example("marked", "before")',
                'Example("basic", "before")',
                "basic is two wordings.*does not use `on`",
            ),
            "a second reading that shows deleted text in the second article": (
                'unit.get("text", unit.get("body"))',
                'unit.get("text", unit.get("body"))'
                '.replace("{{del:", "{{ins:" if unit in units[1:2] else "{{del:")',
                "basic: .* does not notice 'del', a mark that is left out, put around 'Speelgoed",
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
            "a count that fails on a mark that nobody knows": (
                COUNT,
                "found = dict(Counter(_BEGIN.findall(body.decode())))\n"
                "    if set(found) - set(CHECKS.marks):\n"
                "        raise ValueError('a new mark')\n"
                "    return found",
                "count fails on an unknown mark .*a new mark",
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
                '    open=lambda body: {"": body.hex().encode()},\n'
                '    close=lambda files: bytes.fromhex(files[""].decode()),\n'
                '    unknown_mark="',
                "word for word",
            ),
            "a file that is damaged when it is closed": (
                '    unknown_mark="',
                '    close=lambda files: files[""][:-9],\n    unknown_mark="',
                "basic.*fails on its own file, opened and closed",
            ),
            "a file that is empty when it is closed": (
                '    unknown_mark="',
                '    close=lambda files: b"",\n    unknown_mark="',
                "basic.*fails on its own file, opened and closed",
            ),
            "a file that lost a word when it was closed": (
                '    unknown_mark="',
                '    close=lambda files: files[""].replace(b"deze", b"", 1),\n    unknown_mark="',
                "basic: `close` does not give back",
            ),
            "another form without the passage": (
                '    unknown_mark="',
                '    other_forms={"del": "{{del:}}"},\n    unknown_mark="',
                "other_forms.*passage.*'del'",
            ),
            "another form of a mark that is shown": (
                '    unknown_mark="',
                '    other_forms={"ins": "{{ins:{passage}}}"},\n    unknown_mark="',
                "other_forms.*'ins'",
            ),
        }.items()
    ],
)
def test_a_source_with_this_fault_is_refused(
    broken: Broken, check: Check, old: str, new: str, says: str
) -> None:
    with pytest.raises(ContractError, match=f"(?s){says}"):
        check(broken(old, new))


def test_deleted_text_that_the_reader_and_the_second_reading_both_show_is_refused(
    broken: Broken, tmp_path: Path
) -> None:
    """The list says that it is left out, and both make the same mistake: 47,052 texts were
    published like that."""
    reader = tmp_path / "toy_source" / "collector.py"
    _replaced(reader, ('found[1] == "del"', 'found[1] == "never"'))
    source = broken('{"table", "annex", "ins"}', '{"table", "annex", "ins", "del"}')
    replay_source(source, update=True)
    assert "and to tin soldiers" in (source.fixtures_dir / "marked.expected.json").read_text()
    for check in CHECKS:
        if check is not check_broken_files:
            check(source)
    with pytest.raises(ContractError, match="does not notice 'del', a mark that is left out, put"):
        check_broken_files(source)


OLD_MARK = """
def count_marks(body: bytes) -> dict[str, int]:
    found = Counter(name for end, name in _TAG.findall(body.decode()) if not end)
    return dict(found) | {"class=old": body.count(b"<s class=old>")}


def _without_deleted"""
FORM = '{"class=old": "<s class=old>{passage}</s>"}'


@pytest.mark.parametrize(
    ("left_out", "other_forms", "says"),
    [
        ('{"del", "s"}', FORM, None),
        ('{"del", "s"}', "{}", "count does not see 'class=old'.*other_forms"),
        ('{"del"}', FORM, "does not notice 'class=old', a mark that is left out"),
    ],
    ids=["good", "a form that the suite does not know", "text that is shown"],
)
def test_a_mark_that_is_an_attribute_says_how_it_stands(
    tmp_path: Path, left_out: str, other_forms: str, says: str | None
) -> None:
    """A source with `<s class=old>` around text that is not in force."""
    target = scaffold_source("demo", tmp_path)
    _replaced(
        target / "second_reading.py",
        ('if tag[2] == "del":', f"if tag[2] in {left_out}:"),
        ("\ndef _without_deleted", OLD_MARK),
        ('"ins": Decision.SHOW', '"ins": Decision.SHOW, **MORE'),
        ('</{name}>",\n)', f'</{{name}}>",\n    other_forms={other_forms},\n)'),
        ("CHECKS =", 'MORE = {"s": Decision.SHOW, "class=old": Decision.LEAVE_OUT}\n\nCHECKS ='),
    )
    source = load_source_package(target)
    if says is None:
        check_broken_files(source)
        return
    with pytest.raises(ContractError, match=says):
        check_broken_files(source)


def test_text_that_stands_in_the_tag_of_an_element_does_not_make_a_good_source_fail(
    tmp_path: Path,
) -> None:
    """No mark can stand there, so the suite puts none there."""
    target = scaffold_source("demo", tmp_path)
    _replaced(
        target / "fixtures" / "example.raw.json",
        ('"Scope"', "\"<h title='The scope of it all'/>\""),
    )
    heading = 'article["heading"].split("\'")[1]'
    _replaced(target / "collector.py", ('article.get("heading")', heading))
    _replaced(
        target / "second_reading.py",
        ('article.get("heading")', heading),
        ('"ins": Decision.SHOW', '"ins": Decision.SHOW, "h": Decision.SHOW'),
    )
    source = load_source_package(target)
    replay_source(source, update=True)
    for check in CHECKS:
        check(source)


def test_a_field_with_the_name_of_an_element_does_not_make_a_good_source_fail(
    tmp_path: Path,
) -> None:
    """`{"text": "<text>..."}`: without the field of that name nothing can be read."""
    target = scaffold_source("demo", tmp_path)
    _replaced(target / "fixtures" / "example.raw.json", ("<ins>", "<text>"), ("</ins>", "</text>"))
    _replaced(target / "collector.py", ("</?ins>", "</?text>"))
    _replaced(
        target / "second_reading.py",
        ('"ins": Decision.SHOW', '"text": Decision.SHOW'),
        (
            "for end, name in _TAG.findall(body.decode())",
            'for a in json.loads(body)["articles"] for end, name in _TAG.findall(a["text"])',
        ),
    )
    source = load_source_package(target)
    replay_source(source, update=True)
    for check in CHECKS:
        check(source)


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


MEMO = """
def memo(function):
    seen = {}

    def asked(text):
        if text not in seen:
            seen[text] = function(text)
        return seen[text]

    return asked
"""
"""A cache of another package: `asked` is no code of ours, and it does not say what it holds."""


@pytest.mark.parametrize(
    ("wrapper", "call"),
    [
        ("functools.cache", "{0}"),
        ("functools.lru_cache(maxsize=9)", "{0}"),
        ("functools.cache", "functools.partial({0})"),
        ("functools.cache", "functools.update_wrapper(functools.partial({0}), {0})"),
        ("memo", "{0}"),
    ],
    ids=["cache", "lru_cache", "cache in a partial", "cache in a wrapper", "another package"],
)
def test_a_cache_does_not_hide_the_readers_code(
    broken: Broken, tmp_path: Path, wrapper: str, call: str
) -> None:
    """What the reader asked before is not worked out again, so the function does not run."""
    memo = f"import functools\n\nexec(compile({MEMO!r}, 'memo.py', 'exec'))\n\n\n"
    define = "def _without_marks("
    reader = tmp_path / "toy_source" / "collector.py"
    _replaced(reader, (define, f"{memo}@{wrapper}\n{define}"))
    source = broken(
        COMPARE,
        "    import functools\n\n    from .collector import _without_marks\n\n"
        f"    {call.format('_without_marks')}('Speelgoed is veilig.')\n{COMPARE}",
    )
    with pytest.raises(ContractError, match=r"code of the reader: .*_without_marks"):
        check_second_reading(source)


def test_a_cache_of_its_own_does_not_make_a_second_reading_fail(broken: Broken) -> None:
    begins = "def _is_shown("
    check_second_reading(broken(begins, f"@__import__('functools').cache\n{begins}"))


ON_THE_CLASS = """
    @staticmethod
    def second_reading(*_: object, **__: object) -> object:
        from lawc.collectors.marks import Reading

        return Reading()
"""


@pytest.mark.parametrize("check", [check_marks, check_second_reading, check_broken_files])
@pytest.mark.parametrize("beside", [NO_READER, ""], ids=["beside checks", "alone"])
def test_a_second_reading_on_the_class_is_refused(
    broken: Broken, check: Check, beside: str
) -> None:
    """A run would use it, and the suite would have broken files for the other one."""
    source = broken(NO_READER, f"{beside}{ON_THE_CLASS}", "collector.py")
    with pytest.raises(ContractError, match="has a `second_reading` of its own"):
        check(source)
    if beside:
        assert second_reader(source) is source.collector_class.checks


def test_only_one_source_has_its_second_reading_on_the_class(broken: Broken) -> None:
    """The others of milestone 1 get theirs in `checks`, where it is tested."""
    source = broken(NO_READER, ON_THE_CLASS, "collector.py")
    for name in ("nl_bwb", "nl_op"):
        with pytest.raises(ContractError, match=f"{name} has a `second_reading` of its own"):
            check_second_reading(replace(source, key=name))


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
    these away. What `eu_cellar` is free of does not grow either."""
    assert {name: (e.until, e.everything) for name, e in EXEMPT.items()} == {
        "nl_bwb": ("W87, W93", True),
        "nl_op": ("W87, W93", True),
        "eu_cellar": ("W93", False),
    }
    for name in ("nl_bwb", "nl_op"):
        assert (EXEMPT[name].unread, EXEMPT[name].hard_cases) == (frozenset(), {})
    eu_cellar = EXEMPT["eu_cellar"]
    assert eu_cellar.unread == {"xhtml"}
    assert eu_cellar.unknown_mark == "<{name}>{passage}</{name}>"
    assert eu_cellar.hard_cases == {
        HardCase.DELETION: Example("deleted_annex_consolidation_en", 'ACTION="DELETED"'),
        HardCase.TABLE: Example("names_moved_regulation_en", "TBL"),
        HardCase.FORMULA: Example("deleted_annex_consolidation_en", "FORMULA"),
        HardCase.ANNEX: Example("formex03_regulation_en", "ANNEX"),
        HardCase.WORDINGS: "a consolidated text has one file for each date, with one wording",
    }


def test_every_check_is_in_the_suite() -> None:
    """One that is left out of the list refuses nothing any more."""
    written = {name for name in contract.__all__ if name.startswith("check_")}
    assert written - {"check_contract"} == {check.__name__ for check in (*CHECKS, *ASYNC_CHECKS)}


@pytest.mark.parametrize("left", ['holds = "TODO: laws"', "# TODO: ask for the rate"])
def test_an_enabled_source_has_nothing_left_to_do_in_its_settings(
    toy_copy: Callable[[], RegisteredSource], tmp_path: Path, left: str
) -> None:
    holds = 'holds = "Toy acts"'
    new = left if left.startswith("holds") else f"{left}\n{holds}"
    _replaced(tmp_path / "toy_source" / "source.toml", (holds, new))
    check_nothing_left_to_do(toy_copy())
    _settings(tmp_path / "toy_source", enabled="true")
    with pytest.raises(ContractError, match=f"toy_source is enabled.*{left}"):
        check_nothing_left_to_do(toy_copy())


# --- codes, kinds and our own dates (W10) ------------------------------------------------- #

ZONE = "zone = self.config.schedule.timezone\n"


def _with_a_page(source: RegisteredSource, **body: object) -> RegisteredSource:
    """The source with one more fixture: a page that shows only its current text, read on
    23 December in Amsterdam, when it was still the 22nd in UTC."""
    raw = {
        "schema": "toy-1",
        "id": "TOY-9",
        "version": "TOY-9.5c1f",
        "language": "nl",
        "title": "Een pagina",
        "articles": [{"number": "1", "text": "Speelgoed is rond.", "kind": "rule"}],
        "first_seen": True,
        **body,
    }
    _add_fixture(source.fixtures_dir, "page", "toy-1", {})
    (source.fixtures_dir / "page.raw.json").write_text(json.dumps(raw), encoding="utf-8")
    meta = source.fixtures_dir / "page.meta.json"
    meta.write_text(meta.read_text().replace("2026-12-23T00:00", "2026-12-22T23:30"))
    replay_source(source, update=True)
    return source


def _refusals(source: RegisteredSource) -> list[str]:
    found = []
    for check in CHECKS:
        try:
            check(source)
        except ContractError as error:
            found.append(str(error))
    return found


def test_a_page_with_declared_codes_that_starts_on_its_day_is_good(
    toy_copy: Callable[[], RegisteredSource],
) -> None:
    source = _with_a_page(toy_copy(), extent=["XX-N", "XX-S"])
    assert _refusals(source) == []
    (page,) = (f for f in fixtures_of(source) if f.name == "page")
    document = source.create().parse(page.raw_snapshot())
    assert document.expression.valid_from == date(2026, 12, 23)


@pytest.mark.parametrize(
    ("body", "says"),
    [
        ({"extent": ["XX-N", "XX-E"]}, "page.*extent XX-E"),
        (
            {"articles": [{"number": "1", "text": "Speelgoed is rond.", "extent": ["XX-W"]}]},
            "page.*extent XX-W",
        ),
        (
            {"articles": [{"number": "1", "text": "Speelgoed is rond.", "kind": "other"}]},
            "page.*kind of provision other",
        ),
    ],
)
def test_a_code_that_source_toml_does_not_declare_is_refused(
    toy_copy: Callable[[], RegisteredSource], body: dict[str, object], says: str
) -> None:
    (refusal,) = _refusals(_with_a_page(toy_copy(), **body))
    assert re.search(says, refusal)


def test_a_page_that_starts_on_the_day_of_another_time_zone_is_refused(
    broken: Broken,
) -> None:
    source = _with_a_page(broken(ZONE, 'zone = "UTC"\n', "collector.py"))
    (refusal,) = _refusals(source)
    assert re.search("page.*2026-12-22.*2026-12-23.*Europe/Amsterdam", refusal)
