"""A Formex formula as one line of text (W60).

A formula on paper uses height: a fraction has a bar, an index stands lower. In a line,
brackets and signs do that work, and the order of calculation must stay the same:

- `OP.CMP` and `OP.MATH` are codes: they become `=`, `≤`, `+` and so on (`_SIGNS`).
- `EXPR TYPE="BRACKET"` and its kind become `( )`, `[ ]`, `{ }` and `| |`.
- A fraction is `a / b`. A part of more than one term gets brackets, and so does the whole
  fraction when something stands right beside it: `(a / b) x`.
- An index is `x_i`, an exponent `x^2`, with brackets when it has more than one term.
- `∑`, `∏` and `∫` have their limits as index and exponent; a root is `√(x)`, a cube root
  `√[3](x)`, a bar above is `overline(x)`.

An element or code that is not known is shown by its name in square brackets, its text is
kept, and it is logged. The text is written once, from left to right, in one list of pieces;
a bracket that turns out to be needed goes into a place kept for it. So the time follows the
size of the formula, however deep it is.
"""

import logging
import re
import xml.etree.ElementTree as ET
from collections.abc import Callable, Sequence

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
_BEFORE = frozenset(f"{_APART}([{{|")
_AFTER = frozenset(f"{_APART}.:)]}}|")
_SIGN = f"[+±{_DASHES.replace('-', '')}-]"
_WORD = r"(?:\d+(?:[.,]\d+)*|[^\W\d_]+['\u2019]?\d*)%?"
_IN_BRACKETS = r"\([^()]*\)"
_ONE_TERM = re.compile(
    rf"(?:√?{_WORD}|√?{_IN_BRACKETS}|overline{_IN_BRACKETS})(?:[_^](?:{_SIGN}?{_WORD}|{_SIGN}|{_IN_BRACKETS}))*"
)
_ONE_INDEX = re.compile(rf"{_SIGN}?(?:[^\W_]+(?:[.,]\d+)?%?|[.*'°]+)|{_SIGN}")
_ONE_EXPONENT = re.compile(rf"{_SIGN}?(?:{_WORD}|[.*'°]+)|{_SIGN}")
_NUMBER = re.compile(r"\(?(\d+) / (\d+)\)?")
_LONGEST_TERM = 60
_MOST_PIECES = 24

Item = str | ET.Element
Leaf = Callable[[ET.Element], str | None]


def formula(element: ET.Element, before: str, leaf: Leaf) -> tuple[str, str]:
    """The formula's text, and that text for when a letter or figure follows right behind it.
    `before` is the character right in front of it, if any. `leaf` gives the text of what is
    no part of formulas, a quotation mark or a note, or None when it does not know it."""
    writer = _Writer(before, leaf)
    writer.content(element)
    if writer.unknown:
        log.warning("a formula holds what the reader does not know: %s", ", ".join(writer.unknown))
    text = "".join(writer.out)
    if number := _NUMBER.fullmatch(text):  # one and a half: `1 1/2`
        text = "/".join(number.groups())
        beside = f"{text} "
    else:
        writer.settle("")
        beside = "".join(writer.out) + " " * writer.after_part
    in_front = " " if (element.text or "")[:1].isspace() else ""
    if before.isalnum() and (writer.wrapped_first or (before.isdigit() and text[:1].isdigit())):
        in_front = " "
    behind = " " if writer.space_due else ""
    return f"{in_front}{text}{behind}", f"{in_front}{beside}{behind}"


