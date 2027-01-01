"""A Formex formula as one line of text (W60).

A formula on paper uses height: a fraction has a bar, an index stands lower. In a line,
brackets and signs do that work, and the order of calculation must stay the same:

- `OP.CMP` and `OP.MATH` are codes: they become `=`, `≤`, `+` and so on (`_SIGNS`).
- `EXPR TYPE="BRACKET"` and its kind become `( )`, `[ ]`, `{ }` and `| |`.
- A fraction is `a / b`. A part of more than one term gets brackets, and so does the whole
  fraction when something stands right beside it, in the formula or in the sentence around
  it: `(a / b) x`. A whole number with a fraction of figures is a mixed number: `2 1/2`.
- An index is `x_i`, an exponent `x^2`, with brackets when it has more than one term.
- `∑`, `∏` and `∫` have their limits as index and exponent; a root is `√(x)`, a cube root
  `√[3](x)`, a bar above is `overline(x)`.

An element or code that is not known is shown by its name in square brackets, its text is
kept, and it is logged. So is a root or a bar of which the reach is not clear.

The text is written once, from left to right, in one list of pieces; a bracket that turns
out to be needed goes into a place kept for it. So the time follows the size of the formula,
however deep it is.
"""

import logging
import re
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass

log = logging.getLogger(__name__)

FORMULAS = frozenset({"FORMULA", "FORMULA.S"})
_SIGNS = {
    ("OP.CMP", "EQ"): "=",
    ("OP.CMP", "NE"): "≠",
    ("OP.CMP", "LT"): "<",
    ("OP.CMP", "GT"): ">",
    ("OP.CMP", "LE"): "≤",
    ("OP.CMP", "GE"): "≥",
    ("OP.CMP", "AP"): "≈",
    ("OP.MATH", "PLUS"): "+",
    ("OP.MATH", "MINUS"): "\N{MINUS SIGN}",
    ("OP.MATH", "PLUSMINUS"): "±",
    ("OP.MATH", "CARTPROD"): "\N{MULTIPLICATION SIGN}",
    ("OP.MATH", "MULT"): "·",
    ("OP.MATH", "DIV"): "/",
}
_BRACKETS = {"BRACKET": ("(", ")"), "SQBRACKET": ("[", "]"), "BRACE": ("{", "}"), "BAR": ("|", "|")}
_LARGE = {"SUM": "∑", "PRODUCT": "∏", "INTEGRAL": "∫"}
_SCRIPTS = {"IND": "_", "EXPONENT": "^"}
_PLACES = {"SUB": "_", "UNDER": "_", "SUP": "^", "OVER": "^"}  # `LOC` of an older `IND`
_NO_MARKUP = frozenset({"EXPR", "HT", "FT", "FMT.VALUE", "P", "TXT", *FORMULAS})
_DASHES = "-\N{HYPHEN}\N{EN DASH}\N{EM DASH}\N{MINUS SIGN}"
_SIGN_IN_FRONT = f"+±{_DASHES}"
# Beside one of these a fraction needs no brackets around it.
_APART = f"{_SIGN_IN_FRONT}=≠<>≤≥≈≡≝\N{MULTIPLICATION SIGN}·•*,;"
_BEFORE = frozenset(f"{_APART}([{{")
_AFTER = frozenset(f"{_APART}.:)]}}")
# In a sentence only these, right beside it, would take a part of the fraction for themselves.
_TOUCHES_IN_FRONT = frozenset(")]}|/^%‰°√÷")
_TOUCHES_BEHIND = frozenset("([{|/^_%‰°√∑∏∫÷")
# Beside these a displayed formula gets no space.
_QUOTATION_MARKS = "\"'“”„\u2018\u2019\u201a"
_OPENING = frozenset(f"([{{«/{_QUOTATION_MARKS}")
_CLOSING = frozenset(f")]}}».,;:!?%/{_QUOTATION_MARKS}")
_SIGN = f"[+±{_DASHES.replace('-', '')}-]"
_FIGURES = r"\d+(?:[.,]\d+)*"
_NAME = r"[^\W\d_]+['\u2019]?\d*"
_WORD = f"(?:{_FIGURES}|{_NAME})%?"
_SCRIPT = f"(?:\\d+|{_NAME})%?"  # no decimals: `x_1,2` is an index 1 with `,2` behind it
_IN_BRACKETS = r"\([^()]*\)"
_ONE_TERM = re.compile(
    rf"(?:√?{_WORD}|√?{_IN_BRACKETS}|overline{_IN_BRACKETS})(?:[_^](?:{_SIGN}?{_SCRIPT}|{_SIGN}|{_IN_BRACKETS}))*"
)
_ONE_INDEX = re.compile(rf"{_SIGN}?(?:[^\W_]+%?|[.*'°]+)|{_SIGN}")
_ONE_EXPONENT = re.compile(rf"{_SIGN}?(?:{_SCRIPT}|[.*'°]+)|{_SIGN}")
_ONE_WORD = re.compile(_WORD)
_NUMBER = re.compile(r"(\d+) ?/ ?(\d+)")
_WHOLE = re.compile(r"(?<![\w.,])\d+$")
_DEGREE = re.compile(r"\d+|[^\W\d_]")
_COMPARISON = re.compile("([=≠<>≤≥≈≡])")
_CUT_WORD = re.compile(r"\s[^\W\d_]{2,}$|[^\W\d_]{2}\s[^\W\d_]$")
_LONGEST_TERM = 60
_MOST_PIECES = 24

