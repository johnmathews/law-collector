"""What later acts changed in a consolidated Formex file (W86).

The EU keeps a deleted passage in the file with its whole text, between two processing
instructions:

    <?CLG.MDFO ID="O028001M006000" IDREF="C028..." ACTION="DELETED" ACTIVE.DOC="32025D1096" ...?>
    <?CLG.MDFC ID="C028001M006000" IDREF="O028001M006000"?>

`read_in_force` builds the tree without it. The text between the marks is left out, and so is
every element that begins and ends there. One that is only partly there keeps its place. The
other changes (`REPLACED`, `INSERTED`, `RENUMBERED`, `REPEALED`) hold the text in force.

**Marks inside each other.** The id of a mark begins with the step of the consolidation that
made it (28). Text in a deletion is in force again only when a later act filled the place: its
mark comes after the deletion, by step and within one step by the file's list of acts, and it
stands level with it, in the same element. A mark deeper in the passage changes a word of what
is gone. There is one order for all changes: the step, which follows the date from which a change
applies, and within a step the place in the list. A corrigendum counts from the first step of the
act that it corrects, also one that deletes; when the file does not say where that act stands,
the text stays deleted. Each corrigendum is reported (`InForce.remarks`), because only a person can
see that nothing in force is hidden.

**A unit that is gone.** An article, recital or annex of which nothing is left keeps its element,
with its label and the attribute `DELETED`, the act that did it. When its element itself was not
deleted, but all that is in it, the attribute is `CUT` and the heading stays. The act is that of
the last piece to go, and a piece went with its first deletion. `CAME` and `WENT` are the steps
in which a unit came and went, by which `text.Units` sees that a number is in use again. A unit
whose number a later act gave it, by a change inside its label, came with that change.

`Acts` gives the words that stand in the place of such a unit: "Deleted by Council Decision
(CFSP) 2025/1096", in the language of the text. The file names each act with its whole title
(`FAM.COMP`). Where that has the act's own number neither in front nor in brackets at the end, the
line has the CELEX number.

What leaves room for doubt is refused: a deletion that never ends, a mark of a kind nobody knows,
an order that cannot be told, and a later act that changed all of a deleted passage from inside.
Several later acts that did so together are a remark.
"""

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field

from lawc.collectors.base import ParseError
from lawc.collectors.eu_cellar.text import render

DELETED, CUT = "lawc.deleted", "lawc.cut"
CAME, WENT = "lawc.came", "lawc.went"
_LABEL = {"ARTICLE": "TI.ART", "CONSID": "NO.P", "CONS.ANNEX": "TITLE", "ANNEX": "TITLE"}
_HEADING = "STI.ART"
_NUMBERS = frozenset({"TI.ART", "NO.P", "NO.PARAG"})
_QUOTATION = "QUOT.S"
_INCLUDE = "INCL.ELEMENT"
MAX_CELEX = 40
"""Characters of a CELEX number; the longest have about 20."""
MAX_DEPTH = 200
"""Elements inside each other. The deepest of 179,387 stored files has 40."""
MAX_MARKS = 40
"""Changes inside each other. The deepest of 12,294 consolidated files has 10."""
MAX_REMARKS = 20
"""How many remarks of a file are kept; the rest are counted."""
MAX_MARK, MAX_ID = 500, 40
"""Characters of a mark and of its id. The longest of 4.3 million marks has 249, and an id 14."""
_BEGINS, _ENDS = "CLG.MDFO", "CLG.MDFC"
_ATTRIBUTE = re.compile(r"""(?<![\w.])([\w.]++)\s*+=\s*+(?:"([^"]*+)"|'([^']*+)')""")
_MARK = b"<?CLG.MDF"
_ACTION = re.compile(rb"""\sACTION\s*=\s*["'](\w+)["']""")
_FILLS = frozenset({"REPLACED", "INSERTED", "RENUMBERED"})
_KNOWN = frozenset({b"DELETED", b"REPLACED", b"INSERTED", b"RENUMBERED", b"REPEALED"})
_NUMBER_OF_AN_ANNEX = re.compile(r"\b(?:[IVXLCDM]+|\d+[a-z]?)\W*$")
_IN_A_LABEL = re.compile(r"\d|^\W*\w{1,12}\W*$")
"""In the characters of the label of an article or recital: its number, or a piece of one."""
_STEP = re.compile(r"O(\d{1,6})(\d{3})M\d+")  # an id has MAX_ID characters at most
_CORRIGENDUM = re.compile(r"R\(\d+\)$")


