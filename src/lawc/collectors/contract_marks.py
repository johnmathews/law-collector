"""What the contract asks of a source that publishes besides its reader (W7).

A list of marks with a decision for each, a count and a second reading that share nothing with
the reader, and its hard cases among the fixtures (`lawc.collectors.marks.FileChecks`). That these
exist says little: an empty list, or a check that always says "good", would pass. So the suite
breaks the source's own fixtures and asks whether the source notices.

**The source does not choose the breaks.** It says only how a mark stands around a passage in its
files (`unknown_mark`). The suite takes passages of three words that we show, spread evenly from
the first to the last, and removes and doubles each, once in the text and once in the file. It
invents the names of the unknown marks, and it also gives each known mark such a name, at the
place where the source itself has it: in an element, an attribute or a line of words.

What no test can judge is left to a reviewer: whether a decision is right, whether a reason for a
missing hard case is true, and whether a second reading is a copy of the reader.
"""

import hashlib
import re
import sys
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from importlib.resources import files
from pathlib import Path
from types import CodeType, FrameType
from typing import Any

import lawc
from lawc.collectors import marks
from lawc.collectors.base import DELETED_KEY, NormalizedDocument, NormalizedProvision
from lawc.collectors.countries import KNOWN
from lawc.collectors.marks import Decision, Example, FileChecks, HardCase, close_file, open_file
from lawc.collectors.registry import RegisteredSource
from lawc.runs.replay import fixtures_of
from lawc.runs.text_check import ReadsTwice, second_reader

PLACES = 8
"""So many passages of a fixture are broken in our text, and so many in its file."""
WHOLE = 4
"""So many of its headings, and so many of its provisions."""
FEWEST_PLACES = 3
"""So many passages of all fixtures together must stand in the files word for word."""
TO_DO = "TODO"  # how the template marks what its author has to write
_PASSAGE = re.compile(r"[^\W_]+ [^\W_]+ [^\W_]+")
_LAST_WORD = re.compile(r"[^\W_]+(?=[\W_]*$)")
_EXAMPLE_CODES = re.compile(r"AA|Q[M-Z]|X[A-Z]|ZZ")
"""ISO 3166-1 leaves these codes free: the template and the tests use one of them."""
_OUR_CODE = Path(lawc.__file__).resolve().parent


class ContractError(AssertionError):
    """A source package breaks the collector contract."""


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ContractError(message)


# --- the exceptions ------------------------------------------------------------------ #


@dataclass(frozen=True, slots=True, kw_only=True)
class Exemption:
    """What a source of milestone 1 does not have yet."""

    until: str
    """The units that add it. The last one takes the source off the list."""
    everything: bool = False
    """False: it has a second reading, which is checked, and no decision for each mark."""
    unread: frozenset[str] = frozenset()
    """The schema versions that its second reading cannot read."""
    hard_cases: Mapping[HardCase, Example | str] = field(default_factory=dict)
    unknown_mark: str = ""


EXEMPT: Mapping[str, Exemption] = {
    "nl_bwb": Exemption(until="W87, W93", everything=True),
    "nl_op": Exemption(until="W87, W93", everything=True),
    "eu_cellar": Exemption(
        until="W93",
        unread=frozenset({"xhtml"}),
        hard_cases={
            HardCase.DELETION: Example("deleted_annex_consolidation_en", 'ACTION="DELETED"'),
            HardCase.TABLE: Example("names_moved_regulation_en", "TBL"),
            HardCase.FORMULA: Example("deleted_annex_consolidation_en", "FORMULA"),
            HardCase.ANNEX: Example("formex03_regulation_en", "ANNEX"),
        },
        unknown_mark="<{name}>{passage}</{name}>",
    ),
}
"""The sources that published before W7, by name. No source is added: a test pins the list."""


@dataclass(frozen=True, slots=True)
class _Checked:
    """What the suite uses of a source, whether it has its whole `FileChecks` or not."""

    reader: ReadsTwice
    decisions: FileChecks | None
    hard_cases: Mapping[HardCase, Example | str]
    unknown_mark: str
    open: Callable[[bytes], Mapping[str, bytes]] = open_file
    close: Callable[[Mapping[str, bytes]], bytes] = close_file
    unread: frozenset[str] = frozenset()


