"""The class of a provision's change: what kind of difference it is (docs/pipeline.md §6.1).

`classify` is pure: it compares the normalised heading and text of a provision before and
after, and needs no dictionary and no language. The safe answer is `text`. `formatting` and
`punctuation` are only given where every difference between the two is on a short list of
differences that cannot change a rule; everything else is `text`, or `figures` or `reference`
when nothing but numbers changed, each in its own place. `reference` is the narrow one of the
two: a reference that is called `figures` does no harm, and a limit called `reference` does.

So these are `text`, also where a reader would call them trivial: another capital ("de Wet"
is often a defined term and "de wet" is not), a hyphen or space inside a word, a comma inside
a sentence, a list mark, a line break, quotation marks that come or go. There is no class for
a corrected spelling: without a dictionary "form" and "from" cannot be told from a typo.
A provision whose number changed as well is `text`, unless nothing else changed (`moved`).

The work is linear in the length of the texts, and a pair over `MAX_LENGTH` is `text` without
being compared.
"""

import re
from bisect import bisect_right
from collections.abc import Sequence, Set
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
    if old.number != new.number:
        return ChangeClass.TEXT  # any other class would hide the new number
    if old.text and _is_repealed(new.text) and not _is_repealed(old.text):
        # A new heading can say what still applies.
        quiet = new.heading in (None, "", old.heading) or _is_repealed(new.heading)
        return ChangeClass.REPEALED if quiet else ChangeClass.TEXT
    if sum(len(item.heading or "") + len(item.text) for item in (old, new)) > MAX_LENGTH:
        return ChangeClass.TEXT
    return _small_change(old, new) or _numbers_changed(old, new) or ChangeClass.TEXT


_KINDS: Final = frozenset(
    {ChangeOp.ADDED, ChangeOp.REMOVED, ChangeOp.MODIFIED, ChangeOp.RENUMBERED}
)

# -- repealed -- #

_REPEALED: Final = re.compile(
    r"""[\[(]?(?i:vervallen|geschrapt|deleted|repealed|aufgehoben|weggefallen|gestrichen
        |abrogée?|supprimée?)[\])]?\.?
    |(?:Deleted\ by|Geschrapt\ bij|Gestrichen\ durch|Supprimé\ par)\ (?:
        (?=[^\d\n]*(?i:regulation|decision|directive|guideline|verordening|richtlijn|besluit
            |richtsnoer|verordnung|richtlinie|beschluss|leitlinie|règlement|décision|orientation))
        (?:(?:[A-Z]\w*|\([A-Z]\w*(?:,\ ?[A-Z]\w*){0,5}\)|of|the|to|van|de|het|der|des|du|la|n[or]\.?
            |verordening|richtlijn|besluit|règlement|directive|décision|déléguée?|d['\u2019]exécution
            |orientation|rectificatif|au|à)\ ){1,15}
        \d{1,5}/\d{1,5}(?:/[A-Z]\w{1,11}(?:,\ ?[A-Z]\w{1,11}){0,3})?
        |\d{5}[A-Z]{1,2}[\d/A-Z()]{3,20})""",
    re.VERBOSE,
)
"""All that a provision says once it is repealed: the publisher's word, or the line that
`eu_cellar` puts in its place (`changes.Acts`). That line has the name of an act up to its
number, in words that such names have, or a CELEX number. Nothing may follow."""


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
"""One sign for each dash, each double and each single quotation mark. A single one never equals
a double one: it can also be the prime of 5', a' or f'(x). The minus sign and the real primes are
not among them."""
_BULLET: Final = re.compile(r"([:;,.]\n)[\u2022\u25aa\u25e6\u2023] ")
"""A bullet that starts a line, after the end of another. The middle dot is no bullet here: it
also multiplies, and so can the line before end in a formula."""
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
        marks: set[str] = set()  # the list marks before this gap
        for at in range(0, len(olds), 2):
            if olds[at] != news[at]:
                if (small := _gap_change(olds, news, at, marks, heading=heading)) is None:
                    return None
                found.add(small)
            if (at == 0 or "\n" in olds[at]) and _marks_item(olds, at):
                marks.add(olds[at + 1])
    if ChangeClass.PUNCTUATION in found:
        return ChangeClass.PUNCTUATION
    return ChangeClass.FORMATTING if found else None