Item = str | ET.Element
Leaf = Callable[[ET.Element], str | None]


@dataclass(frozen=True, slots=True)
class Line:
    """A formula's text. `beside` is the text for when something stands right behind it that
    would take a part of its last fraction for itself."""

    text: str
    beside: str
    displayed: bool
    script_last: bool  # whether a letter behind it would become part of an index or a root
    number: bool  # whether it is a fraction of figures only, `1/2`
    cut: bool  # whether it ends in words, so that a letter behind it is the rest of a word

    def followed_by(self, character: str) -> str:
        """The text, when this character comes right behind it."""
        if self.cut and character.islower() and not self.displayed:
            return self.text
        word = character.isalnum()
        touched = (
            character in _TOUCHES_BEHIND and character != "%"
            if self.number
            else (word or character in _TOUCHES_BEHIND)
        )
        text = self.beside if touched else self.text
        spaced = character not in _CLOSING if self.displayed else character.isalpha()
        glued = word and (self.script_last or (spaced and text[-1:].isalnum()))
        return f"{text} " if glued or (self.displayed and spaced) else text


def formula(element: ET.Element, before: str, leaf: Leaf) -> Line:
    """The formula's text. `before` is the end of the text in front of it, if any. `leaf`
    gives the text of what is no part of formulas, a quotation mark or a note, or None when
    it does not know it."""
    divides = before.rstrip()[-1:]
    before = before[-1:]
    if divides and divides in "/÷" and before.isspace():
        touching = divides  # `y / ` divides by the whole fraction, also with a space
    else:
        touching = before if before.isalnum() or before in _TOUCHES_IN_FRONT else ""
    writer = _Writer(touching, leaf)
    writer.content(element)
    if writer.unknown:
        log.warning("a formula holds what the reader does not know: %s", ", ".join(writer.unknown))
    text = "".join(writer.out)
    writer.settle("")
    beside = "".join(writer.out)
    script_last = writer.after_part
    # Brackets of our own go again when all of it is one fraction of figures, `1/2`.
    ours = writer.wrapped_first and text[:1] == "(" and text[-1:] == ")"
    number = _NUMBER.fullmatch(text[1:-1] if ours else text)
    if number:
        text = "/".join(number.groups())
        beside = f"({text})"
        if before.isalnum():
            beside = f"{text} "  # one and a half: `1 1/2`
        elif touching:
            text = beside
        script_last = True
    behind = " " if writer.space_due else ""
    displayed = element.get("TYPE") == "OUTLINE"
    front = _in_front(before, element, text, displayed=displayed, bracketed=writer.wrapped_first)
    return Line(
        f"{front}{text}{behind}",
        f"{front}{beside}{behind}",
        displayed=displayed,
        script_last=script_last,
        number=number is not None,
        cut=_ends_in_words(element),
    )


def _ends_in_words(element: ET.Element) -> bool:
    """Whether the last text is words outside any emphasis, as in `is expressed i`: the
    publisher now and then ends a formula in the middle of a word. Words in a fraction, a
    script or a root are a part of that."""
    while _is_plain(element):
        if not len(element) or element[-1].tail:
            text = element[-1].tail if len(element) else element.text
            return _CUT_WORD.search(text or "") is not None
        element = element[-1]
    return False


