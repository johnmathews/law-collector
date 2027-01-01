"""Text out of Formex elements, and the ordered set of provisions a file becomes.

`render` turns an element into lines: one per paragraph, list item, table row or title
line. Inline markup (emphasis, dates, references, links) continues the line; a
paragraph's or point's number (`NO.PARAG`, `NO.P`) goes in front of its text, also when a
point of its own comes first (`2. (a) ...`). It has its own line before a table, and when
its paragraph or point ends without text before the next number. Table
cells are joined with ` | `, each at the place of its column (W86); `QUOT.START` and `QUOT.END`
become the quotation marks their `CODE` names (`quotation_mark`). Footnotes (`NOTE`) are
taken out of the running text and returned separately, so a provision lists them after its
text. That goes for a note in a table cell, and for one inside another note, too (W57).

`Units` collects provisions in document order: numbered units (`art_1`, `rct_1`,
`anx_II`) and one `txt` provision for all text outside them, placed where that text
first appears. Units of the act itself get their paths before those of a file it includes. A
second unit of one number is `art_2@2`, also when the first was deleted: a deletion never moves
the path of a unit in force (W86).
"""

import itertools
import re
import xml.etree.ElementTree as ET
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field

from lawc.collectors.base import NormalizedProvision, ParseError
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
METADATA = frozenset(
    {
        "BIB.INSTANCE",
        "BIB.DATA",
        "BIB.DOC",
        "FAM.COMP",
        "INFO.CONSLEG",
        "INFO.PROD",
        "PUBLICATION.REF",
        "DOCUMENT.REF",
    }
)
"""The blocks of data that a file holds about itself: never text of the law."""
_PREFIXES = frozenset({"NO.P", "NO.PARAG"})
_QUOTATION_MARKS = frozenset({"QUOT.START", "QUOT.END"})
_INCLUDE = "INCL.ELEMENT"
_LIST_MARKS = {"DASH": "—", "NDASH": "\u2013", "BULLET": "•"}
_NOT_XML = re.compile("[\0-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
TXT = "txt"
WORDS = 100_000
MAX_COLUMNS = 200
"""The widest table of 179,387 stored files has 97. A wider one refuses the file."""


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


def _column(cell: ET.Element) -> int:
    """The number of the column a cell says it is in, or 0. ParseError beyond any real table."""
    given = cell.get("COL", "")
    if not re.fullmatch(r"[0-9]+", given):
        return 0
    if len(given) > len(str(MAX_COLUMNS)) or int(given) > MAX_COLUMNS:
        msg = f"a table of the Formex file has a cell in column {given[:20]}"
        raise ParseError(msg)
    return int(given)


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

    def _settle(self, following: str) -> None:
        """What comes right behind the last formula is known."""
        if self._formula is not None:
            self._buffer[-1] = self._formula.followed_by(following)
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
            self._settle(line.text.lstrip()[:1])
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

    def _row(self, element: ET.Element) -> str:
        """The row's cells, each at the place of its column: a value without its column says
        nothing (W86). An empty cell, or one that a cell from above or beside covers, stays
        empty; those behind the last text go."""
        cells: list[str] = []
        for cell in element:
            if cell.tag in ("CELL", _INCLUDE):
                lines, notes = render_notes(cell)
                cells += [""] * (_column(cell) - 1 - len(cells))
                cells.append(" ".join(lines))
                self.notes += notes
        while cells and not cells[-1]:
            cells.pop()
        return collapse(" | ".join(cells))

    def walk(self, element: ET.Element) -> None:
        tag = element.tag
        if tag in METADATA:
            self.write(element.tail)
            return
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
            row = self._row(element)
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


@dataclass(frozen=True, slots=True, eq=False)
class Life:
    """Where a unit stands, the act, annex or protocol that numbers it, and the steps of the
    consolidation in which it came (0: it was there from the start) and went."""

    place: ET.Element
    came: int = 0
    went: int | None = None

    def ends_before(self, other: "Life") -> bool:
        return self.went is not None and self.went <= other.came


MAX_OF_ONE_NUMBER = 100
"""Units of one number in one place, when one was deleted. More of them refuse the file."""


@dataclass(slots=True)
class _Unit:
    kind: str
    number: str | None
    heading: str | None
    path: str | None = None
    included: bool = False
    lines: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    deleted_by: str | None = None
    life: Life | None = None


class Units:
    """Provisions in document order; all loose text gathers in one `txt` provision."""

    def __init__(self, line_for: Callable[[str], str] = str) -> None:
        """`line_for` gives the words that stand in the place of a unit that an act deleted."""
        self._line_for = line_for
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
        life: Life | None = None,
    ) -> None:
        """`number` is the one the text shows; `path` is for a unit that shows none but
        still has a fixed place; `included` says it comes from a file that the act's own
        text includes."""
        unit = _Unit(kind, number, heading, path, included, list(lines), list(notes), life=life)
        self._units.append(unit)
        self._counts[kind, included] += 1

    def delete(
        self,
        kind: str,
        number: str | None,
        act: str,
        *,
        heading: str | None = None,
        included: bool = False,
        life: Life | None = None,
    ) -> None:
        """A unit that `act` deleted: a line says so in its place, under the heading if that is
        still in force. It counts as a unit, so the ones behind it keep their paths."""
        line = self._line_for(act)
        self._units.append(_Unit(kind, number, heading, None, included, [line], [], act, life))
        self._counts[kind, included] += 1

    def deleted(self) -> dict[str, str]:
        """The act that deleted a unit, by the unit's path."""
        return {
            path: unit.deleted_by for path, unit, _ in self._placed() if unit.deleted_by is not None
        }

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
        return [
            NormalizedProvision(path=path, number=unit.number, heading=unit.heading, text=text)
            for path, unit, text in self._placed()
        ]

    def _placed(self) -> list[tuple[str, _Unit, str]]:
        """The units with a text, each with its path and that text."""
        units = [
            (position, unit, text)
            for position, unit in enumerate(self._units, start=1)
            if (text := _text(unit)).strip()
        ]
        paths: dict[int, str] = {}
        seen: dict[str, int] = {}
        followed = _followed([(position, unit) for position, unit, _ in units])
        # The act's own units take their paths first, so an included one never moves them.
        for position, unit, _ in sorted(units, key=lambda placed: placed[1].included):
            if unit.kind == TXT:
                base = TXT
            elif unit.path:
                base = unit.path
            elif unit.number:
                base = f"{unit.kind}_{unit.number}"
            else:
                base = f"{unit.kind}@{position}"
            shown = followed.get(position, position)
            if shown is None or (unit.deleted_by is not None and not unit.number):
                continue  # its path is taken, or nobody can say which one is gone
            seen[base] = seen.get(base, 0) + 1
            paths[shown] = base if seen[base] == 1 else f"{base}@{seen[base]}"
        return [(paths[at], unit, text) for at, unit, text in units if at in paths]


