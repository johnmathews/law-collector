"""Files with the wordings of more than one day, and where the contract suite can break a file.

The sources here are copies of `page_source` and `toy_source`. A good one has to pass, whatever a
page looks like, and one whose text follows a day of its own has to be refused.
"""

from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from lawc.collectors import contract_marks
from lawc.collectors.base import ParseError
from lawc.collectors.contract import (
    CHECKS,
    ContractError,
    check_broken_files,
    check_golden_replay,
    check_second_reading,
)
from lawc.collectors.contract_marks import PLACES, _from_which_we_read, _places
from lawc.collectors.registry import RegisteredSource

type Copy = Callable[[], RegisteredSource]

SHOWN = 'The new fare is nine crowns for <a href="/12">every</a> passenger.'
MADE = "        provisions = []\n"
"""In the reader, after it took the day."""


def _edit(path: Path, *pairs: tuple[str, str]) -> None:
    text = path.read_bytes()
    for old, new in pairs:
        assert text.count(old.encode("latin-1")) == 1, f"{old!r} is not once in {path.name}"
        text = text.replace(old.encode("latin-1"), new.encode("latin-1"))
    path.write_bytes(text)


def _came_on(page: Path, day: str) -> None:
    meta = page / "fixtures" / "ferries.meta.json"
    _edit(meta, ("2026-12-31T23:30:00+00:00", f"{day}T03:00:00+00:00"))


@pytest.fixture
def page(tmp_path: Path) -> Path:
    """Where `page_copy` has its copy."""
    return tmp_path / "page_source"


# --- the day whose wording is the right one ----------------------------------------------- #


@pytest.mark.parametrize(
    ("guess", "came", "day"),
    [("2020, 1, 1", "2026-12-14", "2999-12-31"), ("2500, 1, 1", "2027-01-14", "1900-01-01")],
    ids=["long before", "far ahead"],
)
def test_a_reader_with_a_first_day_of_its_own_is_refused(
    page_copy: Copy, page: Path, guess: str, came: str, day: str
) -> None:
    """The source states no first day. Until the day of the new wording nothing is wrong, neither
    in the text nor in the second reading; after it the old one would be published for ever."""
    _edit(page / "collector.py", (MADE, f"        on = on if first else date({guess})\n{MADE}"))
    _came_on(page, came)
    source = page_copy()
    check_second_reading(source)
    with pytest.raises(ContractError, match=f"Retrieved on {day}, the reader does not show"):
        check_broken_files(source)


def test_a_reader_that_takes_the_day_in_utc_is_refused(page_copy: Copy, page: Path) -> None:
    """The page came at half past midnight of the day on which the new wording starts."""
    _edit(
        page / "collector.py",
        (MADE, f"        on = on if first else raw.retrieved_at.date()\n{MADE}"),
    )
    with pytest.raises(ContractError, match=r"ferries: the second reading finds .* in a good text"):
        check_second_reading(page_copy())


def test_a_stated_last_day_does_not_make_a_good_source_fail(page_copy: Copy, page: Path) -> None:
    """A version cannot start after its last day, so its file cannot be read for the far future."""
    last = '"valid_to": None if first else date(2040, 1, 1),'
    _edit(page / "collector.py", ('"valid_from": on,', f'"valid_from": on, {last}'))
    check_broken_files(page_copy())


def test_a_reader_that_fails_on_every_other_day_is_refused(page_copy: Copy, page: Path) -> None:
    """Nothing says then that its text follows the day."""
    fails = (
        "        if raw.retrieved_at.year not in {2026, 2027}:\n"
        "            raise ParseError('not now')\n"
    )
    _edit(page / "collector.py", (MADE, f"{fails}{MADE}"))
    with pytest.raises(ContractError, match=r"the reader fails when it is retrieved .*not now"):
        check_broken_files(page_copy())


@pytest.mark.parametrize("first", ["2026-04-01", "2026-12-01"], ids=["the old one", "the new one"])
def test_either_of_two_wordings_can_be_the_one_that_is_shown(
    toy_copy: Copy, tmp_path: Path, first: str
) -> None:
    """The wording changes on 2026-10-01. Of a version that starts before, only a day far ahead
    shows that the day counts; of one that starts after it, only a day long ago."""
    fixture = tmp_path / "toy_source" / "fixtures" / "marked.raw.json"
    _edit(fixture, ('"valid_from": "2026-04-01"', f'"valid_from": "{first}"'))
    check_broken_files(toy_copy())


