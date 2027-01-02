"""`lawc.collectors.marks`: what stands between a file and its reader."""

import io
import zipfile
from collections.abc import Callable
from datetime import UTC, date, datetime

import pytest

from lawc.collectors.base import ParseError, WebPageError
from lawc.collectors.marks import (
    MAX_NAME,
    MAX_NAMED,
    Decision,
    FileChecks,
    Reading,
    UnknownMarkError,
    close_file,
    day_of,
    open_file,
    read_decided,
)


def _checks(count: Callable[[bytes], dict[str, int]]) -> FileChecks:
    return FileChecks(
        marks={"del": Decision.LEAVE_OUT, "math": Decision.REFUSE},
        count_marks=count,
        second_reading=lambda *_, on: Reading(),
        hard_cases={},
        unknown_mark="<{name}>{passage}</{name}>",
    )


def _raises(error: Exception) -> Callable[..., dict[str, int]]:
    def fail(*_: object) -> dict[str, int]:
        raise error

    return fail


GOOD, UNKNOWN, REFUSED = {"del": 2}, {"p": 3}, {"math": 1}


def test_a_file_whose_marks_are_all_decided_is_read() -> None:
    assert read_decided(_checks(lambda _: GOOD), b"", lambda: "the text") == "the text"
    assert read_decided(None, b"", lambda: "the text") == "the text"


@pytest.mark.parametrize(
    ("counted", "says"), [(UNKNOWN, r"unknown mark: p \(3\)"), (REFUSED, r"refused mark: math")]
)
@pytest.mark.parametrize(
    "reader",
    [lambda: {"the": 1}, _raises(ParseError("no act")), _raises(RecursionError("too deep"))],
    ids=["reads it", "refuses it", "fails"],
)
def test_what_the_reader_makes_of_a_wrong_mark_is_not_used(
    counted: dict[str, int], says: str, reader: Callable[[], dict[str, int]]
) -> None:
    with pytest.raises(UnknownMarkError, match=says):
        read_decided(_checks(lambda _: counted), b"", reader)


@pytest.mark.parametrize("counted", [UNKNOWN, REFUSED])
def test_a_page_that_says_that_the_portal_is_down_is_no_document_with_a_wrong_mark(
    counted: dict[str, int],
) -> None:
    """The marks of an HTML page are marks that an HTML source does not know."""
    page = WebPageError("a page for people (title 'Maintenance')")
    with pytest.raises(WebPageError, match="Maintenance"):
        read_decided(_checks(lambda _: counted), b"", _raises(page))


def test_a_file_whose_marks_cannot_be_counted_says_what_the_reader_says_of_it() -> None:
    checks = _checks(_raises(ValueError("half a mark")))
    with pytest.raises(ParseError, match="no act"):
        read_decided(checks, b"", _raises(ParseError("no act")))
    with pytest.raises(UnknownMarkError, match="could not be counted: ValueError: half a mark"):
        read_decided(checks, b"", lambda: "the text")


def test_the_reason_names_ten_marks_and_cuts_a_long_name() -> None:
    names = {f"{number:02}{'x' * 200}": 1 for number in range(MAX_NAMED + 3)}
    with pytest.raises(UnknownMarkError) as raised:
        _checks(lambda _: {}).check(names)
    said = str(raised.value)
    assert (said.count("x" * (MAX_NAME - 2)), said.count("x" * (MAX_NAME - 1))) == (10, 0)
    assert "09xx" in said and "10xx" not in said
    assert said.endswith(" and 3 more")
    assert raised.value.marks == tuple(names)


def test_a_zip_that_is_opened_and_closed_has_the_same_files() -> None:
    inside = {"act.xml": b"<act>" + b"text " * 500 + b"</act>", "annex/a.xml": b"<annex/>"}
    closed = close_file(inside)
    with zipfile.ZipFile(io.BytesIO(closed)) as archive:
        assert archive.testzip() is None
        assert {name: archive.read(name) for name in archive.namelist()} == inside
    assert open_file(closed) == inside


def test_a_file_that_is_no_zip_stays_as_it_is() -> None:
    assert open_file(b"<act/>") == {"": b"<act/>"}
    assert close_file({"": b"<act/>"}) == b"<act/>"


@pytest.mark.parametrize(
    ("first", "declared", "zone", "day"),
    [
        (date(2020, 1, 1), True, "Europe/Stockholm", date(2020, 1, 1)),
        (date(2020, 1, 1), False, "Europe/Stockholm", date(2027, 1, 1)),
        (date(2020, 1, 1), False, "UTC", date(2026, 12, 31)),
        (None, False, "Europe/Stockholm", date(2027, 1, 1)),
        (None, True, "Europe/Stockholm", date(2027, 1, 1)),
    ],
    ids=["the source states it", "our own guess", "another zone", "none", "none, and stated"],
)
def test_the_day_of_a_version_is_its_first_only_when_the_source_states_it(
    first: date | None, declared: bool, zone: str, day: date
) -> None:
    """Otherwise it is the day on which its file came, at the source: half past midnight there is
    still the day before in UTC, which is how a run and the database both have the time."""
    came = datetime(2026, 12, 31, 23, 30, tzinfo=UTC)
    assert day_of(first, came, source_declared=declared, timezone=zone) == day
