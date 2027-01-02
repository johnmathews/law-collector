"""What a source that publishes says about its files, besides its reader: `FileChecks` (W7).

A portal marks parts of a text: deleted, not yet in force, a table, a footnote. A reader that
skips a mark it does not know gives a wrong text without a word. So each source gives

- its list of marks, each with one decision: show, leave out or refuse;
- a count of the marks in a file, and a second reading that compares our text with the file. Both
  are made without the reader's code, or a fault of the reader would be in them too;
- which fixtures are its hard cases, and what a mark looks like in its files.

`read_decided` is the gate: what a reader makes of a file with a mark that is not decided, or that
is refused, is never used. The contract suite breaks the source's own fixtures to see that the count
and the second reading notice (`lawc.collectors.contract_marks`). docs/collectors.md §5.1 has an
example.
"""

import io
import zipfile
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from enum import StrEnum
from typing import Protocol
from zoneinfo import ZoneInfo

from lawc.collectors.base import ParseError, WebPageError

MAX_NAMED = 10
"""So many marks the reason of a refused file names. It is cut at 500 characters anyway."""
MAX_NAME = 80


class Decision(StrEnum):
    """What we do with the text that a mark holds, or that follows it."""

    SHOW = "show"  # also when it is shown on some days only, and when the mark never has text
    LEAVE_OUT = "leave out"  # on every day
    REFUSE = "refuse"  # the document is not published: nobody has worked out how to read it


class HardCase(StrEnum):
    """What readers get wrong most. Each source has a fixture of each, or says why not."""

    DELETION = "a deletion"
    TABLE = "a table"
    FORMULA = "a formula"
    ANNEX = "an annex"
    WORDINGS = "two wordings in one file, of which the day tells the right one"


@dataclass(frozen=True, slots=True)
class Example:
    """The fixture that is a hard case, and the mark in its file that makes it one."""

    fixture: str
    mark: str


class ShownText(Protocol):
    """One provision as we show it."""

    @property
    def path(self) -> str: ...
    @property
    def number(self) -> str | None: ...
    @property
    def heading(self) -> str | None: ...
    @property
    def text(self) -> str: ...


@dataclass(frozen=True, slots=True)
class Reading:
    """What a second reading found. `kinds` has each kind of difference and how often, and is
    empty when our text is right. `sample` has for each kind a short piece of the text to look for.
    The other fields are no differences (`lawc.runs.text_check.Compared`); most sources leave them.
    """

    kinds: dict[str, int] = field(default_factory=dict)
    sample: dict[str, str] = field(default_factory=dict)
    contradicts: int = 0
    other_number: int = 0
    by_name: int = 0
    unknown: dict[str, int] = field(default_factory=dict)


class SecondReading(Protocol):
    """The type of `FileChecks.second_reading`. docs/collectors.md §5.1 has it in full."""

    def __call__(
        self,
        body: bytes,
        shown: Iterable[ShownText],
        deleted: Collection[str],
        /,
        *,
        on: date,
    ) -> Reading | None: ...


def day_of(
    valid_from: date | None, retrieved_at: datetime, *, source_declared: bool, timezone: str
) -> date:
    """The day whose wording a version has to show, which a second reading gets as `on`.

    It is the first day on which the version holds, when the source states that day
    (`source_declared`). Any other `valid_from` is ours, such as a day of publication, and can be
    years before the wording that the file calls the present one. Then it is the day on which the
    file was retrieved, in the source's own `[schedule].timezone`: a wording starts at midnight
    there. A run, a later look at the stored text and the contract suite take the day from here, and
    so does a reader, so that all of them ask for the same wording."""
    if source_declared and valid_from is not None:
        return valid_from
    return retrieved_at.astimezone(ZoneInfo(timezone)).date()


class UnknownMarkError(ParseError):
    """A file has marks that are not decided, or decided as refused, or that cannot be counted."""

    def __init__(self, message: str, marks: Collection[str] = ()) -> None:
        super().__init__(message)
        self.marks = tuple(marks)


def open_file(body: bytes) -> dict[str, bytes]:
    """The files in a ZIP by name, or the body itself as the only one."""
    if not body.startswith(b"PK"):
        return {"": body}
    with zipfile.ZipFile(io.BytesIO(body)) as archive:
        return {member.filename: archive.read(member) for member in archive.infolist()}