def _gap_change(
    olds: Sequence[str], news: Sequence[str], at: int, marks: Set[str], *, heading: bool
) -> ChangeClass | None:
    """What changed between two words, when it cannot change a rule."""
    previous = olds[at - 1] if at else ""
    following = olds[at + 1] if at + 1 < len(olds) else ""
    old, new = (_styled(gap, following) for gap in (olds[at], news[at]))
    if old == new or _only_spaces(old, new, previous, following):
        return ChangeClass.FORMATTING
    if heading and {old, new} == {" ", ": "}:
        words = previous and following and not any(c.isnumeric() for c in previous + following)
        return ChangeClass.PUNCTUATION if words else None
    if {old, new} == {"\n", ":\n"}:  # the words that introduce a list
        opens = following in ("a", "1") and all(_marks_item(side, at) for side in (olds, news))
        return ChangeClass.PUNCTUATION if opens and not previous.isdecimal() else None
    before, after = _ENDING.fullmatch(old), _ENDING.fullmatch(new)
    if before is None or after is None or before[1] != after[1] or before[3] != after[3]:
        return None
    if not following:  # the end of the heading or the text
        return ChangeClass.PUNCTUATION
    # Between two items of a list: the mark before this one is there too. Without it the line
    # can be the first item, and the sign can close the sentence that introduces the list.
    if not before[3] or _mark_before(following) not in marks:
        return None
    if not all(_marks_item(side, at) for side in (olds, news)):
        return None
    # "2 De" is a mark in Dutch law, and "2 Jahre" is not: there only one sign for another.
    bare = olds[at + 2].startswith(" ")
    return None if bare and not (before[2] and after[2]) else ChangeClass.PUNCTUATION


def _marks_item(parts: Sequence[str], at: int) -> bool:
    """Whether the word after the gap `at` is a list mark: `b.`, `2°`, or `2 De` of Dutch law."""
    if at + 2 >= len(parts):
        return False
    mark, after = parts[at + 1], parts[at + 2]
    if re.fullmatch(r"[0-9]{1,3}|[a-z]{1,2}", mark) is None:
        return False
    # Not "2.5 Jahre" and not "2° C".
    if after.startswith((". ", ") ", "° ")):
        return "".join(parts[at + 3 : at + 4]) not in ("C", "F", "K")
    return mark.isdecimal() and after == " " and "".join(parts[at + 3 : at + 4])[:1].isupper()


def _mark_before(mark: str) -> str | None:
    """The list mark that comes before `mark`: "a" before "b", "aa" before "bb" and "ab"."""
    if re.fullmatch(r"[0-9]{1,3}", mark):
        return str(int(mark) - 1) if int(mark) > 1 else None
    if re.fullmatch(r"[a-z]{1,2}", mark) is None or mark in ("a", "i", "aa"):
        return None  # a first item; and "i" can be the first or the ninth
    if mark[-1] == "a":
        return f"{chr(ord(mark[0]) - 1)}z"
    last = chr(ord(mark[-1]) - 1)
    return last * len(mark) if len(set(mark)) == 1 else f"{mark[0]}{last}"


def _styled(gap: str, following: str) -> str:
    """`gap` with one style of dash, bullet and quotation mark."""
    gap = gap.translate(_STYLE)
    # "- 5", "- ½" and "- x" can be a minus.
    if len(following) > 1 and not following[0].isnumeric():
        gap = _BULLET.sub(r"\1- ", gap)
    return gap


