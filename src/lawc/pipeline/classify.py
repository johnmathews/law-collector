"""The class of a provision's change: what kind of difference it is (docs/pipeline.md §6.1).

`classify` is pure: it compares the normalised heading and text of a provision before and
after, and needs no dictionary and no language. The safe answer is `text`. `formatting` and
`punctuation` are only given where every difference between the two is on a short list of
differences that cannot change a rule; everything else is `text`, or `figures` or `reference`
when nothing but numbers changed, each in its own place.

So these are `text`, also where a reader would call them trivial: another capital ("de Wet"
is often a defined term and "de wet" is not), a hyphen or space inside a word, a comma inside
a sentence, a list mark, a line break, quotation marks that come or go. There is no class for
a corrected spelling: without a dictionary "form" and "from" cannot be told from a typo.

The work is linear in the length of the texts, and a pair over `MAX_LENGTH` is `text` without
being compared.
"""

import re
from collections.abc import Sequence
from enum import StrEnum
from typing import Final

from lawc.pipeline.align import ChangeOp, ProvisionItem

MAX_LENGTH: Final = 1_000_000
"""The most characters, old and new text together, that are compared."""


class ChangeClass(StrEnum):
    """What kind of change a provision event is."""

    TEXT = "text"
    ADDED = "added"
    REMOVED = "removed"
    REPEALED = "repealed"
    FIGURES = "figures"
    REFERENCE = "reference"
    MOVED = "moved"
    FORMATTING = "formatting"
    PUNCTUATION = "punctuation"
    CORRECTION = "correction"


def classify(
    kind: str, old: ProvisionItem | None, new: ProvisionItem | None, *, correction: bool
) -> ChangeClass | None:
    """The class of the change from `old` to `new`; None for a `kind` without rules.

    `correction` is the event's own mark: our text was corrected and the law did not change.
    """
    if kind not in _KINDS:
        return None
    if correction:
        return ChangeClass.CORRECTION
    if kind == ChangeOp.ADDED:
        return ChangeClass.ADDED
    if kind == ChangeOp.REMOVED:
        return ChangeClass.REMOVED
    if old is None or new is None:
        return ChangeClass.TEXT
    if (old.heading, old.text) == (new.heading, new.text):
        return ChangeClass.MOVED if kind == ChangeOp.RENUMBERED else ChangeClass.TEXT
    if old.text and _is_repealed(new.text) and not _is_repealed(old.text):
        return ChangeClass.REPEALED
    if sum(len(item.heading or "") + len(item.text) for item in (old, new)) > MAX_LENGTH:
        return ChangeClass.TEXT
    small = _small_change(old, new)
    if small is not None:
        # Its number changed too, and "only the punctuation" would hide that.
        return small if old.number == new.number else ChangeClass.TEXT
    return _numbers_changed(old, new) or ChangeClass.TEXT


_KINDS: Final = frozenset(
    {ChangeOp.ADDED, ChangeOp.REMOVED, ChangeOp.MODIFIED, ChangeOp.RENUMBERED}
)

# -- repealed -- #

_REPEALED: Final = re.compile(
    r"""[\[(]?(?:vervallen|geschrapt|deleted|repealed|aufgehoben|weggefallen|gestrichen
        |abrogée?|supprimée?)[\])]?\.?
    |(?:Deleted\ by|Geschrapt\ bij|Gestrichen\ durch|Supprimé\ par)\ [^\n]{1,300}""",
    re.IGNORECASE | re.VERBOSE,
)
"""All that a provision says once it is repealed: the publisher's word, or the line that
`eu_cellar` puts in its place."""


def _is_repealed(text: str) -> bool:
    return _REPEALED.fullmatch(text) is not None


# -- formatting and punctuation -- #

_WORD: Final = re.compile(r"(\w+)")
_STYLE: Final = str.maketrans(
    {
        **dict.fromkeys("\u2010\u2011\u2013\u2014", "-"),
        **dict.fromkeys("\u201c\u201d\u201e\u201f\u00ab\u00bb", '"'),
        **dict.fromkeys("\u2018\u2019\u201a\u201b\u2039\u203a\u00b4`", "'"),
    }
)
"""One sign for each dash and each quotation mark. The minus sign and the primes (feet,
minutes) are not among them."""
_BULLET: Final = re.compile(r"(^|\n)[\u2022\u00b7\u25aa\u25e6\u2023] ")
_SPACED: Final = frozenset('()[],;:.!?%§€$£°"')
"""Signs beside which a space can come or go."""
_ENDING: Final = re.compile(r"([^\n|]*?)([.,;]?)(\n?)")