def has_deletions(body: bytes) -> bool:
    """Whether a file marks something as deleted. ParseError for a mark of an unknown kind."""
    found, at = False, body.find(_MARK)
    while at >= 0:
        end = body.find(b"?>", at, at + MAX_MARK)
        if end < 0:
            msg = f"the Formex file has a mark of more than {MAX_MARK} characters"
            raise ParseError(f"{msg}: {body[at : at + 120]!r}")
        mark = body[at + 2 : end]
        name = mark.split(maxsplit=1)[0] if mark else b""
        action = _ACTION.search(mark) if name == _BEGINS.encode() else None
        if name != _ENDS.encode() and (action is None or action[1] not in _KNOWN):
            msg = f"the Formex file has a mark of an unknown kind: {body[at : at + 120]!r}"
            raise ParseError(msg)
        found = found or (action is not None and action[1] == b"DELETED")
        at = body.find(_MARK, end)
    return found


@dataclass(slots=True, eq=False)
class _Open:
    """An element that has begun and not ended."""

    tag: str
    attributes: dict[str, str]
    node: ET.Element | None = None  # None while it stands in a deletion and was left out
    part: str = ""  # what it is of its unit: `label`, `heading` or the body
    noted: bool = False  # part of a note that is kept apart


@dataclass(slots=True, eq=False)
class _Mark:
    """A change that has begun and not ended."""

    id: str
    action: str
    act: str
    inside: _Open | None  # the element it stands in
    step: int | None  # of the consolidation, by its id
    before: list["_Mark"]  # the deletions that held when it began
    since: int  # the characters of the file before it
    characters: int = 0  # in it, once it has ended
    by_a_later_act: int = 0  # the most that one changed from inside
    by_later_acts: int = 0  # what they changed together
    counted: int = 0  # of a change: what the changes inside it already count for


@dataclass(slots=True, eq=False)
class _Unit:
    """The article, recital or annex that is being read."""

    element: _Open
    gone: _Mark | None  # the deletion its element stands in
    marks: int = 0  # how many changes are open around it
    labelled: bool = False  # its label has begun
    numbered: bool = False  # and its number is complete
    in_force: bool = False  # whether something of its body is
    body: list[_Mark] = field(default_factory=list)  # the first deletion of each piece
    heading: list[_Mark] = field(default_factory=list)


