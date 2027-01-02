"""What the contract asks of a source that publishes besides its reader (W7).

A list of marks with a decision for each, a count and a second reading that share nothing with
the reader, and its hard cases among the fixtures (`lawc.collectors.marks.FileChecks`). That these
exist says little: an empty list, or a check that always says "good", would pass. So the suite
breaks the source's own fixtures and asks whether the source notices.

**The source does not choose the breaks.** It says only how a mark stands around a passage in its
files (`unknown_mark`). The suite takes passages of three words that we show, spread evenly from
the first to the last, and removes and doubles each, once in the text and once in the file. In our
text it also puts other words in place of some, turns words round, and gives two provisions each
other's number. It invents the names of the unknown marks, and it also gives each known mark such a
name, at the place where the source itself has it: in an element, an attribute or a line of words.
It puts each mark that is left out around text that is shown. And it asks for the same text on
another day, where the file has the wording of both; if the source states no first day, the reader
has to show the wording of the day on which the file was retrieved.

The places in a file are those from which the reader takes our text. It is asked once for each
fixture, with a word more in each place.

**An error is no answer.** A count or a second reading that fails on a broken file has not said
what is wrong with the text, so the source is refused.

What no test can judge is left to a reviewer: whether a decision is right, whether a reason for a
missing hard case is true, and whether a second reading is a copy of the reader.
"""

import functools
import gc
import hashlib
import re
import sys
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time
from importlib.resources import files
from pathlib import Path
from types import CodeType, FrameType, FunctionType
from typing import Any
from zoneinfo import ZoneInfo

import lawc
from lawc.collectors import marks
from lawc.collectors.base import (
    DELETED_KEY,
    NormalizedDocument,
    NormalizedProvision,
    RawSnapshot,
)
from lawc.collectors.countries import KNOWN
from lawc.collectors.marks import (
    Decision,
    Example,
    FileChecks,
    HardCase,
    close_file,
    day_of,
    open_file,
)
from lawc.collectors.registry import RegisteredSource
from lawc.runs.replay import fixtures_of
from lawc.runs.text_check import ReadsTwice, second_reader

PLACES = 8
"""So many passages of a fixture are broken in our text, and so many in its file."""
WHOLE = 4
"""So many of its headings, and so many of its provisions."""
FEW = 3
"""So many passages get other words, so many get their words turned round, and so many provisions
get another number. Each costs a second reading of the whole file."""
TRIED = 4 * PLACES
"""So many places in a file are looked at, to find those that can be broken."""
LONG_AGO, FAR_AHEAD = date(1900, 1, 1), date(2999, 12, 31)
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
            HardCase.WORDINGS: "a consolidated text has one file for each date, with one wording",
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
    other_forms: Mapping[str, str] = field(default_factory=dict)
    open: Callable[[bytes], Mapping[str, bytes]] = open_file
    close: Callable[[Mapping[str, bytes]], bytes] = close_file
    unread: frozenset[str] = frozenset()

    @property
    def left_out(self) -> list[str]:
        """The marks whose text is never shown."""
        listed = self.decisions.marks.items() if self.decisions is not None else ()
        return [name for name, decision in listed if decision is Decision.LEAVE_OUT]


def _checked(source: RegisteredSource) -> _Checked | None:
    """None for a source that is free of these rules: it publishes nothing, or is exempt."""
    exempt = EXEMPT.get(source.key)
    if not source.config.is_public:
        return None
    checks, reader = source.collector_class.checks, second_reader(source)
    if hasattr(source.collector_class, "second_reading") and (exempt is None or exempt.everything):
        msg = (
            f"the collector class of {source.key} has a `second_reading` of its own, beside "
            "`checks` or in place of it: only that in `checks` is tested"
        )
        raise ContractError(msg)
    if exempt is not None and exempt.everything:
        return None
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
        checks,
        checks,
        checks.hard_cases,
        checks.unknown_mark,
        checks.other_forms,
        checks.open,
        checks.close,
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
    raw: RawSnapshot
    document: NormalizedDocument
    timezone: str
    parse: Callable[[RawSnapshot], NormalizedDocument]

    @property
    def body(self) -> bytes:
        return self.raw.body

    @property
    def deleted(self) -> Collection[str]:
        """The provisions whose text is a line of our own."""
        deleted = self.document.expression.metadata.get(DELETED_KEY)
        return deleted if isinstance(deleted, dict) else ()

    @property
    def on(self) -> date:
        """The day that a run gives the second reading."""
        version = self.document.expression
        return day_of(
            version.valid_from,
            version.retrieved_at,
            source_declared=version.source_declared,
            timezone=self.timezone,
        )

    def with_body(self, body: bytes) -> "_File":
        """What the reader makes of a changed file."""
        changed = replace(self.raw, body=body, sha256=hashlib.sha256(body).hexdigest())
        return replace(self, raw=changed, document=self.parse(changed))

    def retrieved_on(self, day: date) -> "_File":
        """What the reader makes of the same file, had it been retrieved on another day."""
        noon = datetime.combine(day, time(12), ZoneInfo(self.timezone))
        later = replace(self.raw, retrieved_at=noon)
        return replace(self, raw=later, document=self.parse(later))


