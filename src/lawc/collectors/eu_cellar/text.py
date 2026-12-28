"""Text out of Formex elements, and the ordered set of provisions a file becomes.

`render` turns an element into lines: one per paragraph, list item, table row or title
line. Inline markup (emphasis, dates, references, links) continues the line; a
paragraph's or point's number (`NO.PARAG`, `NO.P`) goes in front of its text, also when a
point of its own comes first (`2. (a) ...`). It has its own line before a table, and when
its paragraph or point ends without text before the next number. Table
cells are joined with ` | ` and empty ones are left out; `QUOT.START` and `QUOT.END`
become the quotation marks their `CODE` names (`quotation_mark`). Footnotes (`NOTE`) are
taken out of the running text and returned separately, so a provision lists them after its
text. That goes for a note in a table cell, and for one inside another note, too (W57).

`Units` collects provisions in document order: numbered units (`art_1`, `rct_1`,
`anx_II`) and one `txt` provision for all text outside them, placed where that text
first appears. Units of the act itself get their paths before those of a file it includes.
"""

import re
import xml.etree.ElementTree as ET
from collections import Counter
from dataclasses import dataclass, field

from lawc.collectors.base import NormalizedProvision
from lawc.collectors.eu_cellar.formulas import FORMULAS, Line, formula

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
_QUOTATION_MARKS = frozenset({"QUOT.START", "QUOT.END"})
_INCLUDE = "INCL.ELEMENT"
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


def has_loose_text(element: ET.Element) -> bool:
    """Whether the element holds text between its children: words, also in inline markup, a
    quotation mark, a number, or the marks of its list items."""
    return bool(
        (element.text and element.text.strip())
        or (element.tag == "LIST" and element.get("TYPE") in _LIST_MARKS)
        or any(
            child.tag in _PREFIXES
            or child.tag in _QUOTATION_MARKS
            or (child.tail and child.tail.strip())
            or (child.tag in INLINE and any(text.strip() for text in child.itertext()))
            for child in element
        )
    )


def _is_sentence(element: ET.Element) -> bool:
    """Whether a formula in the element stands among words."""
    return element.tag in INLINE or has_loose_text(element)


class _Renderer:
    def __init__(self) -> None:
        self.lines: list[str] = []
        self.notes: list[str] = []
        self._buffer: list[str] = []
        self._waiting: list[str] = []  # numbers and marks to go in front of the next text
        self._past = False  # whether the element of a number that waits has ended
        self._used = 0  # how often the waiting numbers got their text, or a line
        self._formula: Line | None = None  # the last piece, when that is a formula
        self._shown = ""  # the last character of the line that is not blank

    def write(self, text: str | None) -> None:
        if not text:
            return
        if self._waiting and text.strip():
            self._write_number()
        self._settle(text[0])
        self._append(text)

    def _append(self, text: str) -> None:
        self._buffer.append(text)
        self._shown = text.rstrip()[-1:] or self._shown

    def _write_number(self) -> None:
        if self._formula is not None:
            self._settle(" ")
            self._buffer.append(" ")
        self._append(f"{self._take()} ")

    def _settle(self, following: str, *, in_formula: bool = False) -> None:
        """What comes right behind the last formula is known."""
        if self._formula is not None:
            self._buffer[-1] = self._formula.followed_by(following, in_formula=in_formula)
            self._formula = None

    def _take(self) -> str:
        numbers = " ".join(self._waiting)
        self._waiting, self._past = [], False
        self._used += 1
        return numbers

    def newline(self) -> None:
        line = collapse("".join(self._buffer))
        self._buffer, self._formula, self._shown = [], None, ""
        if line:
            self.lines.append(line)

    def finish(self) -> None:
        """End the line. A number that still waits for its text gets a line of its own."""
        self.newline()
        if self._waiting:
            self.lines.append(self._take())

    def _number(self, number: str) -> None:
        """Put a number in front of the text to come: after the number of the element it is
        in, when that one still waits (`2. (a)`). A number whose element has ended without
        text gets a line of its own first, so two numbers never become one."""
        if not number:
            return
        if self._past:
            self.finish()
        self._waiting.append(number)

    def _item(self, item: ET.Element, mark: str) -> None:
        """A list item with its mark. An empty item has none."""
        self.newline()
        self._number(mark)
        place, used = len(self._waiting) - 1, self._used
        self.walk(item)
        if self._used == used:
            del self._waiting[place]

    def formula(self, element: ET.Element) -> None:
        before = "" if self._waiting or not self._buffer else self._buffer[-1][-1]
        if before.isspace():
            before = f"{self._shown} "  # a slash counts, also with a space behind it
        line = formula(element, before, self._leaf)
        if not line.text:
            return
        if self._waiting and line.text.strip():
            self._write_number()
        if self._formula is not None:  # two formulas right behind each other
            self._settle(line.text.lstrip()[:1], in_formula=True)
            self._buffer.append(" ")
        self._append(line.text)
        self._formula = line

    def _leaf(self, element: ET.Element) -> str | None:
        """The text of what stands in a formula but is no part of one."""
        if element.tag in _QUOTATION_MARKS:
            return quotation_mark(element.get("CODE"))
        if element.tag == "NOTE":
            self._note(element)
            return ""
        return None

    def _note(self, element: ET.Element) -> None:
        lines, notes = render_notes(element)
        note = collapse(" ".join(lines))
        self.notes += [note, *notes] if note else notes

    def number(self, element: ET.Element) -> str:
        """The text of a number, on one line."""
        self._inline(element)
        return collapse("".join(self._buffer))

    def _inline(self, element: ET.Element) -> None:
        self.write(element.text)
        for child in element:
            if child.tag in FORMULAS:
                self.formula(child)
            elif child.tag in _QUOTATION_MARKS:
                self.write(quotation_mark(child.get("CODE")))
            else:
                self._inline(child)
            self.write(child.tail)

    def children(self, element: ET.Element, mark: str | None = None) -> None:
        """The element's children. A formula that is a block of its own gets a line; one
        with text beside it stays in that line."""
        block: bool | None = None
        for child in element:
            if child.tag in FORMULAS:
                if block is None:
                    block = not _is_sentence(element)
                own_line = block and child.get("TYPE") != "INLINE"
                if own_line:
                    self.newline()
                self.formula(child)
                if own_line:
                    self.newline()
                self.write(child.tail)
            elif mark is not None and child.tag == "ITEM" and child.find(".//NO.P") is None:
                self._item(child, mark)
            else:
                self.walk(child)

    def walk(self, element: ET.Element) -> None:
        tag = element.tag
        if tag == "NOTE":
            self._note(element)
            self.write(element.tail)
            return
        if tag in _PREFIXES:
            self._number(_Renderer().number(element))
            self.write(element.tail)
            return
        if tag in _QUOTATION_MARKS:
            self.write(quotation_mark(element.get("CODE")))
            self.write(element.tail)
            return
        if tag == "ROW":
            self.finish()
            cells: list[str] = []
            for cell in element:
                if cell.tag in ("CELL", _INCLUDE):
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
        waiting, used = len(self._waiting), self._used
        self.write(element.text)
        mark = _LIST_MARKS.get(element.get("TYPE", "")) if tag == "LIST" else None
        self.children(element, mark)
        if not inline:
            self.newline()
            if len(self._waiting) > (waiting if self._used == used else 0):
                self._past = True  # a number from in here still waits
        self.write(element.tail)