class InForce:
    """A parser target that builds the tree of the text in force."""

    def __init__(self, body: bytes) -> None:
        self._tree = ET.TreeBuilder()
        self._stack: list[_Open] = []
        self._marks: list[_Mark] = []
        self._gone: list[_Mark] = []  # the deletions that hold for the text here
        self._earliest: _Mark | None = None  # the first of them, when it was asked for
        self._characters = 0  # that count for a mark, up to here
        self._unit: _Unit | None = None
        self._quotations = 0
        self._acts: dict[str, int] = {}  # their places in the file's list
        self._celex: list[str] | None = None
        self._note: tuple[ET.TreeBuilder, _Open, int] | None = None
        self._notes: dict[str, ET.Element] = {}  # those that stand in a deletion
        self.remarks: list[str] = []
        """What a person should look at, each a kind, a colon and the place: the first
        `MAX_REMARKS` of them."""
        self.remarked = 0
        self._body = body
        self._steps: dict[str, tuple[int, bool]] | None = None  # `_steps_of_acts`, when needed

    # -- the parser's events -- #

    def start(self, tag: str, attributes: dict[str, str]) -> None:
        if len(self._stack) >= MAX_DEPTH:
            msg = f"the Formex file has more than {MAX_DEPTH} elements nested in each other"
            raise ParseError(msg)
        element = _Open(tag, attributes)
        is_unit = tag in _LABEL and self._unit is None and not self._quotations
        if is_unit:
            self._unit = _Unit(element, self._first(), len(self._marks))
            if came := self._came():
                element.attributes = attributes | {CAME: str(came)}
        else:
            element.part = self._part(tag)
        if not self._gone or is_unit or self._is_kept(element):
            element.node = self._tree.start(tag, element.attributes)
        if tag == _INCLUDE and not self._gone and self._unit is not None and not element.part:
            self._unit.in_force = True
        if tag == _QUOTATION:
            self._quotations += 1
        elif tag == "NO.CELEX":
            self._celex = []
        self._stack.append(element)
        self._start_note(element)

    def end(self, tag: str) -> None:
        element = self._stack.pop()
        if self._note is not None:
            self._end_note(element)
        if self._unit is not None and self._unit.element is element:
            self._end_unit(self._unit)
            self._unit = None
        if element.node is not None:
            self._tree.end(tag)
        if tag == _QUOTATION:
            self._quotations -= 1
        elif tag == "NO.CELEX" and self._celex is not None:
            self._acts.setdefault(full_celex("".join(self._celex).strip()), len(self._acts))
            self._celex = None

    def data(self, text: str) -> None:
        inside = self._stack[-1] if self._stack else None
        if self._celex is not None:
            self._celex.append(text)
        if not self._gone or (inside is not None and self._is_kept(inside)):
            self._tree.data(text)
        if self._note is not None and len(self._gone) <= self._note[2]:
            self._note[0].data(text)
        if not (characters := len(text.strip())):
            return
        if not any(element.tag in _NUMBERS for element in self._stack[-3:]):
            self._characters += characters
        self._date_by_number(inside, text)
        self._piece(inside)

    def pi(self, target: str, text: str | None = None) -> None:
        if target not in (_BEGINS, _ENDS):
            return
        mark = {name: a or b for name, a, b in _ATTRIBUTE.findall(text or "")}
        if target == _BEGINS:
            self._begin(mark)
        else:
            self._end(mark.get("IDREF", ""))

    def close(self) -> ET.Element:
        for mark in self._marks:
            if mark.action == "DELETED":
                msg = f"a deletion of the Formex file has no end (mark {mark.id} of {mark.act})"
                raise ParseError(msg)
        root: ET.Element | None = self._tree.close()
        if root is None:
            msg = "a Formex file is deleted as a whole"
            raise ParseError(msg)
        self._give_back_notes(root)
        return root

    # -- the marks -- #

    def _begin(self, given: dict[str, str]) -> None:
        act = given.get("ACTIVE.DOC", "")
        inside = self._stack[-1] if self._stack else None
        mark = _Mark(
            given.get("ID", ""),
            given.get("ACTION", ""),
            full_celex(act),
            inside,
            _step_of(given.get("ID", "")),
            self._gone,
            self._characters,
        )
        if any(mark.id == other.id for other in self._marks):
            msg = f"a deletion or other change begins twice (mark {mark.id} of {mark.act})"
            raise ParseError(msg)
        if len(mark.id) > MAX_ID or len(act) > MAX_CELEX:
            msg = f"a mark of the Formex file has a longer id or act than any ({mark.id[:40]})"
            raise ParseError(msg)
        if len(self._marks) >= MAX_MARKS:
            msg = f"the Formex file has more than {MAX_MARKS} marks inside each other"
            raise ParseError(msg)
        if self._gone and mark.action in _FILLS:
            for deletion in self._gone:
                if mark.inside is not deletion.inside:
                    continue
                if _CORRIGENDUM.search(mark.act):
                    if self._order(mark) >= self._order(deletion):
                        self._remark(mark, deletion)
                        break
                elif self._order(mark) == (deletion.step, -1) and mark.act != deletion.act:
                    kind = "a change in a deletion, by an act of that step that the file does not"
                    self._add_remark(f"{kind} list", mark, f", in {deletion.id} of {deletion.act}")
                    break
        self._marks.append(mark)
        self._hold(self._with(self._gone, mark))

    def _end(self, of: str) -> None:
        mark = next((mark for mark in reversed(self._marks) if mark.id == of), None)
        if mark is None:
            return  # 32008R0149 has an end without a beginning
        is_last = self._marks[-1] is mark
        self._marks.remove(mark)
        mark.characters = self._characters - mark.since
        if mark.action == "DELETED":
            if 0 < mark.characters == mark.by_a_later_act:
                msg = (
                    f"a later act changed all the text of a deletion from inside "
                    f"(mark {mark.id} of {mark.act}): nobody can say whether it is in force"
                )
                raise ParseError(msg)
            if 0 < mark.characters == mark.by_later_acts:
                self._add_remark("later acts together changed all of a deletion", mark)
        elif mark.action in _FILLS and mark.characters:
            for deletion in self._gone:
                if deletion.inside is mark.inside or not self._is_later(mark, deletion):
                    continue
                deletion.by_a_later_act = max(deletion.by_a_later_act, mark.characters)
                if mark.counted < mark.characters:  # not what a change inside this one was
                    deletion.by_later_acts += mark.characters - mark.counted
            for around in self._marks:
                around.counted += mark.characters - mark.counted
        gone = mark.before
        if not is_last:  # it ends before one that began in it
            gone = []
            for other in self._marks:
                other.before, gone = gone, self._with(gone, other)
        self._hold(gone)

    def _with(self, gone: list[_Mark], mark: _Mark) -> list[_Mark]:
        """The deletions that hold inside a mark, of those that hold around it."""
        if mark.action == "DELETED":
            return [*gone, mark]
        if mark.action in _FILLS:
            return [deletion for deletion in gone if not self._fills(mark, deletion)]
        return gone

    def _hold(self, gone: list[_Mark]) -> None:
        """These deletions hold from here on."""
        was_gone, self._gone, self._earliest = bool(self._gone), gone, None
        if was_gone and not gone:
            for element in self._stack:  # in force from now on: it keeps its place
                if element.node is None:
                    element.node = self._tree.start(element.tag, element.attributes)

    def _fills(self, mark: _Mark, deletion: _Mark) -> bool:
        return mark.inside is deletion.inside and self._is_later(mark, deletion)

    def _remark(self, mark: _Mark, deletion: _Mark) -> None:
        whose = "a corrigendum"
        if self._corrected(mark) is None:
            whose += " of an unknown act"
        elif self._steps and self._steps[_CORRIGENDUM.sub("", mark.act)][1]:
            whose += " of an act with several steps"  # which one it corrects, nobody can say
        self._add_remark(f"{whose} in a deletion", mark, f", in {deletion.id} of {deletion.act}")

    def _add_remark(self, kind: str, mark: _Mark, more: str = "") -> None:
        self.remarked += 1
        if len(self.remarks) >= MAX_REMARKS:
            return
        unit = self._unit.element if self._unit is not None else None
        place = f" in {unit.tag} {unit.attributes.get('IDENTIFIER', '')[:20]}" if unit else ""
        self.remarks.append(f"{kind}: {mark.id} of {mark.act}{more}{place.rstrip()}")

    def _is_later(self, mark: _Mark, deletion: _Mark) -> bool:
        """Whether a change was made to what the deletion left. A corrigendum counts from the act
        that it corrects, by the first step of that act; a change by one whose act has no known
        place does not count. In one step the list of acts must name the act that deleted."""
        made, gone = self._order(mark), self._order(deletion)
        if _CORRIGENDUM.search(mark.act):
            if (corrected := self._corrected(mark)) is None:
                return False
            made = min(made, corrected)
        if _CORRIGENDUM.search(deletion.act):
            gone = min(gone, self._corrected(deletion) or gone)
        if made > gone == (made[0], -1):
            msg = (
                f"the Formex file does not say which came first, {mark.id} of {mark.act} or the "
                f"deletion {deletion.id} of {deletion.act}"
            )
            raise ParseError(msg)
        return made > gone

    def _corrected(self, mark: _Mark) -> tuple[int, int] | None:
        """The order of the act that a corrigendum corrects."""
        act = _CORRIGENDUM.sub("", mark.act)
        if self._steps is None:
            self._steps = _steps_of_acts(self._body)
        if act not in self._acts or act not in self._steps:
            return None
        return self._steps[act][0], self._acts[act]

    def _order(self, mark: _Mark) -> tuple[int, int]:
        """When a change was made: its step, and the place of its act in the list of acts."""
        if (step := mark.step) is None:
            msg = f"a mark inside a deletion does not say when it was made ({mark.id[:40]})"
            raise ParseError(msg)
        corrected = self._acts.get(_CORRIGENDUM.sub("", mark.act), -1)
        return step, self._acts.get(mark.act, corrected)

    def _first(self) -> _Mark | None:
        """The deletion that took the text here away first."""
        if len(self._gone) < 2:
            return self._gone[0] if self._gone else None
        if self._earliest is None:
            self._earliest = min(self._gone, key=self._order)
        return self._earliest

    # -- the units -- #

    def _part(self, tag: str) -> str:
        if self._unit is None:
            return ""
        if part := self._stack[-1].part:
            return part
        if tag == _HEADING:
            return "heading"
        if tag != _LABEL[self._unit.element.tag] or self._unit.labelled:
            return ""
        self._unit.labelled = True
        return "label"

    def _is_kept(self, element: _Open) -> bool:
        """The label of a unit that is deleted stays, to say which one is gone."""
        return element.part == "label" and self._unit is not None and self._unit.gone is not None

    def _piece(self, inside: _Open | None) -> None:
        if (unit := self._unit) is None or inside is None or inside.part == "label":
            return
        if first := self._first():
            pieces = unit.heading if inside.part else unit.body
            if not pieces or pieces[-1] is not first:
                pieces.append(first)
        elif not inside.part:
            unit.in_force = True

    def _came(self) -> int:
        """The step in which the unit that begins here was put in, or 0."""
        parent = self._stack[-1] if self._stack else None
        marks = [mark for mark in self._marks if mark.action in _FILLS]
        steps = [mark.step or 0 for mark in marks if mark.inside is parent]
        return min(steps) if steps else (marks[-1].step or 0) if marks else 0

    def _date_by_number(self, inside: _Open | None, text: str) -> None:
        """A unit came when it got its number, if a later act gave it that: another unit had the
        number before. The number of an annex ends the first line of its title."""
        unit, node = self._unit, self._unit.element.node if self._unit is not None else None
        if unit is None or node is None or inside is None or inside.part != "label":
            return
        of_an_annex = _LABEL[unit.element.tag] == "TITLE"
        if unit.numbered or not (_NUMBER_OF_AN_ANNEX if of_an_annex else _IN_A_LABEL).search(text):
            return
        unit.numbered = of_an_annex
        within = self._marks[unit.marks :]
        if any(mark.action == "DELETED" for mark in within):
            return
        given = [mark.step or 0 for mark in within if mark.action in _FILLS]
        node.set(CAME, str(max(int(node.get(CAME, "0")), *given, 0)))

    def _end_unit(self, unit: _Unit) -> None:
        node = unit.element.node
        if unit.in_force or node is None or not (unit.body or unit.gone):
            return
        pieces = unit.body or unit.heading or ([unit.gone] if unit.gone else [])
        last = pieces[0]
        for piece in pieces[1:]:
            if self._order(piece) > self._order(last):
                last = piece
        node.set(CUT if unit.gone is None else DELETED, last.act)
        if step := last.step:
            node.set(WENT, str(step))

    # -- the notes -- #

    def _start_note(self, element: _Open) -> None:
        """A note that stands in a deletion is kept apart: text in force may refer to it."""
        if self._note is not None:
            if len(self._gone) <= self._note[2]:
                element.noted = True
                self._note[0].start(element.tag, element.attributes)
        elif self._gone and element.tag == "NOTE" and element.attributes.get("NOTE.ID"):
            tree = ET.TreeBuilder()
            tree.start(element.tag, element.attributes)
            element.noted = True
            self._note = tree, element, len(self._gone)

    def _end_note(self, element: _Open) -> None:
        if self._note is None:
            return
        tree, note, _ = self._note
        if element.noted:
            tree.end(element.tag)
        if element is note:
            self._note = None
            self._notes.setdefault(note.attributes["NOTE.ID"], tree.close())

    def _give_back_notes(self, root: ET.Element) -> None:
        if not self._notes:
            return
        there = {note.get("NOTE.ID") for note in root.iter("NOTE")}
        for note in list(root.iter("NOTE")):
            name = note.get("NOTE.REF", "")
            own = len(note) or (note.text or "").strip()
            if name in there or own or (kept := self._notes.pop(name, None)) is None:
                continue
            note.text = kept.text
            note.extend(kept)