def _small_change(old: ProvisionItem, new: ProvisionItem) -> ChangeClass | None:
    """`formatting` or `punctuation` when that is all that changed, else None."""
    found: set[ChangeClass] = set()
    for before, after, heading in (
        (old.heading or "", new.heading or "", True),
        (old.text, new.text, False),
    ):
        if before == after:
            continue
        # [gap, word, gap, word, ..., gap]: with the same words, the gaps stand side by side.
        olds, news = _WORD.split(before), _WORD.split(after)
        if olds[1::2] != news[1::2]:
            return None
        for at in range(0, len(olds), 2):
            if olds[at] == news[at]:
                continue
            if (small := _gap_change(olds, news, at, heading=heading)) is None:
                return None
            found.add(small)
    if ChangeClass.PUNCTUATION in found:
        return ChangeClass.PUNCTUATION
    return ChangeClass.FORMATTING if found else None


def _gap_change(
    olds: Sequence[str], news: Sequence[str], at: int, *, heading: bool
) -> ChangeClass | None:
    """What changed between two words, when it cannot change a rule."""
    previous = olds[at - 1] if at else ""
    following = olds[at + 1] if at + 1 < len(olds) else ""
    old, new = (_styled(gap, previous, following) for gap in (olds[at], news[at]))
    if old == new or _only_spaces(old, new, previous, following):
        return ChangeClass.FORMATTING
    if heading and {old, new} == {" ", ": "} and not (previous + following).isdecimal():
        return ChangeClass.PUNCTUATION if previous and following else None
    if {old, new} == {"\n", ":\n"}:  # the words that introduce a list
        opens = following in ("a", "1") and all(_marks_item(side, at) for side in (olds, news))
        return ChangeClass.PUNCTUATION if opens and not previous.isdecimal() else None
    before, after = _ENDING.fullmatch(old), _ENDING.fullmatch(new)
    if before is None or after is None or before[1] != after[1] or before[3] != after[3]:
        return None
    if not following:  # the end of the heading or the text
        return ChangeClass.PUNCTUATION
    # Between two items of a list. Before its first item the mark can close the sentence that
    # introduces the list, and "i" can be the first or the ninth.
    sibling = before[3] and following not in ("a", "1", "i")
    if sibling and all(_marks_item(side, at) for side in (olds, news)):
        return ChangeClass.PUNCTUATION
    return None


def _marks_item(parts: Sequence[str], at: int) -> bool:
    """Whether the word after the gap `at` is a list mark: `b.`, `2°`, or `2 De` of Dutch law."""
    mark, after = parts[at + 1], parts[at + 2]
    if re.fullmatch(r"[0-9]{1,3}|[a-z]{1,2}", mark) is None:
        return False
    if after.startswith((".", ")", "°")):
        return True
    return mark.isdecimal() and after == " " and parts[at + 3][:1].isupper()


def _styled(gap: str, previous: str, following: str) -> str:
    """`gap` with one style of dash, bullet and quotation mark."""
    gap = gap.translate(_STYLE)
    if not following[:1].isdecimal():  # "- 5" can be minus five
        gap = _BULLET.sub(r"\1- ", gap)
    if "'" not in gap:
        return gap
    around = f"{previous[-1:] or ' '}{gap}{following[:1] or ' '}"
    return "".join(
        '"' if sign == "'" and _quotes(around[i], around[i + 2]) else sign
        for i, sign in enumerate(gap)
    )


def _quotes(left: str, right: str) -> bool:
    """Whether a `'` between these is a quotation mark: no apostrophe, and no minutes or feet."""
    return not left.isnumeric() and left.isalnum() != right.isalnum()


def _only_spaces(old: str, new: str, previous: str, following: str) -> bool:
    """Whether only spaces beside a punctuation mark came or went, and no line break did."""
    befores, afters = (
        re.findall(r"(\s?)(\S)", f"{previous[-1:]}{gap}{following[:1]}") for gap in (old, new)
    )
    signs = [sign for _, sign in befores]
    if signs != [sign for _, sign in afters]:
        return False
    signs = ["", *signs, ""]
    return all(
        before == after or ("\n" not in (before, after) and _space_is_free(signs, at))
        for at, ((before, _), (after, _)) in enumerate(zip(befores, afters, strict=True))
    )


def _space_is_free(signs: Sequence[str], at: int) -> bool:
    """Whether a space between `signs[at]` and the next one means nothing."""
    left, right = signs[at], signs[at + 1]
    if not any(sign in _SPACED for sign in (left, right)):
        return False
    if not all(sign in _SPACED or sign.isalnum() for sign in (left, right)):
        return False
    if (left.isalpha() and right in "([") or (left in ")]" and right.isalpha()):
        return False  # "bedrag(en)" is a plural
    # "1,5" is one number and "1, 5" two; "1.a" is not always "1. a".
    if left in ".,:" and signs[at - 1].isnumeric() and right.isalnum():
        return False
    return not (right in ".,:" and at + 2 < len(signs) and signs[at + 2].isnumeric())


# -- figures and references -- #


def _words(text: str) -> frozenset[str]:
    return frozenset(text.split())