def close_file(files: Mapping[str, bytes]) -> bytes:
    """What `open_file` opened, packed again."""
    if set(files) == {""}:
        return files[""]
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, body in files.items():
            archive.writestr(name, body)
    return packed.getvalue()


@dataclass(frozen=True, slots=True, kw_only=True)
class FileChecks:
    """Set it as `checks` on the collector's class. Every field but the last three is needed.

    `count_marks` and `second_reading` are pure, as `parse` is, and stand in a file of their own
    that shares nothing with the reader (the contract suite looks at which code runs).
    """

    marks: Mapping[str, Decision]
    """Every mark that the source's files can have, by the name that it has in the file: an
    element, the value of an attribute that carries a meaning, or the words that introduce an old
    or a coming text."""
    count_marks: Callable[[bytes], Mapping[str, int]]
    """How often each mark is in a file, also one that nobody has seen before, by its name."""
    second_reading: SecondReading
    """What differs between the file and the text we show. `deleted` has the paths of the provisions
    whose text is a line of our own ("Deleted by ..."). `on` is the day whose wording is the right
    one (`day_of`): a file can have the old and the coming wording side by side. None for a kind of
    file that it cannot read, which the contract suite refuses."""
    hard_cases: Mapping[HardCase, Example | str]
    """For each `HardCase` the fixture that is one, or the reason why the source has none."""
    unknown_mark: str
    """How a mark stands around a passage in the file, with `{name}` and `{passage}`, such as
    `<{name}>{passage}</{name}>`. The contract suite puts marks with an invented name in with it,
    and each mark that is left out."""
    other_forms: Mapping[str, str] = field(default_factory=dict)
    """Only for a mark that is left out and does not stand as `unknown_mark` says, by its name, with
    `{passage}`: `{'class="old"': '<p class="old">{passage}</p>'}`."""
    open: Callable[[bytes], Mapping[str, bytes]] = open_file
    close: Callable[[Mapping[str, bytes]], bytes] = close_file
    """Only for files that hold their text packed in another way than a ZIP: the files inside, in
    which the words stand as UTF-8, and the same packed again."""

    def undecided(self, counted: Mapping[str, int]) -> dict[str, int]:
        """The marks that are not in the list."""
        return {name: n for name, n in counted.items() if n and name not in self.marks}

    def check(self, counted: Mapping[str, int]) -> None:
        """UnknownMarkError when a file with these marks may not be read."""
        refused = {
            name: n for name, n in counted.items() if n and self.marks.get(name) is Decision.REFUSE
        }
        unknown = self.undecided(counted)
        said = [
            f"{what}: {_named(names)}"
            for what, names in (("unknown mark", unknown), ("refused mark", refused))
            if names
        ]
        if said:
            raise UnknownMarkError("; ".join(said), [*unknown, *refused])

    def unknown_names(self, body: bytes) -> dict[str, int]:
        """For `lawc.runs.text_check`: the run's row and the alert name them."""
        return self.undecided(self.count_marks(body))

    def is_known(self, name: str) -> bool:
        """Whether an unknown mark of an earlier run is in the list by now."""
        return name in self.marks


def _named(marks: Mapping[str, int]) -> str:
    names = [f"{name[:MAX_NAME]} ({count})" for name, count in list(marks.items())[:MAX_NAMED]]
    more = len(marks) - len(names)
    return ", ".join(names) + (f" and {more} more" if more else "")


def read_decided[T](checks: FileChecks | None, body: bytes, read: Callable[[], T]) -> T:
    """`read()`, when every mark in the file is decided; else UnknownMarkError.

    A file with a wrong mark, or whose marks cannot be counted, may be no document at all, such as
    a page for people that says that the portal is down. So the reader is asked what it is. Only its
    WebPageError counts then, and any error of it when the marks could not be counted. **What it
    makes of the file is not used.**"""
    if checks is None:
        return read()
    try:
        counted = checks.count_marks(body)
    except Exception as error:
        read()
        msg = f"its marks could not be counted: {type(error).__name__}: {error}"
        raise UnknownMarkError(msg) from error
    try:
        checks.check(counted)
    except UnknownMarkError:
        _raise_if_it_is_a_web_page(read)
        raise
    return read()


def _raise_if_it_is_a_web_page(read: Callable[[], object]) -> None:
    try:
        read()
    except WebPageError:
        raise
    except Exception:  # the reader fails on the mark as well, which says nothing new
        return