def _is_plain(element: ET.Element) -> bool:
    """An expression without brackets or a fraction bar of its own."""
    groups = element.tag in ("EXPR", *FORMULAS) and element.get("TYPE") not in _BRACKETS
    return groups and not any(map(_is_bar, element))


def _in_front(
    before: str, element: ET.Element, text: str, *, displayed: bool, bracketed: bool
) -> str:
    """The space between a formula and the character in front of it."""
    if (element.text or "")[:1].isspace():
        return " "
    if not before or before.isspace():
        return ""
    if displayed:
        return "" if before in _OPENING else " "
    first = text[:1]
    apart = (
        (bracketed and before != "/")
        or (before.isdigit() and first.isdigit())
        or (before.isalpha() and (first.isalpha() or first in "√∑∏∫"))
        or (before in ",;:" and first.isalpha())
    )
    return " " if apart else ""


class _Writer:
    def __init__(self, before: str, leaf: Leaf) -> None:
        self.out: list[str] = []
        self.unknown: dict[str, None] = {}
        self.after_part = False  # whether a script, a root or a fraction has just ended
        self.wrapped_first = False  # whether the formula starts with a bracketed fraction
        self._leaf = leaf
        self._last = before  # the last character that shows
        self._first = True  # whether nothing is written yet
        self._start = True  # whether a group has just begun: no space, and a sign is a sign
        self._space = False  # whether a space is due before the next text
        self._piece = -1  # the place in `out` of the last text
        self._closed = (-1, -1)  # the places of the last bracket pair
        self._fraction: tuple[int, int] | None = None  # places for brackets around the last one

    @property
    def space_due(self) -> bool:
        return self._space

    # -- text

    def settle(self, following: str) -> None:
        """What follows the last fraction is known: put brackets around it if they are
        needed. "" is a letter or figure right behind the formula."""
        if self._fraction is None:
            return
        if following not in _AFTER:
            first, last = self._fraction
            self.out[first], self.out[last] = "(", ")"
            self._closed = (first, last)
            self.after_part = True
        self._fraction = None

    def _put(self, text: str) -> None:
        self.settle(text[0])
        apart = self.after_part and (text[0].isalnum() or text[0] in "∑∏∫√[")
        if (self._space or apart) and not self._start:
            self.out.append(" ")
        self._piece = len(self.out)
        self.out.append(text)
        self._last = text[-1]
        self._space = self._start = self._first = self.after_part = False

    def text(self, value: str | None) -> None:
        if not value:
            return
        words = value.split()
        if not words:
            self._space = True
            return
        self._space = self._space or value[0].isspace()
        self._put(" ".join(words))
        self._space = value[-1].isspace()

    def _sign(self, sign: str) -> None:
        if sign in _SIGN_IN_FRONT and (self._start or self._last in _APART):
            self._put(sign)
            self._start = True
            return
        self._space = True
        self._put(sign)
        self._space = True

    def _name(self, name: str) -> None:
        self.unknown[name] = None
        self._space = True
        self._put(f"[{name}]")
        self._space = True

    # -- groups

    def _open(self) -> int:
        """Begin a group: the place for its bracket, behind the space that is due."""
        if self._space and not self._start:
            self.out.append(" ")
        self.out.append("")
        self._space, self._start = False, True
        return len(self.out) - 1

    def _is_one(self, place: int, term: re.Pattern[str]) -> bool:
        """Whether what is written since `place` is one term, or stands in brackets."""
        if self._closed == (place + 1, len(self.out) - 1):
            return True
        pieces = self.out[place + 1 : place + 2 + _MOST_PIECES]
        if len(pieces) > _MOST_PIECES or sum(map(len, pieces)) > _LONGEST_TERM:
            return False
        return term.fullmatch("".join(pieces)) is not None

    def _part(self, items: Sequence[Item], *, under: bool) -> None:
        """One part of a fraction. A sign in front needs brackets under the bar only."""
        place = self._open()
        self._items(items)
        self._fraction, self._space, self.after_part = None, False, False
        if self._start and self._piece < place:
            return  # empty
        signed = not under and self.out[place + 1] == "\N{MINUS SIGN}"
        if not self._is_one(place + signed, _ONE_TERM):
            self.out[place] = "("
            self.out.append(")")
        self._start = False

    def _mixed(self, over: Sequence[Item], under: Sequence[Item]) -> bool:
        """Write a fraction of figures right behind a whole number as in `2 1/2`: in any
        other form it would be read as a factor."""
        if self._start and not self._first:
            return False  # a group has begun: the number stands in front of the group
        figures = [_figures(part) for part in (over, under)]
        if not all(figures):
            return False
        fraction = "/".join(figures)
        if self._first:  # the number stands in front of the formula
            if not self._last.isdigit():
                return False
            self.wrapped_first = True
            self._put(fraction)
        else:
            whole = _WHOLE.search(self.out[self._piece]) if self._last.isdigit() else None
            if whole is None or (whole.start() == 0 and self._joined(self._piece)):
                return False
            place = self._piece
            self.out[place : place + 1] = [self.out[place][: whole.start()], "", whole.group()]
            self.out += [f" {fraction}", ""]
            self._fraction = (place + 1, len(self.out) - 1)
            self._piece = len(self.out) - 2
        self._space, self._last, self.after_part = False, ")", self._fraction is None
        return True

    def _joined(self, piece: int) -> bool:
        """Whether a piece stands right behind a letter, a figure or the mark of an index."""
        places = range(piece - 1, -1, -1)
        before = next((self.out[place][-1] for place in places if self.out[place]), " ")
        return before.isalnum() or before in "_^.,"

    def _fraction_of(self, over: Sequence[Item], under: Sequence[Item]) -> None:
        if self._mixed(over, under):
            return
        self.settle("(")
        beside = bool(self._last) and self._last not in _BEFORE and (self._first or not self._start)
        if beside and not self._first:
            self._space = self._space or self._last not in "/:"
        first = self._first
        if beside and first:
            self.wrapped_first = True
        place = self._open()
        self._first = False
        self._part(over, under=False)
        self._sign("/")
        self._part(under, under=True)
        self.out.append("")
        self._fraction = (place, len(self.out) - 1)
        self._space = False
        if beside:
            self.settle("")
        self._last = ")"

    def _bracketed(
        self, opening: str, items: Sequence[Item], closing: str, *, whole: bool = False
    ) -> None:
        self._put(opening)
        place = self._piece
        self._start = True
        self._items(items, whole=whole)
        self._fraction, self.after_part, self._start = None, False, False
        self.out.append(closing)
        self._last = closing
        self._closed = (place, len(self.out) - 1)

    def _script(self, mark: str, element: ET.Element) -> None:
        self.settle(mark)
        if self._space and not self._start and self._last and self._last in _APART:
            self.out.append(" ")  # it belongs to what follows: `= _k p`
        before = (self._space, self._start, self._last, self._piece, self.after_part)
        self._space = False
        self.out.append(mark)
        place = len(self.out)
        self.out.append("")
        self._start, self._last, self.after_part = True, "", False
        self.content(element)
        self._fraction = None
        if self._piece < place:  # empty: as if it was not there
            self.out[place - 1] = ""
            self._space, self._start, self._last, self._piece, self.after_part = before
            return
        if not self._is_one(place, _ONE_INDEX if mark == "_" else _ONE_EXPONENT):
            self.out[place] = "("
            self.out.append(")")
        self._space = self._start = self._first = False
        self.after_part, self._last = True, ")"

    # -- elements

    def content(self, element: ET.Element) -> None:
        self._items(_items_of(element), whole=element.tag == "EXPR")

    def _items(self, items: Sequence[Item], *, whole: bool = False) -> None:
        """`whole` says that a bar between them is as wide as all of them."""
        if any(map(_is_bar, items)):
            self._with_bars(_apart(items), whole=whole)
            return
        done = 0
        for place, item in enumerate(items):
            if place < done:
                continue
            if isinstance(item, str):
                self.text(item)
            elif item.tag == "ROOT" and len(item) == 0:
                done = self._empty_root(items, place)
            else:
                self._element(item)

    def _with_bars(self, items: Sequence[Item], *, whole: bool) -> None:
        """The older fraction: a bar (`OVER` without content) between its two parts. No part
        goes past a comparison: `R = a / b`."""
        bars = [place for place, item in enumerate(items) if _is_bar(item)]
        done = compared = 0
        for number, bar in enumerate(bars):
            end = bars[number + 1] if number + 1 < len(bars) else len(items)
            for place in range(max(done, compared), bar):
                if _is_comparison(items[place]):
                    compared = place + 1
            begin = max(done, compared)
            end = next((n for n in range(bar + 1, end) if _is_comparison(items[n])), end)
            if whole and len(bars) == 1:
                start, stop = begin, end
            else:
                start, stop = _part_before(items, begin, bar), _part_after(items, bar, end)
            if start < 0 or stop < 0:
                self.unknown["the reach of a fraction bar"] = None
                self._items(items[done:bar])
                self._sign("/")
                done = bar + 1
                continue
            self._items(items[done:start])
            over, under = items[start:bar], items[bar + 1 : stop]
            self._space = self._space or (bool(over) and _is_spaced(over[0], 0))
            self._fraction_of(over, under)
            self._space = bool(under) and _is_spaced(under[-1], -1)
            done = stop
        self._items(items[done:])

    def _empty_root(self, items: Sequence[Item], place: int) -> int:
        """A root without an element of its own: it covers the expression or fraction behind
        it, or one word. Words in it are its degree, or else what it covers. Returns the
        place of the first item that is still to do."""
        root = items[place]
        words = "" if isinstance(root, str) else (root.text or "").strip()
        following = place + 1
        while following < len(items) and _is_blank(items[following]):
            following += 1
        behind = items[following] if following < len(items) else ""
        covers = not isinstance(behind, str) and behind.tag in ("EXPR", "FRACTION")
        self._put("√")
        first = self._piece
        if words and not (covers and _DEGREE.fullmatch(words)):
            covered: list[Item] = [words]
            following = place
        elif covers:
            covered = [behind]
            if words:
                self.out.append(f"[{words}]")
        else:
            self._start = True
            if not _ONE_WORD.fullmatch(_short([behind])):
                self.unknown["the reach of a root"] = None
            return place + 1
        self._start = True
        only = covered[0]
        if isinstance(only, str) or only.get("TYPE") != "BRACKET":
            self._bracketed("(", covered, ")")
        else:
            self._element(only)
        self._closed = (first, len(self.out) - 1)
        self.after_part = True
        return following + 1

    def _element(self, element: ET.Element) -> None:
        tag, kind = element.tag, element.get("TYPE", "")
        if tag.startswith("OP."):
            sign = _SIGNS.get((tag, kind))
            if sign is None:
                self._name(f"{tag} {kind}".strip())
            else:
                self._sign(sign)
            if _has_content(element):
                self.content(element)
        elif tag == "EXPR" and kind not in ("", "NONE"):
            opening, closing = _BRACKETS.get(kind, ("(", ")"))
            if kind not in _BRACKETS:
                self._name(kind)
                self._space = False
            self._bracketed(opening, _items_of(element), closing, whole=True)
        elif tag in _SCRIPTS or (tag == "HT" and kind in ("SUB", "SUP")):
            self._index(element, kind if tag == "HT" else element.get("LOC", ""))
        elif tag == "FRACTION" and _is_regular(element):
            self._fraction_of(*map(_items_of, element))
        elif tag in _LARGE:
            self._large(element)
        elif tag == "ROOT":
            self._root(element)
        elif tag == "OVERLINE":
            self._space = self._space or self._last.isalnum()
            self._bracketed("overline(", _items_of(element), ")")
        elif tag == "FUNCTION" and _is_only_a_sign(element):
            self._put("f")
        elif tag in _NO_MARKUP:
            self._space = self._space or tag == "P"
            self.content(element)
            self._space = self._space or tag == "P"
        else:
            self._other(element)

    def _other(self, element: ET.Element) -> None:
        known = self._leaf(element)
        if known is not None:
            self.text(known)
            return
        self._name(element.tag)
        self.content(element)
        self._space = True

    def _index(self, element: ET.Element, place: str) -> None:
        mark = _PLACES.get(place, _SCRIPTS.get(element.tag, "_"))
        above = place == "OVER" and len(element) == 0 and (element.text or "").strip()
        if above and above in _DASHES:
            before = self.out[self._piece] if self._piece == len(self.out) - 1 >= 0 else ""
            if before[-1:].isalpha() and not before[-2:-1].isalpha() and not self._space:
                self.out[self._piece] = f"{before[:-1]}overline({before[-1]})"
                self._last = ")"
                return
            self.unknown["what a bar above covers"] = None
        self._script(mark, element)

    def _large(self, element: ET.Element) -> None:
        self._put(_LARGE[element.tag])
        limits = [(element.find("UNDER"), "_"), (element.find("OVER"), "^")]
        for limit, mark in limits:
            if limit is not None:
                self._script(mark, limit)
        rest = [item for item in _items_of(element) if all(item is not n for n, _ in limits)]
        self._space = True
        self._items(rest)
        self._space = True

    def _root(self, element: ET.Element) -> None:
        self._put("√")
        place = self._piece
        if (degree := element.find("DEGREE")) is not None:
            self.out.append("[")
            self._start = True
            self.content(degree)
            self.out.append("]")
        self._start, self._space, self.after_part = True, False, False
        self._bracketed("(", [item for item in _items_of(element) if item is not degree], ")")
        self._closed = (place, len(self.out) - 1)
        self.after_part = True