def _checked(source: RegisteredSource) -> _Checked | None:
    """None for a source that is free of these rules: it publishes nothing, or is exempt."""
    exempt = EXEMPT.get(source.key)
    if not source.config.is_public or (exempt is not None and exempt.everything):
        return None
    checks, reader = source.collector_class.checks, second_reader(source)
    if exempt is not None and reader is not None:
        return _Checked(
            reader, checks, exempt.hard_cases, exempt.unknown_mark, unread=exempt.unread
        )
    if checks is None:
        msg = (
            f"{source.key} publishes, so its collector class needs `checks` "
            "(lawc.collectors.marks.FileChecks): a decision for every mark in its files, a count "
            "of them and a second reading. See docs/collectors.md §5.1"
        )
        raise ContractError(msg)
    return _Checked(
        checks, checks, checks.hard_cases, checks.unknown_mark, checks.open, checks.close
    )


# --- the country ------------------------------------------------------------------------ #


def check_country(source: RegisteredSource) -> None:
    """The jurisdiction is a country with a name and a time zone, or the API would not know which
    version of a law is in force today."""
    config = source.config
    code, name, zone = config.jurisdiction, config.about.country, config.schedule.timezone
    if code in KNOWN:
        known = KNOWN[code].name
        require(name == known, f"[about].country of {code} is {known!r}, not {name!r}")
        return
    if _EXAMPLE_CODES.fullmatch(code):
        msg = f"jurisdiction {code} is only for examples, so this source cannot be enabled"
        require(not config.enabled, msg)
        return
    zones = _zones_of(code)
    msg = f"jurisdiction {code!r} is no country code of ISO 3166-1, and not EU"
    require(bool(zones), msg)
    require(_is_written(name), f"[about].country needs the name of {code} in English")
    msg = f"[schedule].timezone is {zone}, and the time zone of {code} is {' or '.join(zones)}"
    require(zone in zones, msg)


def _zones_of(code: str) -> list[str]:
    """The time zones of a country in the time zone database: code, place, name, comment."""
    table = (files("tzdata.zoneinfo") / "zone.tab").read_text(encoding="utf-8")
    rows = (line.split("\t") for line in table.splitlines() if not line.startswith("#"))
    return [row[2] for row in rows if row[0] == code]


def _is_written(text: str) -> bool:
    return bool(text.strip()) and not text.strip().startswith(TO_DO)


# --- the fixtures ----------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class _File:
    """A fixture that parses."""

    name: str
    body: bytes
    document: NormalizedDocument

    @property
    def deleted(self) -> Collection[str]:
        """The provisions whose text is a line of our own."""
        deleted = self.document.expression.metadata.get(DELETED_KEY)
        return deleted if isinstance(deleted, dict) else ()


def _files_of(source: RegisteredSource) -> Iterator[_File]:
    collector = source.create()
    for fixture in fixtures_of(source):
        expected = fixture.expected()
        if not (isinstance(expected, dict) and "parse_error" in expected):
            raw = fixture.raw_snapshot()
            yield _File(fixture.name, raw.body, collector.parse(raw))


# --- the list and the hard cases --------------------------------------------------------- #


def check_marks(source: RegisteredSource) -> None:
    """Each mark of each fixture has a decision, and each hard case a fixture or a reason."""
    if (checked := _checked(source)) is None:
        return
    decisions = checked.decisions
    if decisions is not None:
        require(bool(decisions.marks), f"the list of marks is empty: {source.key} decides nothing")
        odd = sorted(n for n, what in decisions.marks.items() if not isinstance(what, Decision))
        require(not odd, f"the decision for {odd} is no Decision: show, leave out or refuse")
        for file in _files_of(source):
            try:
                decisions.check(decisions.count_marks(file.body))
            except marks.UnknownMarkError as error:
                msg = f"fixture {file.name} parses, and would not be read in a run: {error}"
                raise ContractError(msg) from error
    _check_hard_cases(source, checked)


def _check_hard_cases(source: RegisteredSource, checked: _Checked) -> None:
    bodies = {fixture.name: fixture.raw_snapshot().body for fixture in fixtures_of(source)}
    decisions = checked.decisions
    used: dict[str, HardCase] = {}
    for case in HardCase:
        example = checked.hard_cases.get(case, "")
        if isinstance(example, str):
            fine = _is_written(example) or _is_example(source, example)
            msg = f"hard_cases needs {case}: a fixture of one, or the reason why there is none"
            require(fine, msg)
            continue
        fixture, mark = example.fixture, example.mark
        require(fixture in bodies, f"the fixture for {case} does not exist: {fixture}")
        body = bodies[fixture]
        there = any(mark.encode() in file for file in checked.open(body).values())
        if decisions is not None:
            there = decisions.count_marks(body).get(mark, 0) > 0
        require(there, f"the fixture for {case}, {fixture}, does not have the mark {mark!r}")
        msg = f"{mark!r} stands for two hard cases: {used.get(mark)} and {case}"
        require(used.setdefault(mark, case) is case, msg)
        if case is HardCase.DELETION and decisions is not None:
            msg = f"{case} is marked by {mark!r}, which is shown: what was deleted is not shown"
            require(decisions.marks.get(mark) is not Decision.SHOW, msg)


