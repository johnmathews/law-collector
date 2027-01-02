"""What we know of the marks in the files of template_source, and a second reading of them.

Nothing here may use the code of `collector.py`, or code that it uses: a fault of the reader would
be in the check too. Fill this in from a large sample of the portal's files, before the reader.
docs/collectors.md §5.1 says what each part is for, and what the contract suite does with it.
"""

import json
import re
from collections import Counter
from collections.abc import Collection, Iterable
from datetime import date

from lawc.collectors.marks import Decision, Example, FileChecks, HardCase, Reading, ShownText

_TAG = re.compile(r"<(/?)(\w+)[^>]*>")


def count_marks(body: bytes) -> dict[str, int]:
    """Every mark by its name, also one that is in no list."""
    return dict(Counter(name for end, name in _TAG.findall(body.decode()) if not end))


def _without_deleted(text: str) -> str:
    """The text outside each `<del>`."""
    kept, at, inside = "", 0, 0
    for tag in _TAG.finditer(text):
        kept += "" if inside else text[at : tag.start()]
        at = tag.end()
        if tag[2] == "del":
            inside += -1 if tag[1] else 1
    return kept + text[at:]


def compare(
    body: bytes, shown: Iterable[ShownText], deleted: Collection[str], *, on: date
) -> Reading:
    """The words of the file beside our words: what is missing, too many or in another place. `on`
    is the day whose wording is the right one, for a file that has the old one beside the new."""
    in_file: list[str] = []
    for article in json.loads(body)["articles"]:
        for value in (article["number"], article.get("heading"), article["text"]):
            in_file += _without_deleted(value or "").split()
    ours: list[str] = []
    for unit in shown:
        for text in (unit.number, unit.heading, unit.text):
            ours += (text or "").split()
    missing, extra = Counter(in_file) - Counter(ours), Counter(ours) - Counter(in_file)
    kinds = {"missing": missing.total(), "extra": extra.total()}
    kinds["order"] = int(not missing and not extra and in_file != ours)
    sample = {"missing": " ".join(missing), "extra": " ".join(extra)}
    found = {kind: count for kind, count in kinds.items() if count}
    return Reading(found, {kind: sample.get(kind, "")[:200] for kind in found})


CHECKS = FileChecks(
    marks={"del": Decision.LEAVE_OUT, "ins": Decision.SHOW},
    count_marks=count_marks,
    second_reading=compare,
    hard_cases={
        HardCase.DELETION: Example("example", "del"),
        HardCase.TABLE: "TODO: a fixture with a large table, or why the source has none",
        HardCase.FORMULA: "TODO: a fixture with a formula, or why the source has none",
        HardCase.ANNEX: "TODO: a fixture with an annex, or why the source has none",
        HardCase.WORDINGS: "TODO: a fixture with an old and a new wording, or why there is none",
    },
    unknown_mark="<{name}>{passage}</{name}>",
)
