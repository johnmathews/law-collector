"""Signs around removed and new words, for a document that shows a change in its own text.

Some official publications change another document by showing it with the old words crossed out
and the new ones underlined. Their text keeps both: `Richtlijn [-79-]{+2009+}`. The signs mean
this only in a version whose metadata says `marked_changes`: another text can have the same
characters by itself ("[-2% to -7%]"). A collector that writes signs refuses a document whose
own text has one, so in a marked version every sign is ours, and pairs never nest.
"""

import re
from collections.abc import Iterator, Mapping
from html import escape
from typing import Any, Literal

MARKED_CHANGES = "marked_changes"
"""The key in a version's metadata; true when its text has signs."""
REMOVED_SIGNS = ("[-", "-]")
NEW_SIGNS = ("{+", "+}")
_PAIR = re.compile(r"\[-(?P<removed>.*?)-\]|\{\+(?P<new>.*?)\+\}", re.DOTALL)


def is_marked(metadata: Mapping[str, Any]) -> bool:
    """Whether the signs in this version's text mark removed and new words."""
    return metadata.get(MARKED_CHANGES) is True


def runs(text: str) -> Iterator[tuple[Literal["plain", "removed", "new"], str]]:
    """A marked text as its plain, removed and new pieces in order, without the signs."""
    end = 0
    for pair in _PAIR.finditer(text):
        yield "plain", text[end : pair.start()]
        if (removed := pair["removed"]) is not None:
            yield "removed", removed
        else:
            yield "new", pair["new"]
        end = pair.end()
    yield "plain", text[end:]


def excerpt(source: str, start: int, end: int) -> tuple[str, str]:
    """The signs that a piece of a marked text needs before and behind it: a piece from the middle
    of removed words has none of its own, and would read as text that stays."""

    def inside(upto: int) -> tuple[str, str] | None:
        opened = max(REMOVED_SIGNS, NEW_SIGNS, key=lambda pair: source.rfind(pair[0], 0, upto))
        at = source.rfind(opened[0], 0, upto)
        return opened if at >= 0 and source.rfind(opened[1], at, upto) < 0 else None

    before, behind = inside(start), inside(end)
    return (before[0] if before else "", behind[1] if behind else "")


def redline_html(text: str) -> str:
    """A marked text as escaped HTML, with `<del>` and `<ins>` in place of the signs."""
    tags = {"plain": "{}", "removed": "<del>{}</del>", "new": "<ins>{}</ins>"}
    return "".join(tags[kind].format(escape(piece)) for kind, piece in runs(text))