def test_a_stated_first_day_counts_whenever_the_file_came(toy_copy: Copy, tmp_path: Path) -> None:
    """So the suite does not ask such a reader for the text of another day of retrieval."""
    fails = "        if raw.retrieved_at.year != 2026:\n            raise ParseError('not now')\n"
    start = "    def parse(self, raw: RawSnapshot) -> NormalizedDocument:\n"
    _edit(tmp_path / "toy_source" / "collector.py", (start, f"{start}{fails}"))
    check_broken_files(toy_copy())


# --- where a file can be broken ------------------------------------------------------------- #


@pytest.mark.parametrize(
    "gap",
    [
        'crowns <a href="/12">for</a> every',
        "crowns\n  for\n  every",
        "crowns for<br>every",
        "crowns for <!-- all of them --> every",
        "crowns for&#32;every",
        "crowns for  every",
        "crowns for every",
    ],
    ids=["link", "other line", "line break", "comment", "character by number", "space", "nothing"],
)
def test_a_wording_that_looks_like_the_one_we_show_does_not_make_a_good_source_fail(
    page_copy: Copy, page: Path, gap: str
) -> None:
    """The words "for every passenger" stand without a break in the wording that we do not show,
    which comes first. Taken away there, nothing is missing in our text."""
    _came_on(page, "2027-01-14")
    _edit(
        page / "fixtures" / "ferries.raw.html",
        (SHOWN, SHOWN.replace('crowns for <a href="/12">every</a>', gap)),
    )
    source = page_copy()
    for check in CHECKS:
        if check is not check_golden_replay:  # its expected file has the page as it was
            check(source)


def test_a_file_is_broken_only_where_we_read_it(page_copy: Copy) -> None:
    """The same words in a title, in a menu or in another wording are no places."""
    source = page_copy()
    checked = contract_marks._checked(source)
    assert checked is not None
    found = {}
    for file in contract_marks._files_of(source):
        opened = checked.open(file.body)
        found[file.name] = [passage.decode() for _, passage in _places(checked, file, opened)]
    assert found["ferries"] == [
        "The café on",
        "board is open",
        "during each crossing",
        "The new fare",
        "is nine crowns",
    ]
    assert "This Act applies" in found["harbours"]


def test_a_place_that_is_none_is_made_up_for_by_another(page_copy: Copy, page: Path) -> None:
    """The last of the nine passages is not read where it stands without a break."""
    _came_on(page, "2027-01-14")
    _edit(
        page / "fixtures" / "ferries.raw.html",
        (
            "The caf\xe9 on board is open during each crossing.",
            "ant bat cat dog eel fox gnu hen ibis jay kiwi lynx mole newt owl pig ram seal",
        ),
    )
    source = page_copy()
    checked = contract_marks._checked(source)
    assert checked is not None
    file = next(f for f in contract_marks._files_of(source) if f.name == "ferries")
    places = [passage.decode() for _, passage in _places(checked, file, checked.open(file.body))]
    assert (len(places), places[0], places[-1]) == (PLACES, "ant bat cat", "is nine crowns")


def _asked(fails_at: set[str], shows: set[str]) -> tuple[list[str], int]:
    """The places that are left of four, with a reader that fails on some and shows some."""
    words = ["one two three", "four five six", "seven eight nine", "ten eleven twelve"]
    body = " | ".join(words).encode()
    asked = []

    def with_body(changed: bytes) -> object:
        asked.append(changed)
        parts = dict(zip(words, changed.decode().split(" | "), strict=True))
        if any(parts[name] != name for name in fails_at):
            msg = "a word too many"
            raise ParseError(msg)
        units = [SimpleNamespace(heading=None, text=parts[name]) for name in shows]
        return SimpleNamespace(document=SimpleNamespace(provisions=units))

    left = _from_which_we_read(
        cast("Any", SimpleNamespace(close=lambda files: files[""])),
        cast("Any", SimpleNamespace(name="x", with_body=with_body)),
        {"": body},
        [("", name.encode()) for name in words],
    )
    return [passage.decode() for _, passage in left], len(asked)


def test_a_place_that_the_reader_cannot_read_with_a_word_more_stays_one() -> None:
    """Only that place is kept without an answer. The others are asked again without it."""
    assert _asked(set(), {"four five six"}) == (["four five six"], 1)
    left, asked = _asked({"seven eight nine"}, {"four five six"})
    assert (left, asked) == (["four five six", "seven eight nine"], 5)