def _only_spaces(old: str, new: str, previous: str, following: str) -> bool:
    """Whether only spaces beside a punctuation mark came or went, and no line break did."""
    befores, afters = (
        re.findall(r"(\s?)(\S)", f"{previous[-1:]}{gap}{following[:1]}") for gap in (old, new)
    )
    signs = [sign for _, sign in befores]
    if signs != [sign for _, sign in afters]:
        return False
    signs = ["", *signs, ""]
    moved = {
        at
        for at, ((before, _), (after, _)) in enumerate(zip(befores, afters, strict=True))
        if before != after
    }
    for at in moved:
        if "\n" in (befores[at][0], afters[at][0]) or not _space_is_free(signs, at):
            return False
        if at - 1 in moved:
            return False  # the sign changed sides: a quotation mark then quotes another text
    return True


def _space_is_free(signs: Sequence[str], at: int) -> bool:
    """Whether a space between `signs[at]` and the next one means nothing."""
    left, right = signs[at], signs[at + 1]
    if not any(sign in _SPACED for sign in (left, right)):
        return False
    if not all(sign in _SPACED or sign.isalnum() for sign in (left, right)):
        return False
    if (left.isalpha() and right in "([") or (left in ")]" and right.isalpha()):
        return False  # "bedrag(en)" is a plural
    # "1,5" is one number and "1, 5" two; "1.a" is not always "1. a", nor "B.5" "B. 5".
    if left in ".,:" and right.isalnum() and (signs[at - 1].isnumeric() or right.isnumeric()):
        return False
    return not (right in ".,:" and at + 2 < len(signs) and signs[at + 2].isnumeric())


# -- figures and references -- #

_TOKEN: Final = re.compile(r"\d\w*(?:[.,:/]\d\w*)*|\w+|\n|[^\w\s]")
_DIGITS: Final = re.compile(r"[\d.,:/]+")
_MONTHS: Final = frozenset(
    """januari februari maart april mei juni juli augustus september oktober november december
    January February March April May June July August September October November December
    Januar Jänner Februar März Mai Juni Juli Oktober Dezember
    janvier février mars avril mai juin juillet août septembre octobre novembre décembre""".split()  # noqa: SIM905
)

_ENDS: Final = r"""(?=\Z|\n|[.;:,)\]"'\u201d\u2019\u00bb](?!\d)|[ ](?:
    van|der|des|du|de|het|lid|onder|onderdeel|aanhef|is|zijn|wordt|worden|geldt|gelden
    |bedoelde|genoemde|Absatz|Abs|Unterabsatz|Satz|paragraph|subparagraph|point|section|alinéa
    |shall|applies|apply|of[ ](?:the|this|that|[A-Z]\w+))\b)"""