def render(element: ET.Element | None) -> list[str]:
    """The element's text as lines, footnotes left out."""
    return render_notes(element)[0]


def render_notes(element: ET.Element | None) -> tuple[list[str], list[str]]:
    """The element's text as lines, and its footnotes' texts."""
    renderer = _Renderer()
    if element is not None:
        if element.tag in FORMULAS:
            renderer.formula(element)
        else:
            renderer.write(element.text)
            renderer.children(element)
        renderer.finish()
    return renderer.lines, renderer.notes


@dataclass(slots=True)
class _Unit:
    kind: str
    number: str | None
    heading: str | None
    path: str | None = None
    included: bool = False
    lines: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


class Units:
    """Provisions in document order; all loose text gathers in one `txt` provision."""

    def __init__(self) -> None:
        self._units: list[_Unit] = []
        self._txt: _Unit | None = None
        self._counts: Counter[tuple[str, bool]] = Counter()

    def add(
        self,
        kind: str,
        number: str | None,
        heading: str | None,
        lines: list[str],
        notes: list[str],
        *,
        path: str | None = None,
        included: bool = False,
    ) -> None:
        """`number` is the one the text shows; `path` is for a unit that shows none but
        still has a fixed place; `included` says it comes from a file that the act's own
        text includes."""
        self._units.append(_Unit(kind, number, heading, path, included, list(lines), list(notes)))
        self._counts[kind, included] += 1

    def text(self, lines: list[str], notes: list[str]) -> None:
        if not lines and not notes:
            return
        if self._txt is None:
            self._txt = _Unit(TXT, None, None)
            self._units.append(self._txt)
        self._txt.lines += lines
        self._txt.notes += notes

    def count(self, kind: str, *, included: bool) -> int:
        """How many units of a kind there are: the act's own, or with the included ones."""
        return self._counts[kind, False] + (self._counts[kind, True] if included else 0)

    def provisions(self) -> list[NormalizedProvision]:
        """The units with a text, in document order."""
        units = [
            (position, unit, text)
            for position, unit in enumerate(self._units, start=1)
            if (text := _text(unit)).strip()
        ]
        paths: dict[int, str] = {}
        seen: dict[str, int] = {}
        # The act's own units take their paths first, so an included one never moves them.
        for position, unit, _ in sorted(units, key=lambda each: each[1].included):
            if unit.kind == TXT:
                base = TXT
            elif unit.path:
                base = unit.path
            elif unit.number:
                base = f"{unit.kind}_{unit.number}"
            else:
                base = f"{unit.kind}@{position}"
            seen[base] = seen.get(base, 0) + 1
            paths[position] = base if seen[base] == 1 else f"{base}@{seen[base]}"
        return [
            NormalizedProvision(
                path=paths[position], number=unit.number, heading=unit.heading, text=text
            )
            for position, unit, text in units
        ]


def _text(unit: _Unit) -> str:
    # Without text of its own a unit has its heading as text, also before its notes.
    lines = list(unit.lines) or [unit.heading or ""] * bool(unit.heading and unit.notes)
    lines += [f"note {n}: {note}" for n, note in enumerate(unit.notes, start=1)]
    return "\n".join(lines) or (unit.heading or "")
