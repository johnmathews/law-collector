"""The toy source's count of marks and its second reading, without a line of its reader."""

import json
import re
from collections import Counter
from collections.abc import Collection, Iterable
from datetime import date

from lawc.collectors.marks import Decision, Example, FileChecks, HardCase, Reading, ShownText

_BEGIN = re.compile(r"\{\{(\w+)(?: [\d-]+)?:")
_PIECE = re.compile(r"\{\{(\w+)(?: ([\d-]+))?:|\}\}")
_SHOWN = {"table", "annex", "ins"}


def count_marks(body: bytes) -> dict[str, int]:
    return dict(Counter(_BEGIN.findall(body.decode())))


def _is_shown(name: str, day: str | None, on: date) -> bool:
    if day is None:
        return name in _SHOWN
    return (on < date.fromisoformat(day)) == (name == "before")


def _in_force(text: str, on: date) -> str:
    """The text outside every deletion, in the wording of that day, without the marks."""
    kept, at = "", 0
    open_marks: list[bool] = []
    for piece in _PIECE.finditer(text):
        if not piece[1] and not open_marks:
            continue  # two braces that close nothing are text
        if all(open_marks):
            kept += text[at : piece.start()]
        at = piece.end()
        if piece[1]:
            open_marks.append(_is_shown(piece[1], piece[2], on))
        else:
            open_marks.pop()
    return kept + text[at:]


def compare(
    body: bytes, shown: Iterable[ShownText], deleted: Collection[str], *, on: date
) -> Reading:
    data = json.loads(body)
    units = data["articles"] if "articles" in data else data["sections"]
    in_file = [
        word
        for unit in units
        for value in (
            unit.get("number", unit.get("nr")),
            unit.get("heading", unit.get("kop")),
            _in_force(unit.get("text", unit.get("body")), on),
        )
        for word in (value or "").split()
    ]
    ours = [
        word
        for unit in shown
        for value in (unit.number, unit.heading, unit.text)
        for word in (value or "").split()
    ]
    kinds = {
        "missing": (Counter(in_file) - Counter(ours)).total(),
        "extra": (Counter(ours) - Counter(in_file)).total(),
    }
    if not any(kinds.values()) and in_file != ours:
        kinds["order"] = 1
    return Reading({kind: count for kind, count in kinds.items() if count})


CHECKS = FileChecks(
    marks={
        "del": Decision.LEAVE_OUT,
        "ins": Decision.SHOW,
        "table": Decision.SHOW,
        "annex": Decision.SHOW,
        "before": Decision.SHOW,
        "since": Decision.SHOW,
        "secret": Decision.REFUSE,
    },
    count_marks=count_marks,
    second_reading=compare,
    hard_cases={
        HardCase.DELETION: Example("marked", "del"),
        HardCase.TABLE: Example("marked", "table"),
        HardCase.FORMULA: "a toy is not calculated",
        HardCase.ANNEX: Example("marked", "annex"),
        HardCase.WORDINGS: Example("marked", "before"),
    },
    unknown_mark="{{{name}:{passage}}}",
)