def _followed(units: list[tuple[int, _Unit]]) -> dict[int, int | None]:
    """Which units had one number after each other, as when an act deletes Article 5 and a later
    one puts in another. Together they have one path, so what happens to an article never moves
    another. By position: for the first of them the one that is shown, the one in force or else
    the last that went, and None for the others.

    They stand in one act, annex or protocol, and one went before the next came. Where a number
    stands twice at one time, the place holds more than one numbering, as when a file does not
    say where a protocol ends: then only neighbours can follow each other."""
    same: dict[tuple[int, str, bool, str], list[tuple[int, int, Life]]] = {}
    counts: Counter[tuple[int, str, bool]] = Counter()
    for position, unit in units:
        if unit.life is None or unit.kind == TXT or unit.path:
            continue
        place = id(unit.life.place), unit.kind, unit.included
        counts[place] += 1
        if unit.number:
            one = position, counts[place], unit.life
            same.setdefault((*place, unit.number), []).append(one)
    twice = {key[:3] for key, group in same.items() if _at_one_time([life for *_, life in group])}
    found: dict[int, int | None] = {}
    for key, group in same.items():
        if len(group) == 1 or all(life.went is None for *_, life in group):
            continue
        if len(group) > MAX_OF_ONE_NUMBER:
            msg = f"the Formex file has {len(group)} units {key[1]} {key[3][:20]} in one place"
            raise ParseError(msg)
        for slot in _slots(group, neighbours=key[:3] in twice):
            shown = max(slot, key=lambda one: float("inf") if one[2].went is None else one[2].went)
            found |= {position: None for position, *_ in slot}
            found[slot[0][0]] = shown[0]
    return found


def _at_one_time(lives: list[Life]) -> bool:
    """Whether two of them overlap."""
    ordered = sorted(lives, key=lambda life: life.came)
    return any(not one.ends_before(then) for one, then in itertools.pairwise(ordered))


def _slots(
    group: list[tuple[int, int, Life]], *, neighbours: bool
) -> list[list[tuple[int, int, Life]]]:
    slots: list[list[tuple[int, int, Life]]] = []
    for one in group:
        _, at, life = one
        for slot in reversed(slots):
            if neighbours and slot[-1][1] != at - 1:
                continue
            if all(life.ends_before(other) or other.ends_before(life) for *_, other in slot):
                slot.append(one)
                break
        else:
            slots.append([one])
    return slots


def _text(unit: _Unit) -> str:
    # Without text of its own a unit has its heading as text, also before its notes.
    lines = list(unit.lines) or [unit.heading or ""] * bool(unit.heading and unit.notes)
    lines += [f"note {n}: {note}" for n, note in enumerate(unit.notes, start=1)]
    return "\n".join(lines) or (unit.heading or "")
