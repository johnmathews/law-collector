"""Text out of Formex elements, and the ordered set of provisions a file becomes.

`render` turns an element into lines: one per paragraph, list item, table row or title
line. Inline markup (emphasis, dates, references, links) continues the line; a
paragraph's or point's number (`NO.PARAG`, `NO.P`) goes in front of its text, also when a
point of its own comes first (`2. (a) ...`), and before a table it has its own line; table
cells are joined with ` | ` and empty ones are left out; `QUOT.START` and `QUOT.END`
become the quotation marks their `CODE` names (`quotation_mark`). Footnotes (`NOTE`) are
taken out of the running text and returned separately, so a provision lists them after its
text. That goes for a note in a table cell, and for one inside another note, too (W57).

`Units` collects provisions in document order: numbered units (`art_1`, `rct_1`,
`anx_II`) and one `txt` provision for all text outside them, placed where that text
first appears.
"""

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field

from lawc.collectors.base import NormalizedProvision

INLINE = frozenset(
    {
        "HT",
        "FT",
        "DATE",
        "LINK",
        "REF.DOC",
        "REF.DOC.OJ",
        "REF.DOC.ECR",
        "REF.DOC.SEED",
        "REF.NOTE",
        "REF.CORRIG",
        "TXT",
        "IE",
        "QUOT.START",
        "QUOT.END",
        "ACRONYM",
        "PERSON",
        "ADDR",
        "SUP",
        "INF",
    }
)
_PREFIXES = frozenset({"NO.P", "NO.PARAG"})
_POINT = "NP"
_LIST_MARKS = {"DASH": "—", "NDASH": "\u2013", "BULLET": "•"}
_NOT_XML = re.compile("[\0-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
TXT = "txt"
WORDS = 100_000


def collapse(text: str) -> str:
    """Whitespace collapsed to single spaces, trimmed. `WORDS` at a time: a list of every
    word of a text costs ten times the text (W47)."""
    done: list[str] = []
    while len(words := text.split(None, WORDS)) > WORDS:
        text = words.pop()
        done.append(" ".join(words))
    done.append(" ".join(words))
    return " ".join(part for part in done if part)


def quotation_mark(code: str | None) -> str:
    """The mark a `CODE` names in hexadecimal, or `"` when it names no character an XML
    file may hold: no code, one that is not a number, or `00`, which one EU file has for a
    closing mark. Postgres cannot store that one (W54)."""
    try:
        mark = chr(int(code or "", 16))
    except (ValueError, OverflowError):
        return '"'
    return '"' if _NOT_XML.match(mark) else mark


class _Renderer:
    def __init__(self) -> None:
        self.lines: list[str] = []
        self.notes: list[str] = []
        self._buffer: list[str] = []
        self._prefix: str | None = None
        self._past = False  # whether the point whose number waits has ended

    def write(self, text: str | None) -> None:
        if not text:
            return
        if self._prefix is not None and text.strip():
            self._buffer.append(f"{self._prefix} ")
            self._prefix, self._past = None, False
        self._buffer.append(text)

    def newline(self) -> None:
        line = collapse("".join(self._buffer))
        self._buffer = []
        if line:
            self.lines.append(line)

    def finish(self) -> None:
        """End the line. A number that still waits for its text gets a line of its own."""
        self.newline()
        if self._prefix:
            self.lines.append(self._prefix)
        self._prefix, self._past = None, False

    def _number(self, number: str) -> None:
        """Put a number in front of the text to come: after the number of the point it is in,
        when that one still waits (`2. (a)`)."""
        if not number:
            return
        if self._past:
            self.finish()
        self._prefix = f"{self._prefix} {number}" if self._prefix else number

    def walk(self, element: ET.Element) -> None:
        tag = element.tag
        if tag == "NOTE":
            lines, notes = render_notes(element)
            note = collapse(" ".join(lines))
            self.notes += [note, *notes] if note else notes
            self.write(element.tail)
            return
        if tag in _PREFIXES:
            self._number(collapse("".join(element.itertext())))
            self.write(element.tail)
            return
        if tag in ("QUOT.START", "QUOT.END"):
            self.write(quotation_mark(element.get("CODE")))
            self.write(element.tail)
            return
        if tag == "ROW":
            self.finish()
            cells: list[str] = []
            for cell in element:
                if cell.tag == "CELL":
                    lines, notes = render_notes(cell)
                    cells.append(" ".join(lines))
                    self.notes += notes
            row = " | ".join(cell for cell in cells if cell)
            if row:
                self.lines.append(row)
            self.write(element.tail)
            return
        inline = tag in INLINE
        if not inline:
            self.newline()
        self.write(element.text)
        mark = _LIST_MARKS.get(element.get("TYPE", "")) if tag == "LIST" else None
        for child in element:
            if mark is not None and child.tag == "ITEM" and child.find(".//NO.P") is None:
                self.newline()
                if self._past:
                    self.finish()
                waiting = self._prefix
                self._number(mark)
                self.walk(child)
                if self._prefix is not None:  # an empty item: its mark goes
                    self._prefix = waiting
            else:
                self.walk(child)
        if not inline:
            self.newline()
        if tag == _POINT and self._prefix and element.find("NO.P") is not None:
            self._past = True
        self.write(element.tail)


def render(element: ET.Element | None) -> list[str]:
    """The element's text as lines, footnotes left out."""
    return render_notes(element)[0]


def render_notes(element: ET.Element | None) -> tuple[list[str], list[str]]:
    """The element's text as lines, and its footnotes' texts."""
    renderer = _Renderer()
    if element is not None:
        renderer.write(element.text)
        for child in element:
            renderer.walk(child)
        renderer.finish()
    return renderer.lines, renderer.notes


@dataclass(slots=True)
class _Unit:
    kind: str
    number: str | None
    heading: str | None
    path: str | None = None
    lines: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


class Units:
    """Provisions in document order; all loose text gathers in one `txt` provision."""

    def __init__(self) -> None:
        self._units: list[_Unit] = []
        self._txt: _Unit | None = None

    def add(
        self,
        kind: str,
        number: str | None,
        heading: str | None,
        lines: list[str],
        notes: list[str],
        *,
        path: str | None = None,
    ) -> None:
        """`number` is the one the text shows; `path` is for a unit that shows none but
        still has a fixed place."""
        self._units.append(_Unit(kind, number, heading, path, list(lines), list(notes)))

    def text(self, lines: list[str], notes: list[str]) -> None:
        if not lines and not notes:
            return
        if self._txt is None:
            self._txt = _Unit(TXT, None, None)
            self._units.append(self._txt)
        self._txt.lines += lines
        self._txt.notes += notes

    def count(self, kind: str) -> int:
        return sum(unit.kind == kind for unit in self._units)

    def provisions(self) -> list[NormalizedProvision]:
        seen: dict[str, int] = {}
        out: list[NormalizedProvision] = []
        for position, unit in enumerate(self._units, start=1):
            # Without text of its own a unit has its heading as text, also before its notes.
            lines = list(unit.lines) or [unit.heading or ""] * bool(unit.heading and unit.notes)
            lines += [f"note {n}: {note}" for n, note in enumerate(unit.notes, start=1)]
            text = "\n".join(lines) or (unit.heading or "")
            if not text.strip():
                continue
            if unit.kind == TXT:
                base = TXT
            elif unit.path:
                base = unit.path
            elif unit.number:
                base = f"{unit.kind}_{unit.number}"
            else:
                base = f"{unit.kind}@{position}"
            seen[base] = seen.get(base, 0) + 1
            path = base if seen[base] == 1 else f"{base}@{seen[base]}"
            out.append(
                NormalizedProvision(path=path, number=unit.number, heading=unit.heading, text=text)
            )
        return out