def _is_example(source: RegisteredSource, text: str) -> bool:
    """`lawc new-source` gives a package that passes, until it says which country it is for."""
    return bool(text.strip()) and _EXAMPLE_CODES.fullmatch(source.config.jurisdiction) is not None


# --- the second reading ------------------------------------------------------------------- #


def check_second_reading(source: RegisteredSource) -> None:
    """The second reading finds no fault in any fixture, and shares no code with the reader."""
    if (checked := _checked(source)) is None:
        return
    own = (source.path, _OUR_CODE)
    with _CodeThatRan(own) as of_the_reader:
        read = list(_files_of(source))
    with _CodeThatRan(own) as of_the_checks:
        for file in read:
            if file.document.expression.schema_version in checked.unread:
                continue
            try:
                checked.reader.unknown_names(file.body)
                compared = checked.reader.second_reading(
                    file.body, file.document.provisions, file.deleted
                )
            except Exception as error:
                msg = f"fixture {file.name}: the count or the second reading raised {error!r}"
                raise ContractError(msg) from error
            if compared is None:
                msg = f"fixture {file.name}: no second reading for this kind of file"
                raise ContractError(msg)
            msg = f"fixture {file.name}: the second reading finds {compared.kinds} in a good text"
            require(not compared.kinds, f"{msg}: {compared.sample}")
    shared = sorted({code.co_qualname for code in of_the_reader.ran & of_the_checks.ran})
    msg = f"the count or the second reading uses code of the reader: {', '.join(shared)}"
    require(not shared, msg)


class _CodeThatRan:
    """Every function of the source or of `lawc` that is called in the block. Those of
    `lawc.collectors.marks` are there for both."""

    def __init__(self, directories: Sequence[Path]) -> None:
        self.ran: set[CodeType] = set()
        self._within = tuple(f"{directory}/" for directory in directories)

    def __enter__(self) -> "_CodeThatRan":
        self._before = sys.getprofile()
        sys.setprofile(self._note)
        return self

    def __exit__(self, *_: object) -> None:
        sys.setprofile(self._before)

    def _note(self, frame: FrameType, event: str, _argument: Any) -> None:
        code = frame.f_code
        ours = code.co_filename.startswith(self._within)
        if event == "call" and ours and code.co_filename not in {marks.__file__, __file__}:
            self.ran.add(code)


# --- broken on purpose ---------------------------------------------------------------------- #


_CHANGES: Mapping[str, Callable[[str], str]] = {
    "removed": lambda passage: "",
    "doubled": lambda passage: f"{passage} {passage}",
}


def check_broken_files(source: RegisteredSource) -> None:
    """The source notices a passage that is removed or doubled, and a mark that nobody knows."""
    if (checked := _checked(source)) is None:
        return
    fits = {"{name}", "{passage}"} <= set(re.findall(r"\{\w+\}", checked.unknown_mark))
    require(fits, "unknown_mark must have {name} and {passage}, as the source's files write them")
    read = [
        file
        for file in _files_of(source)
        if file.document.expression.schema_version not in checked.unread
    ]
    for file in read:
        _break_the_text(checked, file)
    in_files = sum(_break_the_file(checked, file) for file in read)
    msg = (
        f"only {in_files} passages of the fixtures stand word for word in the files, and "
        f"{FEWEST_PLACES} are needed: longer fixtures, or `open` and `close` if the text is packed"
    )
    require(in_files >= FEWEST_PLACES, msg)
    for file in read:
        _rename_the_marks(checked, file)


def _break_the_text(checked: _Checked, file: _File) -> None:
    provisions = file.document.provisions
    ours = [(index, unit) for index, unit in enumerate(provisions) if unit.path not in file.deleted]
    headings = [(index, "heading", unit.heading) for index, unit in ours if unit.heading]
    texts = [(i, "text", passage) for i, unit in ours for passage in _PASSAGE.findall(unit.text)]
    for index, of, passage in [*_spread(headings, WHOLE), *_spread(texts)]:
        unit = provisions[index]
        for what, change in _CHANGES.items():
            text = getattr(unit, of).replace(passage, change(passage), 1)
            shown = [*provisions]
            shown[index] = unit.model_copy(update={of: text})
            _must_notice(checked, file, f"{passage!r} {what} in the {of} of {unit.path}", shown)
    for index in _spread([index for index, unit in ours if unit.text.strip()], WHOLE):
        unit, before, after = provisions[index], provisions[:index], provisions[index + 1 :]
        _must_notice(checked, file, f"{unit.path} removed", [*before, *after])
        _must_notice(checked, file, f"{unit.path} doubled", [*before, unit, unit, *after])