def _items_of(element: ET.Element) -> list[Item]:
    """The element's texts and children, in order."""
    items: list[Item] = [element.text] if element.text else []
    for child in element:
        items.append(child)
        if child.tail:
            items.append(child.tail)
    return items


def _has_content(element: ET.Element) -> bool:
    return len(element) > 0 or bool((element.text or "").strip())


def _is_only_a_sign(function: ET.Element) -> bool:
    """Whether a function sign holds nothing, or only limits in which nothing stands."""
    if (function.text or "").strip():
        return False
    return all(
        limit.tag in ("OVER", "UNDER")
        and not (limit.tail or "").strip()
        and all(part.tag in (limit.tag, "IE") for part in limit.iter())
        and not "".join(limit.itertext()).strip()
        for limit in function
    )


def _is_bar(item: Item) -> bool:
    return not isinstance(item, str) and item.tag == "OVER" and not _has_content(item)


def _is_blank(item: Item) -> bool:
    return isinstance(item, str) and not item.strip()


def _is_spaced(item: Item, end: int) -> bool:
    return isinstance(item, str) and bool(item) and item[end].isspace()


def _is_comparison(item: Item) -> bool:
    if isinstance(item, str):
        return _COMPARISON.fullmatch(item) is not None
    return item.tag == "OP.CMP"