def _step_of(mark_id: str) -> int | None:
    found = _STEP.fullmatch(mark_id)
    return int(found[1] + found[2]) if found else None


def _steps_of_acts(body: bytes) -> dict[str, tuple[int, bool]]:
    """The first step in which each act changed the file, and whether there are others.
    `has_deletions` checked the marks."""
    steps: dict[str, tuple[int, bool]] = {}
    at = body.find(_MARK)
    while at >= 0:
        end = body.find(b"?>", at)
        mark = {
            n: a or b for n, a, b in _ATTRIBUTE.findall(body[at:end].decode("utf-8", "replace"))
        }
        if (step := _step_of(mark.get("ID", ""))) is not None:
            act = full_celex(mark.get("ACTIVE.DOC", ""))
            first, more = steps.get(act, (step, False))
            steps[act] = min(first, step), more or step != first
        at = body.find(_MARK, end)
    return steps


def read_in_force(body: bytes) -> tuple[ET.Element, list[str], int]:
    """The tree of a file without what was deleted, what a person should look at, and how often.
    ET.ParseError when the file is not well-formed."""
    target = InForce(body)
    root: ET.Element = ET.fromstring(body, ET.XMLParser(target=target))  # noqa: S314 - `read_xml` checked it
    return root, target.remarks, target.remarked


