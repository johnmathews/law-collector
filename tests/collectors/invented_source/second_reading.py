"""The marks of an invented portal whose files are plain text: only words in capitals at the start
of a line tell the text in force from the earlier and the coming one."""

import re
from collections import Counter
from collections.abc import Collection, Iterable
from datetime import date

from lawc.collectors.marks import Decision, Example, FileChecks, HardCase, Reading, ShownText

_MARK = re.compile(r"^([A-Z]{4,}(?: [A-Z]{4,})*)(?= |$)", re.MULTILINE)


def count_marks(body: bytes) -> dict[str, int]:
    return dict(Counter(_MARK.findall(body.decode())))


def compare(
    body: bytes, shown: Iterable[ShownText], deleted: Collection[str], *, on: date
) -> Reading:
    """Every word of the file in its order, without the lines that are not in force."""
    in_file: list[str] = []
    skip = True
    for line in body.decode().splitlines():
        if line.startswith("SECTION ") or line.startswith("APPENDIX "):
            in_file += line.split()[1:]
            skip = False
        elif line.startswith("EARLIER ") or line.startswith("COMING "):
            skip = True
        elif line in {"CURRENT WORDING", "TABLE"}:
            skip = False
        elif not skip:
            in_file += line.split()
    ours = [
        word
        for unit in shown
        for text in (unit.number, unit.heading, unit.text)
        for word in (text or "").split()
    ]
    return Reading({} if ours == in_file else {"words": abs(len(ours) - len(in_file)) or 1})


CHECKS = FileChecks(
    marks={
        "SECTION": Decision.SHOW,
        "CURRENT WORDING": Decision.SHOW,
        "EARLIER WORDING": Decision.LEAVE_OUT,
        "COMING WORDING": Decision.LEAVE_OUT,
        "TABLE": Decision.SHOW,
        "APPENDIX": Decision.SHOW,
        "REDRAWN FIGURE": Decision.REFUSE,
    },
    count_marks=count_marks,
    second_reading=compare,
    hard_cases={
        HardCase.DELETION: Example("bees", "EARLIER WORDING"),
        HardCase.TABLE: Example("bees", "TABLE"),
        HardCase.FORMULA: "the portal prints each formula as a figure, which is refused",
        HardCase.ANNEX: Example("bees", "APPENDIX"),
        HardCase.WORDINGS: "its words say which wording is in force, and no day does",
    },
    unknown_mark="\n{name}\n{passage}\n",
)