def _break_the_file(checked: _Checked, file: _File) -> int:
    """Break the passages that stand once in the file and once in our text. How many there are."""
    opened = {name: body for name, body in checked.open(file.body).items() if body}
    shown = "\n".join(
        text for unit in file.document.provisions for text in (unit.heading or "", unit.text)
    )
    # In the order of our text. Only a passage that stands once can say where it is. The title of
    # a document often stands a second time among the data of its file, which is no text.
    title = " ".join((file.document.expression.title or "").split())
    places = [
        (name, passage.encode())
        for passage in dict.fromkeys(_PASSAGE.findall(shown))
        if shown.count(passage) == 1
        and passage not in title
        and sum(body.count(passage.encode()) for body in opened.values()) == 1
        for name, body in opened.items()
        if passage.encode() in body
    ]
    places = _spread(places)
    like = next(iter(checked.decisions.marks), "") if checked.decisions is not None else ""
    for number, (name, passage) in enumerate(places):
        before, _, after = opened[name].partition(passage)
        for what, change in _CHANGES.items():
            body = before + change(passage.decode()).encode() + after
            packed = checked.close({**opened, name: body})
            _must_notice(checked, file, f"{passage.decode()!r} {what} in the file", body=packed)
        invented = _invented(f"{file.name} {number}", like)
        mark = checked.unknown_mark.replace("{name}", invented)
        once = mark.replace("{passage}", passage.decode()).encode()
        for count, put_in in ((1, once), (2, once + b" " + once)):
            packed = checked.close({**opened, name: before + put_in + after})
            times = "once" if count == 1 else "twice"
            _must_count(checked, file, invented, count, f"put in {times}", packed)
    return len(places)


def _rename_the_marks(checked: _Checked, file: _File) -> None:
    """Give each mark of the file a name that nobody knows, where the file has it: the count may
    know the marks by their name, but not find them by it."""
    if checked.decisions is None:
        return
    opened = checked.open(file.body)
    for mark, count in checked.decisions.count_marks(file.body).items():
        if not count:
            continue
        found = _LAST_WORD.search(mark)
        if found is None:
            continue
        invented = _invented(f"{file.name} {mark}", found.group())
        name = mark[: found.start()] + invented + mark[found.end() :]
        here = re.compile(rf"(?<![^\W_]){re.escape(mark)}(?![^\W_])".encode())
        renamed = {path: here.sub(name.encode(), body) for path, body in opened.items()}
        msg = f"fixture {file.name} has the mark {mark!r}, and its file does not have that name"
        require(renamed != dict(opened), f"{msg}: name a mark as the file does")
        packed = checked.close(renamed)
        _must_count(checked, file, invented, count, f"in the place of {mark!r}", packed)


def _spread[T](places: Sequence[T], most: int = PLACES) -> list[T]:
    """At most so many of them, evenly, with the first and the last."""
    if len(places) <= most:
        return list(places)
    return [places[round(i * (len(places) - 1) / (most - 1))] for i in range(most)]


def _invented(seed: str, like: str) -> str:
    """A name that no list has, the same each time, with capitals where `like` has them."""
    digest = hashlib.sha256(seed.encode()).hexdigest()[:8]
    name = "zq" + "".join(chr(ord("a") + int(digit, 16)) for digit in digest)
    if like.isupper():
        return name.upper()
    return name.capitalize() if like[:1].isupper() else name


def _must_notice(
    checked: _Checked,
    file: _File,
    what: str,
    shown: Sequence[NormalizedProvision] | None = None,
    *,
    body: bytes | None = None,
) -> None:
    """A check that fails on a broken file has noticed it: the run writes that down too."""
    units = file.document.provisions if shown is None else shown
    try:
        compared = checked.reader.second_reading(body or file.body, units, file.deleted)
    except Exception:
        return
    noticed = compared is not None and bool(compared.kinds)
    require(noticed, f"fixture {file.name}: the second reading does not notice {what}")


def _must_count(
    checked: _Checked, file: _File, invented: str, count: int, what: str, body: bytes
) -> None:
    try:
        counted = checked.reader.unknown_names(body)
    except Exception:  # the run does not read such a file either
        return
    found = sum(n for name, n in counted.items() if invented in name)
    msg = f"fixture {file.name}: an unknown mark {invented!r}, {what}, is counted {found} times"
    require(found == count, f"{msg}, not {count}")