def _files_of(source: RegisteredSource) -> Iterator[_File]:
    collector = source.create()
    for fixture in fixtures_of(source):
        expected = fixture.expected()
        if not (isinstance(expected, dict) and "parse_error" in expected):
            raw = fixture.raw_snapshot()
            zone = source.config.schedule.timezone
            yield _File(fixture.name, raw, collector.parse(raw), zone, collector.parse)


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
        if case is HardCase.WORDINGS and decisions is not None:
            msg = f"{mark!r} marks {case}, so its text is shown on some days: decide `show` for it"
            require(decisions.marks.get(mark) is Decision.SHOW, msg)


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
                    file.body, file.document.provisions, file.deleted, on=file.on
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
    `lawc.collectors.marks` are there for both.

    A function behind `functools.cache` does not run again for what it was asked before, and its
    wrapper, which is no Python code, is not seen either. So the calls that each cache counts are
    compared. A wrapper of another package shows the function that it holds."""

    def __init__(self, directories: Sequence[Path]) -> None:
        self.ran: set[CodeType] = set()
        self._within = tuple(f"{directory}/" for directory in directories)

    def __enter__(self) -> "_CodeThatRan":
        self._asked = {id(cached): _times_asked(cached) for cached in _caches()}
        self._before = sys.getprofile()
        sys.setprofile(self._note)
        return self

    def __exit__(self, *_: object) -> None:
        sys.setprofile(self._before)
        for cached in _caches():
            if _times_asked(cached) != self._asked.get(id(cached), 0):
                self._add(_innermost(cached))

    def _add(self, code: CodeType | None) -> None:
        if (
            code is not None
            and code.co_filename.startswith(self._within)
            and code.co_filename not in {marks.__file__, __file__}
        ):
            self.ran.add(code)

    def _note(self, frame: FrameType, event: str, _argument: Any) -> None:
        if event != "call":
            return
        code = frame.f_code
        self._add(code)
        if code.co_freevars and not code.co_filename.startswith(self._within):
            held = frame.f_locals
            for name in code.co_freevars:
                self._add(_innermost(held.get(name)))


_Cached = type(functools.cache(_is_written))


def _caches() -> Iterator[Any]:
    return (thing for thing in gc.get_objects() if type(thing) is _Cached)


def _times_asked(cached: Any) -> int:
    info = cached.cache_info()
    return int(info.hits + info.misses)


def _innermost(function: object) -> CodeType | None:
    """The code of a function, under everything that is wrapped around it."""
    for _ in range(20):
        if isinstance(function, functools.partial):
            function = function.func
        elif (wrapped := getattr(function, "__wrapped__", None)) is not None:
            function = wrapped
        else:
            break
    return function.__code__ if isinstance(function, FunctionType) else None


# --- broken on purpose ---------------------------------------------------------------------- #


_CHANGES: Mapping[str, Callable[[str], str]] = {
    "removed": lambda passage: "",
    "doubled": lambda passage: f"{passage} {passage}",
}


def _other_words(passage: str) -> str:
    return " ".join(_invented(word, word) for word in passage.split())


def _turned_round(passage: str) -> str:
    """The first two words change places, or the last two if those are the same word."""
    first, second, third = passage.split()
    return f"{second} {first} {third}" if first != second else f"{first} {third} {second}"


def check_broken_files(source: RegisteredSource) -> None:
    """The source notices what is wrong in a text or a file that the suite broke: see above."""
    if (checked := _checked(source)) is None:
        return
    fits = {"{name}", "{passage}"} <= set(re.findall(r"\{\w+\}", checked.unknown_mark))
    require(fits, "unknown_mark must have {name} and {passage}, as the source's files write them")
    for mark, form in checked.other_forms.items():
        msg = f"other_forms is for the marks that are left out, with {{passage}}: {mark!r}"
        require(mark in checked.left_out and "{passage}" in form, msg)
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
    _change_the_day(checked, read)


def _break_the_text(checked: _Checked, file: _File) -> None:
    provisions = file.document.provisions
    ours = [(index, unit) for index, unit in enumerate(provisions) if unit.path not in file.deleted]
    headings = [(index, "heading", unit.heading) for index, unit in ours if unit.heading]
    texts = [(i, "text", passage) for i, unit in ours for passage in _PASSAGE.findall(unit.text)]
    titles = [(i, of, words) for i, of, head in headings for words in _PASSAGE.findall(head)]
    passages = sorted(titles + texts, key=lambda place: place[0])
    breaks = [
        *((place, what) for place in _spread(headings, WHOLE) for what in _CHANGES.items()),
        *((place, what) for place in _spread(texts) for what in _CHANGES.items()),
        *((place, ("with other words", _other_words)) for place in _spread(passages, FEW)),
        *(
            (place, ("with its words turned round", _turned_round))
            for place in _spread([p for p in passages if _turned_round(p[2]) != p[2]], FEW)
        ),
    ]
    for (index, of, passage), (what, change) in breaks:
        unit = provisions[index]
        text = getattr(unit, of).replace(passage, change(passage), 1)
        shown = [*provisions]
        shown[index] = unit.model_copy(update={of: text})
        _must_notice(checked, file, f"{passage!r} {what} in the {of} of {unit.path}", shown)
    for index in _spread([index for index, unit in ours if unit.text.strip()], WHOLE):
        unit, before, after = provisions[index], provisions[:index], provisions[index + 1 :]
        _must_notice(checked, file, f"{unit.path} removed", [*before, *after])
        _must_notice(checked, file, f"{unit.path} doubled", [*before, unit, unit, *after])
    _mix_up_the_numbers(checked, file, [index for index, unit in ours if unit.number])


def _mix_up_the_numbers(checked: _Checked, file: _File, numbered: Sequence[int]) -> None:
    """Two provisions get each other's number, so that each number is still there. One that has no
    other beside it gets a number that the file does not have."""
    provisions = file.document.provisions
    for index in _spread(numbered, FEW):
        unit, shown = provisions[index], [*provisions]
        others = (i for i in numbered if provisions[i].number != unit.number)
        other = min(others, key=lambda i: abs(i - index), default=None)
        number = f"{unit.number}7" if other is None else provisions[other].number
        shown[index] = unit.model_copy(update={"number": number})
        if other is not None:
            shown[other] = provisions[other].model_copy(update={"number": unit.number})
        what = f"that {unit.path} has the number {number!r} in place of {unit.number!r}"
        _must_notice(checked, file, what, shown)


def _break_the_file(checked: _Checked, file: _File) -> int:
    """Break the passages that stand once in the file and once in our text. How many there are."""
    opened = {name: body for name, body in checked.open(file.body).items() if body}
    packed = checked.close(opened)
    if packed != file.body:
        kinds = _compared(checked, file, "its own file, opened and closed", body=packed)
        msg = f"fixture {file.name}: `close` does not give back the file that `open` opened"
        require(kinds == {}, f"{msg}: the second reading finds {kinds}")
    places = _places(checked, file, opened)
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
    _hide_what_is_shown(checked, file, opened, places)
    return len(places)


def _places(checked: _Checked, file: _File, opened: Mapping[str, bytes]) -> list[tuple[str, bytes]]:
    """Where the file can be broken, in the order of our text: a file in it, and a passage. Only a
    passage that stands there once says where it is, and no mark can stand inside a tag."""
    has_tags = checked.unknown_mark.lstrip().startswith("<")
    places = [
        (name, passage.encode())
        for passage in dict.fromkeys(_PASSAGE.findall(_shown(file)))
        if sum(body.count(passage.encode()) for body in opened.values()) == 1
        for name, body in opened.items()
        if passage.encode() in body
        and not (has_tags and _is_in_a_tag(body, body.index(passage.encode())))
    ]
    return _spread(_from_which_we_read(checked, file, opened, _spread(places, TRIED)))


def _shown(file: _File) -> str:
    units = file.document.provisions
    return "\n".join(text for unit in units for text in (unit.heading or "", unit.text))


def _from_which_we_read(
    checked: _Checked, file: _File, opened: Mapping[str, bytes], places: list[tuple[str, bytes]]
) -> list[tuple[str, bytes]]:
    """Those of the places from which the reader takes our text. Words that we show can have a link
    or a line break between them in the file, and stand without one where we do not show them: in
    the wording of another day, in a title among the data. Breaking them there breaks nothing. How
    they look does not say where that is, so each place gets a word of its own and the reader is
    asked which of these words we show now. A place whose word it cannot read is one that matters.
    """
    changed, added = dict(opened), {}
    for name, passage in places:
        first, rest = passage.split(b" ", 1)
        added[passage] = _invented(passage.decode(), "")
        with_it = b" ".join((first, added[passage].encode(), rest))
        changed[name] = changed[name].replace(passage, with_it)
    try:
        ours = _shown(file.with_body(checked.close(changed)))
    except Exception:
        if len(places) < 2:
            return places
        half = len(places) // 2
        return [
            place
            for some in (places[:half], places[half:])
            for place in _from_which_we_read(checked, file, opened, some)
        ]
    return [(name, passage) for name, passage in places if added[passage] in ours]


def _is_in_a_tag(body: bytes, place: int) -> bool:
    return body.rfind(b"<", 0, place) > body.rfind(b">", 0, place)


def _hide_what_is_shown(
    checked: _Checked, file: _File, opened: Mapping[str, bytes], places: Sequence[tuple[str, bytes]]
) -> None:
    """Put each mark that is left out around text that is shown, so that our text has too much. A
    second reading that shows what such a mark holds makes the same mistake as the reader, and
    nobody would see it: 47,052 texts had what was deleted. Each mark gets a place, and each place a
    mark."""
    left_out = checked.left_out
    if checked.decisions is None or not left_out or not places:
        return
    counted = checked.decisions.count_marks(file.body)
    for number in range(max(len(places), len(left_out))):
        mark, (name, passage) = left_out[number % len(left_out)], places[number % len(places)]
        form = checked.other_forms.get(mark, checked.unknown_mark.replace("{name}", mark))
        before, _, after = opened[name].partition(passage)
        put_in = form.replace("{passage}", passage.decode()).encode()
        packed = checked.close({**opened, name: before + put_in + after})
        what = f"{mark!r}, a mark that is left out, put around {passage.decode()!r}"
        now = _counted(checked, file, what, packed, checked.decisions.count_marks)
        msg = f"fixture {file.name}: the count does not see {what}"
        stands = now.get(mark, 0) > counted.get(mark, 0)
        require(stands, f"{msg}. If it stands in another way in the files, say so in other_forms")
        _must_notice(
            checked,
            file,
            f"{what}. If its text is shown on some days, or it never has text, decide `show`",
            body=packed,
        )


def _change_the_day(checked: _Checked, read: Sequence[_File]) -> None:
    """Where a file has two wordings, the text of one day is wrong on another: long ago, or far
    ahead. A second reading that does not ask for the day calls both right.

    And where the source states no first day, the reader has to follow the day on which the file was
    retrieved. One that takes a day of its own shows the old wording for ever."""
    example = checked.hard_cases.get(HardCase.WORDINGS)
    if not isinstance(example, Example):
        return
    case = f"fixture {example.fixture} is {HardCase.WORDINGS}"
    file = next((file for file in read if file.name == example.fixture), None)
    if file is None:
        msg = f"{case}, and it does not parse"
        raise ContractError(msg)
    noticed = [_compared(checked, file, f"its text on {d}", on=d) for d in (LONG_AGO, FAR_AHEAD)]
    msg = (
        f"{case}, and the second reading calls our text right on {LONG_AGO}, on {file.on} and on "
        f"{FAR_AHEAD}: it does not use `on`"
    )
    require(any(noticed), msg)
    if file.document.expression.source_declared:
        return
    errors: list[Exception] = []
    for day in (LONG_AGO, FAR_AHEAD):
        try:
            then = file.retrieved_on(day)
        except Exception as error:  # such as a last day that is before this one
            errors.append(error)
            continue
        kinds = _compared(checked, then, f"its text if it is retrieved on {day}")
        msg = (
            f"{case}, and the source states no first day (`source_declared` is false). Retrieved "
            f"on {day}, the reader does not show the wording of that day, but {kinds}: take it "
            "from lawc.collectors.marks.day_of"
        )
        require(kinds == {}, msg)
    msg = (
        f"{case}, and the reader fails when it is retrieved on {LONG_AGO} or {FAR_AHEAD}: {errors}"
    )
    require(len(errors) < 2, msg)


def _rename_the_marks(checked: _Checked, file: _File) -> None:
    """Give each mark of the file a name that nobody knows, where the file has it: the count may
    know the marks by their name, but not find them by it."""
    if checked.decisions is None:
        return
    for mark, count in checked.decisions.count_marks(file.body).items():
        found = _LAST_WORD.search(mark)
        if not count or found is None:
            continue
        invented = _invented(f"{file.name} {mark}", found.group())
        name = mark[: found.start()] + invented + mark[found.end() :]
        refused: list[ContractError] = []
        for packed in _with_another_name(checked, file, mark, name):
            try:
                _must_count(checked, file, invented, count, f"in the place of {mark!r}", packed)
                break
            except ContractError as error:
                refused.append(error)
        else:
            msg = f"fixture {file.name} has the mark {mark!r}, and its file does not have that name"
            require(bool(refused), f"{msg}: name a mark as the file does")
            raise refused[0]


def _with_another_name(checked: _Checked, file: _File, mark: str, name: str) -> Iterator[bytes]:
    """The file with another name for one of its marks: in every place, and then only where it
    stands as in `unknown_mark`. A field around the text can have the name of an element, such as
    `{"body": "<body>..."}`, and without that field nothing can be read."""
    opened = checked.open(file.body)
    begins = {part.rpartition("{passage}")[2] for part in checked.unknown_mark.split("{name}")[:-1]}
    as_put_in = "|".join(re.escape(begin) for begin in sorted(begins) if begin)
    for begin in (r"(?<![^\W_])", f"(?:{as_put_in})" if as_put_in else None):
        if begin is not None:
            here = re.compile(rf"({begin}){re.escape(mark)}(?![^\W_])".encode())
            new = rb"\g<1>" + name.encode().replace(b"\\", rb"\\")
            renamed = {path: here.sub(new, body) for path, body in opened.items()}
            if renamed != dict(opened):
                yield checked.close(renamed)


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


def _compared(
    checked: _Checked,
    file: _File,
    what: str,
    shown: Sequence[NormalizedProvision] | None = None,
    *,
    body: bytes | None = None,
    on: date | None = None,
) -> dict[str, int] | None:
    """The kinds of difference that the second reading finds; None when it does not read the file.
    One that fails finds nothing: the run would write down that the check has a fault, and nobody
    would know that the text is wrong."""
    units = file.document.provisions if shown is None else shown
    try:
        found = checked.reader.second_reading(
            file.body if body is None else body, units, file.deleted, on=on or file.on
        )
        return None if found is None else dict(found.kinds)
    except Exception as error:
        msg = f"fixture {file.name}: the second reading fails on {what}: {error!r}"
        raise ContractError(msg) from error


def _must_notice(
    checked: _Checked,
    file: _File,
    what: str,
    shown: Sequence[NormalizedProvision] | None = None,
    *,
    body: bytes | None = None,
) -> None:
    noticed = bool(_compared(checked, file, what, shown, body=body))
    require(noticed, f"fixture {file.name}: the second reading does not notice {what}")


def _counted(
    checked: _Checked,
    file: _File,
    what: str,
    body: bytes,
    count: Callable[[bytes], Mapping[str, int]],
) -> Mapping[str, int]:
    try:
        return count(body)
    except Exception as error:
        msg = f"fixture {file.name}: the count fails on {what}: {error!r}"
        raise ContractError(msg) from error


def _must_count(
    checked: _Checked, file: _File, invented: str, count: int, what: str, body: bytes
) -> None:
    what = f"an unknown mark {invented!r}, {what}"
    counted = _counted(checked, file, what, body, checked.reader.unknown_names)
    found = sum(n for name, n in counted.items() if invented in name)
    msg = f"fixture {file.name}: {what}, is counted {found} times"
    require(found == count, f"{msg}, not {count}")