"""What can follow a reference. A word that is not here can be what the number counts."""
_LETTER: Final = f"(?:{'|'.join(f'{c}{c}?' for c in 'abcdefghijklnopqrstuvwxyz')}|m)?"
"""The letter of an article: 5a, 5aa. Two other letters, or "mm", are a unit."""
_REFERENCE: Final = re.compile(
    rf"""
    (?:\b(?i:artikel(?:en|s|n)?|articles?|onderde(?:el|len)|paragra(?:af|fen|phs?|phes?)
        |absatz|lid|unterabsatz|subparagraph|alinéas?|nummer|sections?|regulations?|schedules?
        |hoofdstuk|chapter|kapitel|chapitre|afdeling|tit(?:el|le|re)|bijlage|annex|annexe|anhang
        |tabel(?:le)?|table|tableau)
      |\b(?:[Aa]rt|[Nn]r|[Aa]bs)\.)[ ]
    (?P<number>(?>[1-9]\d*{_LETTER}(?:[.:]\d+{_LETTER})?)(?:\((?:\d{{1,3}}|[a-z]{{1,4}})\))*){_ENDS}
    |\b(?i:regulation|directive|decision|verordening|richtlijn|besluit|verordnung|richtlinie|beschluss
        |règlement|décision)(?:[ ]\([A-Z][\w, ]{{1,20}}\))?(?:[ ][Nn](?:o|r|°)\.?)?[ ]
    (?P<act>(?>\d{{1,5}}/(?:19|20)\d\d|(?:19|20)\d\d/\d{{1,5}})(?:/[A-Z]\w{{1,11}})?){_ENDS}
    |\b(?:Stb|Stcrt|Trb)\.[ ](?P<gazette>(?:19|20)\d\d(?:,[ ]\d{{1,6}})?)(?=\Z|\n|[.;,)\]](?!\d))
    |\b(?:PB|PbEU|PbEG|OJ|ABl\.|JO)[ ](?P<journal>(?:(?:19|20)\d\d,[ ])?[LC][ ]\d{{1,5}}){_ENDS}
    |\b(?:NEN|NPR|ISO|DIN)[ ](?P<standard>\d{{3,5}}:(?:19|20)\d\d){_ENDS}
    |\b[A-Z]\w*(?:wet|wetboek|besluit|regeling|gesetz)[ ]
    (?P<year>(?:1[89]|2[01])\d\d)(?=\Z|\n|[.;,)\]](?!\d))
    |\b[Oo]nder[ ][a-z],[ ]onder[ ](?P<item>\d{{1,3}})°(?=,)""",
    re.VERBOSE,
)
"""A number that stands directly after the word that refers, or the whole number of an act, a
gazette or a standard. A later number of a list is not one: in "artikel 5, 10 van de leden" it
counts something, and a reference that is called figures does no harm."""
_POINTS: Final = re.compile(
    r"""\b(?:dit|deze|dat|die|ieder|elk|this|that|each|every|said|same|last|preceding|following
    |(?:vorig|volgend|laatst|vorenstaand)e?|diese[mnrs]?|jene[mnrs]?|jede[mnrs]?
    |(?:vorig|vorstehend|folgend|letzt|vorhergehend)e[mnrs]?|cet|cette|ce|présente?|dernière?
    |dernier|précédente?|suivante?
    |eerste|tweede|derde|vierde|vijfde|zesde|zevende|achtste|negende|tiende|elfde|twaalfde
    |first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth|eleventh|twelfth
    |(?:erst|zweit|dritt|viert|fünft|sechst|siebt|siebent|acht|neunt|zehnt)e[mnrs]?
    |premier|première|seconde?|\w+ième|\d+(?:e|de|ste|st|nd|rd|th|er|re))[ ]$""",
    re.IGNORECASE | re.VERBOSE,
)
"""A word that already says which article or paragraph: in "het eerste lid 500" the number is an
amount."""


def _numbers_changed(old: ProvisionItem, new: ProvisionItem) -> ChangeClass | None:
    """`reference` when only numbers changed, each in its place, and every one of them stands
    in a reference; `figures` when one does not; None when anything else changed, a space too."""
    references, figures = True, True
    for before, after in ((old.heading or "", new.heading or ""), (old.text, new.text)):
        if before == after:
            continue
        olds, news = _TOKEN.findall(before), _TOKEN.findall(after)
        if len(olds) != len(news) or _TOKEN.split(before) != _TOKEN.split(after):
            return None
        changed = [at for at, pair in enumerate(zip(olds, news, strict=True)) if len(set(pair)) > 1]
        for at in changed:
            if not _is_number(olds, at) or not _is_number(news, at) or _starts_line(olds, at):
                return None
            # "5mg" to "5kg" is no change of a figure. "Article 5a" to "Article 5b" is one of a
            # reference.
            months = _month(olds, at) and _month(news, at)
            figures &= months or _DIGITS.sub("", olds[at]) == _DIGITS.sub("", news[at])
        references = references and _all_refer(before, changed) and _all_refer(after, changed)
    if references:
        return ChangeClass.REFERENCE
    return ChangeClass.FIGURES if figures else None


def _all_refer(text: str, changed: Sequence[int]) -> bool:
    """Whether each of these tokens of `text` is a number in a reference."""
    spans = [
        found.span(found.lastgroup or 0)
        for found in _REFERENCE.finditer(text)
        if not _POINTS.search(text[max(found.start() - 20, 0) : found.start()])
    ]
    starts = [start for start, _ in spans]
    wanted = set(changed)
    for at, token in enumerate(_TOKEN.finditer(text)):
        if at in wanted:
            nearest = bisect_right(starts, token.start()) - 1
            if nearest < 0 or token.end() > spans[nearest][1]:
                return False
    return True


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