_LINES = {
    "EN": "Deleted by {}",
    "NL": "Geschrapt bij {}",
    "DE": "Gestrichen durch {}",
    "FR": "Supprimé par {}",
}
_CELEX = re.compile(r"\d(\d{4})[A-Z]+0*(\d+)")
_SHORT_CELEX = re.compile(r"(\d)(\d\d)([A-Z].*)")  # 376R2615, of the oldest files
# The start of a title, up to the number: `Council Decision 2013/760/CFSP`.
_NAME = re.compile(
    r"[^\d:;]{4,80}?\s(\d{1,5}/\d{1,5})(?:/[^\W\d_]{1,12}(?:, ?[^\W\d_]{1,12}){0,3}(?=[\s:,]|$))?"
)
# The end of a title that begins with another number: `[2026/41]`, `(ECB/2015/34)`.
_LAST_NUMBER = re.compile(r"[\[(](?:ECB/)?(\d{4})/(\d{1,5})[\])]\W*$")


def full_celex(number: str) -> str:
    """A CELEX number with its year in four figures."""
    if (short := _SHORT_CELEX.fullmatch(number)) is None:
        return number
    sector, year, rest = short.groups()
    return f"{sector}{'19' if year >= '50' else '20'}{year}{rest}"


class Acts:
    """The acts that changed a consolidated text, and how the text names them."""

    def __init__(self, root: ET.Element, language: str | None) -> None:
        self._language = (language or "").upper()
        self._titles: dict[str, ET.Element] = {}
        self._lines: dict[str, str] = {}
        for data in root.iter("BIB.DATA"):
            number, title = (data.findtext("NO.CELEX") or "").strip(), data.find("TITLE")
            if number and title is not None:
                self._titles.setdefault(full_celex(number), title)

    def line(self, act: str) -> str:
        """What stands in the place of a unit that `act` deleted."""
        if act not in self._lines:
            words = _LINES.get(self._language, _LINES["EN"])
            line = words.format(self._name(full_celex(act))) if act else words.split()[0]
            self._lines[act] = line
        return self._lines[act]

    def _name(self, celex: str) -> str:
        title = " ".join(render(self._titles.get(celex)))
        found, own, last = _NAME.match(title), _CELEX.match(celex), _LAST_NUMBER.search(title)
        if found is None or own is None:
            return celex
        in_brackets = last is not None and (last[1], last[2].lstrip("0")) == own.groups()
        if not in_brackets and own[2] not in (n.lstrip("0") for n in found[1].split("/")):
            return celex  # the number of another act, that this one changes
        name = found[0]
        return name[0].lower() + name[1:] if self._language == "FR" else name