def _apart(items: Sequence[Item]) -> list[Item]:
    """The items with every comparison sign in a text as an item of its own."""
    apart: list[Item] = []
    for item in items:
        if isinstance(item, str):
            apart += [text for text in _COMPARISON.split(item) if text]
        else:
            apart.append(item)
    return apart


def _is_regular(fraction: ET.Element) -> bool:
    """Whether a fraction has its two parts and nothing else."""
    parts = [item if isinstance(item, str) else item.tag for item in _items_of(fraction)]
    return [part for part in parts if part.strip()] == ["DIVIDEND", "DIVISOR"]


def _figures(items: Sequence[Item]) -> str:
    """The whole number that is all of a part of a fraction, or nothing."""
    text = _short(items)
    return text if text.isdecimal() else ""


def _short(items: Sequence[Item]) -> str:
    """The text of a few items without markup, or `?`. It stops after some pieces: every level
    of a formula asks this, and none may read all that is inside it again."""
    text = ""
    for count, piece in enumerate(_plain(items)):
        text += piece
        if count >= _MOST_PIECES or len(text) > _LONGEST_TERM:
            return "?"
    return text.strip()


def _plain(items: Sequence[Item]) -> Iterator[str]:
    """The texts in the items, an empty one for each element, and `?` for one with a meaning."""
    for item in items:
        if isinstance(item, str):
            yield item
        elif item.tag not in _NO_MARKUP or item.get("TYPE") in (*_BRACKETS, "SUB", "SUP"):
            yield "?"
        else:
            yield ""
            yield from _plain(_items_of(item))


def _part_before(items: Sequence[Item], start: int, bar: int) -> int:
    """Where the part in front of a bar begins: the expression next to it, or everything when
    that is one text or element. -1 when that is not clear."""
    place = bar - 1
    while place > start and _is_blank(items[place]):
        place -= 1
    if place < start:
        return bar
    item = items[place]
    if not isinstance(item, str) and item.tag == "EXPR":
        return place
    alone = place == start or (place == start + 1 and _is_blank(items[start]))
    return place if alone else -1


def _part_after(items: Sequence[Item], bar: int, end: int) -> int:
    """Where the part behind a bar ends, as in `_part_before`."""
    place = bar + 1
    while place < end - 1 and _is_blank(items[place]):
        place += 1
    if place >= end:
        return end
    item = items[place]
    if not isinstance(item, str) and item.tag == "EXPR":
        return place + 1
    alone = place == end - 1 or (place == end - 2 and _is_blank(items[end - 1]))
    return place + 1 if alone else -1