class _Writer:
    def __init__(self, before: str, leaf: Leaf) -> None:
        self.out: list[str] = []
        self.unknown: dict[str, None] = {}
        self.after_part = False  # whether a script, a root or a fraction has just ended
        self.wrapped_first = False  # whether the formula starts with a bracketed fraction
        self._leaf = leaf
        self._last = before if before.isalnum() else ""  # the last character that shows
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

    def _fraction_of(self, over: Sequence[Item], under: Sequence[Item]) -> None:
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
        bars = [place for place, item in enumerate(items) if _is_bar(item)]
        if bars:
            self._with_bars(items, bars, whole=whole)
            return
        skip = False
        for place, item in enumerate(items):
            if skip:
                skip = False
            elif isinstance(item, str):
                self.text(item)
            elif item.tag == "ROOT" and len(item) == 0:
                following = _next(items, place)
                skip = self._empty_root(item, following)
            else:
                self._element(item)

    def _with_bars(self, items: Sequence[Item], bars: list[int], *, whole: bool) -> None:
        """The older fraction: a bar (`OVER` without content) between its two parts."""
        done = 0
        for number, bar in enumerate(bars):
            end = bars[number + 1] if number + 1 < len(bars) else len(items)
            if whole and len(bars) == 1:
                start, stop = 0, len(items)
                first = items[0]
                if isinstance(first, str) and first.lstrip().startswith("="):
                    self._sign("=")
                    items = [first.lstrip()[1:], *items[1:]]
            else:
                start, stop = _part_before(items, done, bar), _part_after(items, bar, end)
            if start < 0 or stop < 0:
                self.unknown["the reach of a fraction bar"] = None
                self._items(items[done:bar])
                self._sign("/")
                done = bar + 1
                continue
            self._items(items[done:start])
            self._fraction_of(items[start:bar], items[bar + 1 : stop])
            done = stop
        self._items(items[done:])

    def _empty_root(self, root: ET.Element, following: ET.Element | None) -> bool:
        """A root without an expression of its own, and whether it took the one behind it.
        Words in it are its degree."""
        self._put("√")
        place = self._piece
        degree = (root.text or "").strip()
        if degree:
            self.out.append(f"[{degree}]")
        self._start = True
        if following is None:
            return False
        self._bracketed("(", [following], ")")
        self._closed = (place, len(self.out) - 1)
        self.after_part = True
        return True

    def _element(self, element: ET.Element) -> None:
        tag, kind = element.tag, element.get("TYPE", "")
        if tag.startswith("OP."):
            sign = _SIGNS.get((tag, kind))
            if sign is None:
                self._name(f"{tag} {kind}".strip())
            else:
                self._sign(sign)
        elif tag == "EXPR" and kind not in ("", "NONE"):
            opening, closing = _BRACKETS.get(kind, ("(", ")"))
            if kind not in _BRACKETS:
                self._name(kind)
                self._space = False
            self._bracketed(opening, _items_of(element), closing, whole=True)
        elif tag in _SCRIPTS or (tag == "HT" and kind in ("SUB", "SUP")):
            self._index(element, kind if tag == "HT" else element.get("LOC", ""))
        elif tag == "FRACTION":
            parts = [element.find("DIVIDEND"), element.find("DIVISOR")]
            self._fraction_of(*(_items_of(part) if part is not None else [] for part in parts))
        elif tag in _LARGE:
            self._large(element)
        elif tag == "ROOT":
            self._root(element)
        elif tag == "OVERLINE":
            self._bracketed("overline(", _items_of(element), ")")
        elif tag == "FUNCTION" and not _has_content(element):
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
        above = place == "OVER" and (element.text or "").strip()
        if above and above in _DASHES and self._piece >= 0 and not self._space:
            before = self.out[self._piece]
            if before[-1].isalpha() and self._piece == len(self.out) - 1:
                self.out[self._piece] = f"{before[:-1]}overline({before[-1]})"
                self._last = ")"
                return
        self._script(mark, element)

    def _large(self, element: ET.Element) -> None:
        self._put(_LARGE[element.tag])
        for limit, mark in (("UNDER", "_"), ("OVER", "^")):
            if (part := element.find(limit)) is not None:
                self._script(mark, part)
        rest = [child for child in element if child.tag not in ("UNDER", "OVER")]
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


def _is_bar(item: Item) -> bool:
    return not isinstance(item, str) and item.tag == "OVER" and not _has_content(item)


def _is_blank(item: Item) -> bool:
    return isinstance(item, str) and not item.strip()


def _next(items: Sequence[Item], place: int) -> ET.Element | None:
    """The expression right behind an item, if there is one."""
    following = items[place + 1] if place + 1 < len(items) else None
    if following is None or isinstance(following, str) or following.tag != "EXPR":
        return None
    return following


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
    return place if alone and not (isinstance(item, str) and "=" in item) else -1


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
    return place + 1 if alone and not (isinstance(item, str) and "=" in item) else -1