_TOKEN: Final = re.compile(r"\d\w*(?:[.,:/]\d\w*)*|\w+|\n|[^\w\s]")
_DIGITS: Final = re.compile(r"[\d.,:/]+")
_MONTHS: Final = _words(
    """januari februari maart april mei juni juli augustus september oktober november december
    January February March April May June July August September October November December
    Januar Jänner Februar März Mai Juni Juli Oktober Dezember
    janvier février mars avril mai juin juillet août septembre octobre novembre décembre"""
)
_REFERS: Final = _words(
    """artikel artikelen art article articles artikels artikeln lid leden onderdeel onderdelen
    paragraaf paragrafen paragraph paragraphs paragraphe paragraphes absatz absätze abs unterabsatz
    subparagraph alinéa alinéas point points punt punten nummer nummers nr nrs section sections
    regulation regulations schedule schedules hoofdstuk hoofdstukken chapter chapters kapitel
    chapitre afdeling titel title titre bijlage bijlagen annex annexes annexe anhang tabel table
    tableau tabelle verordening verordeningen richtlijn richtlijnen besluit directive directives
    decision règlement règlements décision verordnung richtlinie beschluss
    stb stcrt trb pb pbeu pbeg oj abl jo nen npr iso din"""
)
_ABBREVIATED: Final = _words("art nr nrs abs stb stcrt trb")
_BETWEEN: Final = _words(
    """, / ( ) - \u2013 ° § en of and or to und oder bis et ou à tot met t m
    L C EU EG EC EEG EEC CE CEE EWG Euratom No Nr"""
)
"""What can stand between the word that refers and a later number: "artikelen 3, 4 en 5"."""
_UNITS: Final = _words(
    """% ‰ euro eur procent percent prozent jaar jaren maand maanden week weken dag dagen uur uren
    year years month months weeks day days hour hours jahr jahre jahren monat monate monaten
    woche wochen tag tage tagen stunden ans mois semaine semaines jour jours heures
    kg mg ml mm cm km ha m2 m3 kwh mw kw"""
)
_YEAR: Final = re.compile(r"(?:1[89]|2[01])\d\d")
_NAMED_BY_YEAR: Final = re.compile(
    r".*(?:wet|wetboek|besluit|regeling|act|order|regulations|rules|gesetz)", re.IGNORECASE
)
_LOOK_BACK: Final = 40  # tokens: a longer list of articles is called figures


def _numbers_changed(old: ProvisionItem, new: ProvisionItem) -> ChangeClass | None:
    """`reference` when only numbers changed, each in its place, and every one of them stands
    in a reference; `figures` when one does not; None when anything else changed."""
    only_references = True
    for before, after in ((old.heading or "", new.heading or ""), (old.text, new.text)):
        if before == after:
            continue
        olds, news = _TOKEN.findall(before), _TOKEN.findall(after)
        if len(olds) != len(news):
            return None
        changed = [at for at, pair in enumerate(zip(olds, news, strict=True)) if len(set(pair)) > 1]
        for at in changed:
            if not _is_number(olds, at) or not _is_number(news, at) or _starts_line(olds, at):
                return None
            if _refers(olds, at) and _refers(news, at):
                continue
            # "5mg" to "5kg" is no change of a number.
            months = _month(olds, at) and _month(news, at)
            if not months and _DIGITS.sub("", olds[at]) != _DIGITS.sub("", news[at]):
                return None
            only_references = False
    return ChangeClass.REFERENCE if only_references else ChangeClass.FIGURES


def _is_number(tokens: Sequence[str], at: int) -> bool:
    return tokens[at][0].isdecimal() or _month(tokens, at)


def _month(tokens: Sequence[str], at: int) -> bool:
    """Whether this is a month in a date: "may" and "mars" are words too."""
    beside = tokens[max(at - 1, 0) : at + 2]
    return tokens[at] in _MONTHS and any(token[0].isdecimal() for token in beside)


def _starts_line(tokens: Sequence[str], at: int) -> bool:
    """Whether a number is the first thing on its line, where it is the mark of a list."""
    if at and tokens[at - 1] in "([":
        at -= 1
    return at == 0 or tokens[at - 1] == "\n"


def _refers(tokens: Sequence[str], at: int) -> bool:
    """Whether the number at `at` is that of an article, a law or a publication."""
    if not tokens[at][0].isdecimal():
        return False
    after = tokens[at + 1] if at + 1 < len(tokens) else ""
    if after.casefold() in _UNITS:
        return False
    if at and _YEAR.fullmatch(tokens[at]) and _NAMED_BY_YEAR.fullmatch(tokens[at - 1]):
        return True  # "Politiewet 2012"
    if at and after == "°" and tokens[at - 1] == "onder":
        return True
    for back in range(at - 1, max(at - 1 - _LOOK_BACK, -1), -1):
        word = tokens[back]
        if word.casefold() in _REFERS:
            return True
        if word == ".":  # the end of a sentence, or of "art." in "art. 5"
            if back == 0 or tokens[back - 1].casefold() not in _ABBREVIATED:
                return False
        elif word not in _BETWEEN and not word[0].isdecimal():
            return False
    return False
