"""A second reading of an EU file, to check the reader (W88): does what we show say the same?

`read_again` takes a stored Formex ZIP and the text that the reader made of it. It reads the
file in its own way, as a stream of text without a tree, and counts what differs (`Reading`):

- `missing`: letters and figures in force in the file that we do not show;
- `extra`: letters and figures we show that are not in force in the file;
- `rows`: rows of tables with a value that is not in its column;
- `order`: articles, recitals, annexes and lines that do not follow the file's order, and
  articles with another number than their title in the file;
- `signs`: the same letters and figures with another sign;
- `deleted`: what a later act deleted, without the one line that says so, or with a wrong one.

`unknown` counts the kinds of change and the elements that no stored file had when this was
written. They are no difference: the text can still be right, but somebody has to look.

**This module shares no code with the reader and imports only the standard library** (a test
checks that): a fault in shared code would be in both readings, and nobody would see it. So the
rules for text that a later act deleted (docs/sources/eu-cellar.md §5) are written here a second
time. What both readings misunderstand stays unseen, and so does a file that is itself wrong.

It reads Formex: consolidated texts, acts and notices. Of any other file it says None.
"""

import io
import posixpath
import re
import time
import zipfile
import zlib
from collections import Counter
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field, replace
from difflib import SequenceMatcher
from itertools import chain, pairwise, zip_longest
from typing import NamedTuple, Protocol
from xml.parsers import expat

MAX_BYTES = 64 * 1024 * 1024
"""The most XML of one file that is read, as in the reader. More of it is not checked."""
MAX_FILES = 5_000
MAX_ELEMENTS = 450_000
MAX_CHANGES = 40
"""The most files in a ZIP, elements in a document and changes inside each other, as in the reader:
a text that it reads is within them."""
MAX_COLUMN = 200
MAX_ROWS_DEEP = 10
MAX_CELLS = 1_000_000
"""The highest column, the most table rows inside each other, and the most cells of a document with
the empty ones that a column number stands for: a check may not fill the worker's memory."""
MAX_SECONDS = 30.0
"""So long at most one document is compared, on the clock, or the worker would stand still. The
slowest of 179,082 files took 7.4 seconds on a quiet Mac (2026-12-31). On a busy server a
long one can fail: then it is tried again (docs/health.md §9)."""
MAX_UNKNOWN = 1_000
MAX_NAME = 80
SAMPLE = 400

KNOWN_ELEMENTS = frozenset(
    """
    ACT ACT.GEN ADDR ADDR.S AGE.OJ AGR ALINEA ANNEX ANNOTATION ANONYMOUS ARTICLE ASSOCIATES AUTHOR
    BIB.DATA BIB.DOC BIB.INSTANCE BIB.INSTANCE.CONS BIB.OJ BIB.VOLUME BLK BR CAPTION CELL CHAP.SE
    CJT CN CN.AUT.RATE CN.CODE CN.CONV.RATE CN.DESC CN.HEADER CN.RATE CN.SUP.UNIT CN.UNIT COLL
    COLL.LETTERS COM COMPETITION COMPETITION.INIT CONS.ACT CONS.ANNEX CONS.DOC CONS.DOC.GEN
    CONS.OTH CONS.OTH.DOC CONSID CONTENTS CONTENTS.CORR CORPUS CORR CORRECTION CORRIG DATE
    DEFINITION DEGREE DESCRIPTION DIV.CONSID DIVIDEND DIVISION DIVISOR DLIST DLIST.ITEM DOC
    DOC.CORR DOC.MAIN.PUB DOC.SUB.PUB DOCUMENT.REF DOCUMENT.REF.CONS DOI.OJ DURAB EEA
    ENACTING.TERMS ENACTING.TERMS.CJT EXPONENT EXPR FAM.COMP FILE FIN.ID FINAL FMT.VALUE FMX
    FORMULA FORMULA.S FRACTION FT FULL.POWER FULL.POWER.FINAL FULL.POWER.INIT FUNCTION GENERAL
    GR.ANNOTATION GR.CN.UNIT GR.CONSID GR.CONSID.INIT GR.CORRIG GR.MOD.ACT GR.NOTES GR.SEQ GR.TBL
    GR.VISA GR.VISA.INIT HT IE IMG.CNT INCL.ELEMENT INCLUSIONS IND INDEX INFO.CONSLEG INFO.PROD
    INTEGRAL ITEM ITEM.CONT ITEM.PUB ITEM.REF ITEM.VOLUME KEYWORD LANG_PACKAGE LEGAL.VALUE LETTER
    LG.DOC LG.OJ LG.PROC LG.PUB LINK LIST LOC.NOTES LV MARGIN MOD.ACT NEW.CORR NO.CASE NO.CAT
    NO.CELEX NO.CURRENT NO.DOC NO.DOC.C NO.DOC.TXT NO.ELI NO.GR.SEQ NO.ISSN NO.ISSN.ELECTRONIC
    NO.ISSN.PRINT NO.ITEM NO.L2 NO.OJ NO.P NO.PARAG NO.SEQ NOTE NOTICE NP OJ OLD.CORR OP.CMP
    OP.MATH OVER OVERLINE P PAGE.CONTENTS PAGE.FIRST PAGE.LAST PAGE.SEQ PAGE.SUMMARY PAGE.TOTAL
    PAPER PARAG PDF PL.DATE PLENIPOTENTIARY PREAMBLE PREAMBLE.FINAL PREAMBLE.GEN PREAMBLE.INIT
    PREFIX PRINTER PROD.ID PRODUCT PROLOG PUBLICATION PUBLICATION.REF QUOT.END QUOT.S QUOT.START
    REF.DOC REF.DOC.ECR REF.DOC.OJ REF.NOTE REF.PHYS REQUEST ROOT ROW SECTION SIGNATORY SIGNATURE
    SPEC.ED STI STI.ART STI.BLK SUBDIV SUBSECTION SUM TBL TERM TI TI.ART TI.BLK TI.CJT
    TI.GR.CN.UNIT TITLE TOC TOC.BLK TOC.HD TOC.HD.CONT TOC.HD.NO TOC.HD.REF TOC.ITEM TOME.SE
    TRANS.REF TXT TXT.COL TXT.ROW UNDER VISA VOLET_ID VOLUME VOLUME.ID VOLUME.PAPER VOLUME.REF
    YEAR
    """.split()  # noqa: SIM905 - a list has one name a line, 230 lines
)
"""The elements of 179,298 stored Formex files (2026-12-31): consolidated texts, acts, notices."""

_CHUNK = 64 * 1024
_NOT_A_ZIP = (
    zipfile.BadZipFile,
    zlib.error,
    EOFError,
    RuntimeError,
    OSError,
    UnicodeDecodeError,
    ValueError,
)
_HEAD = 4096
_ROOT = re.compile(rb"<([A-Za-z][\w.]*)")
_INCLUDED = re.compile(rb"""<INCL\.ELEMENT\s[^>]{0,300}?FILEREF\s*=\s*["']([^"'>]{1,200})["']""")
_OWN_NUMBER = re.compile(rb"<NO\.SEQ>\s*(\d{1,9}(?:\.\d{1,9}){0,20})\s*</NO\.SEQ>")
_A_NUMBER = re.compile(r"[0-9]{1,9}(?:\.[0-9]{1,9}){0,20}")
_OF_A_SHEET = re.compile(rb"<(DOC\.MAIN\.PUB|DOC\.SUB\.PUB|REF\.PHYS)\b([^>]{0,2000})>")
_IN_A_SHEET = re.compile(r"""(?<![\w.])(NO\.SEQ|FILE|TYPE)\s*=\s*(?:"([^"]*)"|'([^']*)')""")
_MAX_SHEET = 4 * 1024 * 1024
_NAMES_OF_LISTS = (".doc.xml", ".toc.xml")
_MAX_INSIDE = 10
_BEGINS_AS_XML = re.compile(rb"(?:\xef\xbb\xbf)?\s*<")
"""A picture can have `<Z` by chance in its first bytes: it is no text, whatever its name."""
_NO_TEXT = frozenset({"DOC", "PUBLICATION", "REQUEST"})  # lists of files
_DATA = frozenset(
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
_FORMULAS = frozenset(
    {
        "SUM",
        "PRODUCT",
        "INTEGRAL",
        "FRACTION",
        "ROOT",
        "EXPR",
        "IND",
        "EXPONENT",
        "BAR",
        "OVERLINE",
        "VECTOR",
    }
)
_WHOLE_FORMULAS = frozenset({"FORMULA", "FORMULA.S", "OP.MATH", "OP.CMP"})
_WITH_LIMITS = {"SUM": "∑", "PRODUCT": "∏", "INTEGRAL": "∫"}
_UNITS = frozenset({"ARTICLE", "CONSID"})
_BEGIN, _END = "CLG.MDFO", "CLG.MDFC"
_CHANGES = frozenset({"DELETED", "REPLACED", "INSERTED", "RENUMBERED", "REPEALED"})
_FILLS = frozenset({"REPLACED", "INSERTED", "RENUMBERED"})
_ATTRIBUTE = re.compile(
    r"""(?<![\w.])(ID|IDREF|ACTION|ACTIVE\.DOC)\s*=\s*(?:"([^"]*)"|'([^']*)')"""
)
_MARK = re.compile(rb"<\?(CLG\.MDFO)\s([^>]{0,500})>")
_ELEMENT = re.compile(rb"<([A-Za-z_][\w.:-]*)")
_STEP = re.compile(r"O(\d{1,9})M")
_CORRIGENDUM = re.compile(r"R\(\d+\)$")
_SHORT_YEAR = re.compile(r"(\d)(\d\d)([A-Z].*)")
_NOT_A_LETTER = re.compile(r"[\W_]+")
_FIRST_NOTE = re.compile(r"(?m)^note 1: ")
_WORD = re.compile(r"[^\W_]+")
_DASHES = "-\u2010\u2011\u2012\u2013\u2014\u2015\u2212"
_LINE_ENDS = "\x1f"
_ONE_LETTER = re.compile(r"(?<![^\W\d_])[^\W\d_]$")
_GOES_ON = "\x1e"  # behind a number or a list mark: the text behind it is in the same line
_SOME_TEXT = re.compile(rf"[^\s{_LINE_ENDS}{_GOES_ON}]")
_NO_END = re.compile(rf"{_GOES_ON}[\s{_LINE_ENDS}]*")
_ALWAYS = "%‰°+±\u00d7÷<>≤≥=≠≈√/€£$¥_^∑∏∫∆∂∞∈∃∝\u223c~≅≡≝≪≫⩽⩾→←↑↓⇒↔●○□■☐☑☒★♂♀\u2032″†‡§&*#@№®©™¢\\▌"
"""The signs that count wherever they stand. `docs/health.md` §9 lists them (a test checks that)."""
_OF_A_FONT = "\ue000-\uf8ff"  # signs of one font, such as its boxes to tick
_RAISED, _LOWERED = "\x02", "\x03"  # in front of a raised or lowered piece outside a formula
_FLAT = str.maketrans(dict.fromkeys(f"{_RAISED}{_LOWERED}", ""))
_AS_SUCH = str.maketrans({_RAISED: "^", _LOWERED: "_"})
_SIGNS_ALWAYS = re.compile(f"[{re.escape(_ALWAYS)}{_OF_A_FONT}]")
_SIGNS_BETWEEN = re.compile(f"[.,:{re.escape(_ALWAYS + _DASHES)}{_OF_A_FONT}]")
_SIGN_BEFORE = re.compile(rf"([{re.escape(_DASHES)}])[\s()√€£$¥]*$")
_A_DASH = re.compile(f"[{re.escape(_DASHES)}]")
_ONE_DASH = str.maketrans(dict.fromkeys(_DASHES, "-"))
_KINDS = {"ARTICLE": "art", "CONSID": "rct", "ANNEX": "anx", "CONS.ANNEX": "anx"}
_HEADS = {"art": "STI.ART", "anx": "TITLE"}
_LABELS = {"art": "TI.ART", "rct": "NO.P", "anx": "TITLE"}
"""Where the number of each stands."""

_IN_LINE = frozenset(
    """HT FT DATE LINK REF.DOC REF.DOC.OJ REF.DOC.ECR REF.DOC.SEED REF.NOTE REF.CORRIG TXT IE
    QUOT.START QUOT.END ACRONYM PERSON ADDR SUP INF NO.P NO.PARAG""".split()  # noqa: SIM905
)
"""The elements that go on in the line. Every other one begins a line and ends it."""
_NUMBERS = frozenset({"NO.P", "NO.PARAG"})
_MARKS = frozenset({"QUOT.START", "QUOT.END"})
_LIST_MARKS = {"DASH": "-", "NDASH": "-", "BULLET": ""}
_CODES = {
    ("OP.CMP", "EQ"): "=",
    ("OP.CMP", "NE"): "≠",
    ("OP.CMP", "AP"): "≈",
    ("OP.CMP", "LT"): "<",
    ("OP.CMP", "GT"): ">",
    ("OP.CMP", "LE"): "≤",
    ("OP.CMP", "GE"): "≥",
    ("OP.MATH", "PLUS"): "+",
    ("OP.MATH", "MINUS"): "-",
    ("OP.MATH", "PLUSMINUS"): "±",
    ("OP.MATH", "CARTPROD"): "\u00d7",
    ("OP.MATH", "DIV"): "/",
}
_NEVER_BY_NAME = frozenset(
    """FORMULA FORMULA.S EXPR HT FT FMT.VALUE P TXT IND EXPONENT ROOT OVERLINE SUM PRODUCT INTEGRAL
    NOTE QUOT.START QUOT.END""".split()  # noqa: SIM905
)
"""The elements of a formula that we always show as what they are. Any other can be a sign that we
show by its name in brackets."""
_BRACKETS = frozenset({"", "NONE", "BRACKET", "SQBRACKET", "BRACE", "BAR"})
_BY_NAME = re.compile(r"\[([^\[\]\n|]{1,100})\]")
_NOT_OURS = "an article that we do not have"
_SAME_BEGINNING = 40  # characters: two articles that begin the same belong together
_MANY = 50_000_000  # steps that the search for the same articles takes at most, about
_NOTE = re.compile(rf"(?m:^|(?<={_LINE_ENDS}))(note \d+):")
_AROUND = 30  # characters on each side of a difference
_INSIDE = 60
_LINE_OF = {
    "EN": "Deleted by ",
    "NL": "Geschrapt bij ",
    "DE": "Gestrichen durch ",
    "FR": "Supprimé par ",
}
"""How our line for a deleted article begins, in each language. The others have the English one."""
_CELEX_NUMBER = re.compile(r"\d(\d{4})[A-Z]+0*(\d+)")
_ENDS_WITH_NUMBER = re.compile(r"\b(\d{1,5})/(\d{1,5})(?:/[^\W\d_]{1,12}(?:, ?[^\W\d_]{1,12})*)?$")
_NUMBER_AT_THE_END = re.compile(r"[\[(](?:ECB/)?(\d{4})/0*(\d{1,5})[\])]\W*$")
_ROMAN_OR_FIGURE = re.compile(r"[IVXLCDM]+|\d+[a-z]?")
_LONG_TITLE = 1_000  # characters: of 37,000 titles of articles the longest has 838
_BEGINNING = 200  # characters: a title that stands deeper in an annex is within them
_NUMBER_IN_TITLE = re.compile(
    r"""\W*[^\W\d_]{4,}\b\s*[(]?\s*(?:[Nn][or°º]?[.°]?\s*)?([IVXLC]+|\d+)
    (?:\s?[-\u2010-\u2015]\s?|\s)?((?:[A-Za-z]|bis|ter|quater|quinquies)\b)?(?![\w'\u2019])""",
    re.VERBOSE,
)
"""The number of an annex at the beginning of its title: `ANNEX III Vessels`, `PROTOCOL (No 4)`."""
_ROMAN = {"I": 1, "V": 5, "X": 10, "L": 50, "C": 100}
_NUMERALS = {
    "bis": "a",
    "ter": "b",
    "quater": "c",
    "quinquies": "d",
    "sexies": "e",
    "septies": "f",
    "octies": "g",
    "nonies": "h",
    "novies": "h",
    "decies": "i",
    "undecies": "j",
    "duodecies": "k",
    "terdecies": "l",
    "quaterdecies": "m",
    "quindecies": "n",
    "quinquiesdecies": "n",
    "sexdecies": "o",
    "sexiesdecies": "o",
    "septdecies": "p",
    "septiesdecies": "p",
    "octodecies": "q",
    "octiesdecies": "q",
    "novodecies": "r",
    "noniesdecies": "r",
    "noviesdecies": "r",
}
"""The letter that the hidden number of an article has for each: `2 bis` is `2A`."""
_ONE_NUMERAL = "|".join(sorted(_NUMERALS, key=len, reverse=True))
_WITH_NUMERALS = re.compile(rf"\d++[\s\-]*+((?:(?>{_ONE_NUMERAL})[\s\-]*+)++)(?![a-z])")
_NUMBER_OF_TITLE = re.compile(
    r"(?:\d+|\bpremier\b)(?:[ \xa0]?er\b)?"
    r"(?:[ \xa0]?[^\W\d_]\b|[^\W\d_]{2}\b|[ \xa0](?-i:[A-Z]{2})\b)?"
    rf"(?:[\s\-]*+(?>{_ONE_NUMERAL})\b)*+",
    re.IGNORECASE,
)
_ROMAN_IN_TITLE = re.compile(r"(?<=\s)[IVXLCDM]+\b")
_AND = r"(?:(?:and|et|und|en|to|tot|met|t/m|\u00e0|au|bis|or|ou|oder|of)\s+)"
_LATIN = (
    r"(?:(?:un|duo|tre|ter|quater|quin|quinqu(?:ies)?|sex(?:ies)?|sept(?:en|ies)?|octo|octies|novo"
    r"|novies)?(?:decies|vicies|tricies)|bis|ter|quater|quarter|quin(?:qu)?ies|quinter|sexies"
    r"|septies|octies|nonies|novies)"
)
_BEHIND_A_NUMBER = rf"[\s\-]*{_LATIN}\b|\s*\((?:\d{{1,3}}|(?-i:[A-Z]))\)"
_MORE_NUMBERS = re.compile(
    rf"(?:[\s,./\-\u2013\u2014]+{_AND}{{0,3}}\d+[a-z]?\b|/m\s+\d+\b|{_BEHIND_A_NUMBER})++[\s.:]*",
    re.IGNORECASE,
)
"""What is left of a title such as "Articles 4, 5 and 6" or "Article 2 quinvicies" behind its first
number."""
_MORE_ROMAN = re.compile(
    rf"(?:(?:\s*[,\-\u2013\u2014]\s*{_AND}?|\s+{_AND}{{1,3}})(?-i:[IVXLCDM]+)\b|\s(?-i:[a-z])\b|{_BEHIND_A_NUMBER})++[\s.:]*",
    re.IGNORECASE,
)
"""The same behind a Roman one. In "Article 7 MIX" or "Article 7 - IV" it is a word."""
_BEFORE_WORDS = " \xa0.,:;-\N{EN DASH}\N{EM DASH}"
"""What can stand between the number of an article and the words behind it. Another dash, such as a
real minus, belongs to them; the hyphen in "Article 7 -5 °C" does not, here and in the reader."""
_FIRST = re.compile(r"\bpremier\b|(?<=\b1)[ \xa0]?er\b")
_A_WORD = re.compile(r"(?<=\d[ \xa0])(?!er\b|[A-Z]{2}\b)[^\W\d_]{2}\b")
"""A short word behind a number ("Article 51 on re-use"), and no letters of it ("51 AA")."""


class Text(Protocol):
    """One provision as we show it."""

    @property
    def path(self) -> str: ...
    @property
    def number(self) -> str | None: ...
    @property
    def heading(self) -> str | None: ...
    @property
    def text(self) -> str: ...


@dataclass(frozen=True, slots=True)
class Reading:
    """What the second reading found."""

    missing: int = 0
    extra: int = 0
    rows: int = 0
    order: int = 0
    signs: int = 0
    deleted: int = 0
    """Articles, recitals and annexes that an act deleted, whose line in our text is not there or
    does not say that (`Deleted by ...`), and lines for one that nobody deleted."""
    absent_file: int = 0
    """Texts that the file includes by name and that the ZIP does not hold. Our text lacks them, and
    only the source can mend it."""
    contradicts: int = 0
    """Articles whose title and hidden number (`IDENTIFIER`) disagree in the file, where we show the
    hidden one. The file is at odds with itself, so this is no difference."""
    other_number: int = 0
    """Annexes that have their place as their number, where their title names another one, and
    recitals with only the beginning of theirs, or none: the reader stops at the first piece in
    bold or italic (27 for `27 <HT>bis</HT>`). Our reader takes them so on purpose or by its rule,
    and the text is whole, so this is no difference."""
    by_name: int = 0
    """Signs in formulas that we show by their name in brackets (`[IE]`): the reader does not know
    them. Nothing is lost, so this is no difference, but it is not how the text reads."""
    unknown: dict[str, int] = field(default_factory=dict)
    sample: dict[str, str] = field(default_factory=dict)
    """For each kind of difference, a short piece of the text to look for."""

    @property
    def differs(self) -> bool:
        return bool(self.kinds)

    @property
    def kinds(self) -> dict[str, int]:
        found = {
            "missing": self.missing,
            "extra": self.extra,
            "rows": self.rows,
            "order": self.order,
            "signs": self.signs,
            "deleted": self.deleted,
            "absent_file": self.absent_file,
        }
        return {kind: count for kind, count in found.items() if count}


class SecondReadingError(Exception):
    """The second reading cannot read this file. It says nothing about the text."""


def read_again(body: bytes, shown: Iterable[Text], deleted: Collection[str]) -> Reading | None:
    """What differs between the file and what we show of it, or None when it is no Formex file.

    `deleted` names the provisions whose text is our own line ("Deleted by ...")."""
    sheets: list[bytes] = []
    files = dict(_formex_files(body, sheets))
    if not files:
        return None
    until = time.monotonic() + MAX_SECONDS
    names = _Names(files, until, _names_in(body), _listed(sheets[0]) if len(sheets) == 1 else ())
    file = _File(files, names, _until=until)
    for place, name in enumerate(_in_order(files, names)):
        file.read(name, is_annex=place > 0)
    file.give_notes_back()
    texts, by_name = _without_names(shown, file.names)
    return replace(_compare(file, texts, frozenset(deleted)), by_name=by_name)


class _Shown(NamedTuple):
    path: str
    number: str | None
    heading: str | None
    text: str


def _without_names(shown: Iterable[Text], names: Counter[str]) -> tuple[list[_Shown], int]:
    """Our texts without the names in brackets of signs that the file has in its formulas, each at
    most as often as the file has it, and how many there were."""
    left, taken = names.copy(), 0

    def take(found: re.Match[str]) -> str:
        nonlocal taken
        if left[found[1]] <= 0:
            return found[0]
        left[found[1]] -= 1
        taken += 1
        return ""

    texts = [
        _Shown(
            unit.path,
            unit.number,
            unit.heading,
            _BY_NAME.sub(take, unit.text) if names else unit.text,
        )
        for unit in shown
    ]
    return texts, taken


def _in_time(until: float) -> None:
    if time.monotonic() > until:
        msg = f"it takes more than {MAX_SECONDS:.0f} seconds"
        raise SecondReadingError(msg)


def _in_order(files: Mapping[str, bytes], names: "_Names") -> list[str]:
    """The act and then its annexes, by the number that each file has for itself, without the
    files that another one includes: those have their place in its text."""
    inside = {
        name
        for by in files
        for given in names.given[by]
        if (name := names.included(given, by)) != by
    }
    left = sorted(
        (name for name in files if name not in inside),
        key=lambda name: (posixpath.basename(name), name),
    )
    numbers = {name: names.numbers[name] for name in left if name in names.numbers}
    if len(numbers) == len(left):
        # A ZIP can hold more acts of one issue. The first is the one that it is named for.
        first = min(number[0] for number in numbers.values())
        left = sorted((n for n in left if numbers[n][0] == first), key=numbers.__getitem__)
    return left


class _Names:
    """Which file of the ZIP another one means by a name."""

    def __init__(
        self,
        files: Mapping[str, bytes],
        until: float,
        every: Iterable[str] = (),
        listed: Collection[tuple[tuple[int, ...], str]] = (),
    ) -> None:
        """`every` has the names of all files in the ZIP, also those that hold no text. `listed`
        has the number and the name of each text in the ZIP's sheet."""
        self._until = until
        self.numbers: dict[str, tuple[int, ...]] = {}
        """The number that each file has for itself: annex 2 of act 4 is 4.2."""
        self.given: dict[str, list[str]] = {}
        """The texts that each file includes, by the names that it gives."""
        self.falling: set[str] = set()
        """The annexes that include their parts in another order than that of their numbers."""
        for name, xml in files.items():
            _in_time(until)
            found_names = (given.decode(errors="replace") for given in _INCLUDED.findall(xml))
            self.given[name] = [given for given in dict.fromkeys(found_names) if _is_xml(given)]
            if found := _OWN_NUMBER.search(xml[:_HEAD]):
                self.numbers[name] = tuple(int(part) for part in found[1].split(b"."))
        self._files = files.keys()
        self._every = {posixpath.basename(name) for name in chain(files, every)}
        times = Counter(map(posixpath.basename, files))
        self._alone = {last: name for name in files if times[last := posixpath.basename(name)] == 1}
        self._numbered: dict[tuple[int, ...], list[str]] = {}
        for name, number in self.numbers.items():
            self._numbered.setdefault(number, []).append(name)
        self._moved: dict[tuple[str, str], str] = {}
        self._listed: set[tuple[int, ...]] = set()
        if self._are_wrong(listed):  # where they are right, two files can have one number
            self._listed = {number for number, _ in listed}
        for name, number in self.numbers.items():
            self._find_moved(name, number)

    def _are_wrong(self, listed: Collection[tuple[tuple[int, ...], str]]) -> bool:
        """Whether the names are on the wrong files: that of a text on a picture or the sheet, or
        on nothing though its number is there; a text under another kind of name; or an annex under
        the act's name."""
        if not listed:
            return False
        if any(not _is_xml(name) or name.lower().endswith(_NAMES_OF_LISTS) for name in self._files):
            return True
        for number, given in listed:
            name = self._by_name(given, "")
            if name is None and (
                posixpath.basename(given) in self._every or number in self._numbered
            ):
                return True
            if name is not None and len(number) == 1 < len(self.numbers.get(name, ())):
                return True
        return False

    def _find_moved(self, by: str, number: tuple[int, ...]) -> None:
        """In a few ZIPs the names are on the wrong files. Then a name that an annex gives is on a
        file that is no part of the annex, and the numbers say which files are: 4.2.1 and on. But
        a name that is on no file at all, not even a picture, is of a text that is not there, and
        the next number can be that of another one: the numbers say nothing."""
        names = self.given[by]
        there = [given for given in names if posixpath.basename(given) in self._every]
        own = [self.numbers.get(self._by_name(given, by) or "", ()) for given in there]
        parts = [one for one in own if len(one) > len(number) and one[: len(number)] == number]
        is_there = len(there) == len(names)
        # The next numbers of an act are its annexes, so they say nothing of what it includes.
        if len(number) > 1 and is_there and len(parts) < len(names):
            places = [(*number, n) for n in range(1, len(names) + 1)]
            files = [self._numbered.get(place, []) for place in places]
            if all(len(file) == 1 for file in files):
                self._moved |= {(by, name): one for name, [one] in zip(names, files, strict=True)}
                return
        if any(one > other for one, other in pairwise(parts)):
            self.falling.add(by)

    def _by_name(self, given: str, by: str) -> str | None:
        """The one of that name in the ZIP or in the folder of `by`, or else the only one that is
        called so in any folder: some ZIPs have a folder for each file."""
        _in_time(self._until)
        last, folder = posixpath.basename(given), posixpath.dirname(by)
        beside = posixpath.normpath(posixpath.join(folder, given))
        for name in (beside, given, posixpath.join(folder, last)):
            if name in self._files:
                return name
        return self._alone.get(last)

    def included(self, given: str, by: str) -> str | None:
        """The text that `by` calls `given`. None when it is not there, or a picture. With wrong
        names one that the sheet lists is a text of its own, so the one meant is not there."""
        if not _is_xml(given):
            return None
        name = self._moved.get((by, given)) or self._by_name(given, by)
        return None if name and self.numbers.get(name) in self._listed else name


def _is_xml(name: str) -> bool:
    """In some ZIPs the names are on the wrong files: a text has the name of a picture."""
    return name.lower().endswith(".xml")


def is_known(name: str) -> bool:
    """Whether an unknown name of an earlier day is on the lists by now."""
    what, _, rest = name.partition(" ")
    return rest in (_CHANGES if what == "change" else KNOWN_ELEMENTS)


def unknown_names(body: bytes) -> dict[str, int]:
    """The names in a file that nobody has seen: also of a file that the reader refused."""
    found: Counter[str] = Counter()
    for _, xml in _formex_files(body):
        _note_unknown(xml, found)
    return dict(found)


# --- the file ------------------------------------------------------------------------ #


def _listed(sheet: bytes) -> list[tuple[tuple[int, ...], str]]:
    """The number and the name of each text that the ZIP's sheet lists."""
    found: list[tuple[tuple[int, ...], str]] = []
    number: tuple[int, ...] = ()
    for part in _OF_A_SHEET.finditer(sheet):
        text = part[2].decode(errors="replace")
        given = {name: one or two for name, one, two in _IN_A_SHEET.findall(text)}
        if part[1] != b"REF.PHYS":
            own = given.get("NO.SEQ", "")
            number = tuple(map(int, own.split("."))) if _A_NUMBER.fullmatch(own) else ()
        elif number and given.get("FILE") and given.get("TYPE", "DOC.XML") == "DOC.XML":
            found.append((number, given["FILE"]))
    return found


def _names_in(body: bytes) -> list[str]:
    with zipfile.ZipFile(io.BytesIO(body)) as archive:
        return archive.namelist()


def _formex_files(body: bytes, sheets: list[bytes] | None = None) -> Iterator[tuple[str, bytes]]:
    """The XML files of a Formex ZIP that hold text, each with its name in the ZIP. `sheets` gets
    the ones that list the files of an act."""
    left, texts, others = MAX_BYTES, 0, 0
    if body[:2] != b"PK":
        return
    try:
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            members = archive.infolist()
            if len(members) > MAX_FILES:
                msg = f"more than {MAX_FILES} files"
                raise SecondReadingError(msg)
            for member in members:
                if member.compress_type not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}:
                    msg = f"compressed in a way that no file is ({member.compress_type})"
                    raise SecondReadingError(msg)
                with archive.open(member) as opened:
                    head = opened.read(_HEAD)
                    root = _ROOT.search(head) if _BEGINS_AS_XML.match(head) else None
                    if root is None:
                        others += member.filename.lower().endswith(".xml")
                        continue
                    name = root[1].decode()
                    if name == "DOC" and sheets is not None and len(sheets) < 2:
                        sheets.append(head + opened.read(_MAX_SHEET))  # with two, none is used
                    if name in _NO_TEXT or name != name.upper():  # <html> is no Formex
                        others += name != "html" and member.filename.lower().endswith(".xml")
                        continue
                    whole = bytearray(head)
                    while len(whole) <= left and (chunk := opened.read(_CHUNK)):
                        whole += chunk
                    if len(whole) > left:
                        msg = f"more than {MAX_BYTES} bytes of XML"
                        raise SecondReadingError(msg)
                    left -= len(whole)
                texts += 1
                yield member.filename, bytes(whole)
        if others and not texts:
            msg = f"none of its {others} XML files is a text"
            raise SecondReadingError(msg)
    except _NOT_A_ZIP as error:
        msg = f"the ZIP cannot be read: {error}"
        raise SecondReadingError(msg) from error


def _note_unknown(xml: bytes, found: Counter[str]) -> None:
    """Add the unknown names of an XML file, until `found` has `MAX_UNKNOWN`."""
    for mark in _MARK.finditer(xml):
        kind = _attributes(mark[2].decode(errors="replace")).get("ACTION", "")
        if kind not in _CHANGES:
            found[f"change {kind}"[:MAX_NAME]] += 1
        if len(found) >= MAX_UNKNOWN:
            return
    for tag in _ELEMENT.finditer(xml):
        element = tag[1].decode(errors="replace")
        if element not in KNOWN_ELEMENTS:
            found[f"element {element}"[:MAX_NAME]] += 1
            if len(found) >= MAX_UNKNOWN:
                return


def _attributes(text: str) -> dict[str, str]:
    return {name: one or two for name, one, two in _ATTRIBUTE.findall(text)}


def _mark_of(code: str) -> str:
    """A quotation mark, or the letter that its code names by mistake: we show that one."""
    with suppress(ValueError, OverflowError):
        if (letter := chr(int(code, 16))).isalnum():
            return letter
    return '"'


def _whole_year(celex: str) -> str:
    """An act's number with its year in four digits: some marks have two."""
    found = _SHORT_YEAR.fullmatch(celex)
    if found is None:
        return celex
    sector, year, rest = found.groups()
    return f"{sector}{'19' if year >= '50' else '20'}{year}{rest}"


def _step(mark: str) -> int | None:
    """The step of the consolidation in which a change was made, from the mark's id."""
    found = _STEP.match(mark)
    return None if found is None else int(found[1])


class _Change(NamedTuple):
    mark: str
    kind: str
    act: str
    element: int


class _Went(NamedTuple):
    """A deletion: when it was, for the order, and the act."""

    when: tuple[int, int]
    act: str


@dataclass(slots=True)
class _Row:
    inside: bool
    """In a cell of another row, or with a table in one of its own cells."""
    cells: list[str] = field(default_factory=list)
    cell: int = -1
    """Where the text of the open cell begins in the text of its part."""


class _FileRow(NamedTuple):
    values: tuple[str, ...]
    inside: bool
    texts: bool = False
    """In a table with whole articles or recitals in its cells: two versions side by side."""


@dataclass(slots=True, eq=False)
class _Part:
    """An article, recital or annex of the file, or the text around them (`txt`): what is in
    force of it, each kind of text in the file's order."""

    kind: str
    hidden: str = ""
    """The article's `IDENTIFIER`, without the zeros in front."""
    place: int = 0
    """An annex: which one it is of the act's own, with those that an act deleted. One in an
    included file counts with the others in included files too."""
    cut: bool = False
    """A later act deleted something in it."""
    at: int = 0
    """Its place among all of them in the file."""
    gone: "_Went | None" = None
    """The deletion that it stands in as a whole."""
    went: "_Went | None" = None
    """The deletion that took the last piece of its text."""
    head_went: "_Went | None" = None
    came: bool = False
    """A later act put it in, or gave it its number."""
    label: list[str] = field(default_factory=list)
    label_start: list[str] = field(default_factory=list)  # up to the first piece in bold or italic
    """Where its number stands, also when that was deleted with all of it."""
    title: list[str] = field(default_factory=list)
    head: list[str] = field(default_factory=list)
    body: list[str] = field(default_factory=list)
    notes: list[list[str]] = field(default_factory=list)


def _has_words(texts: Sequence[str], begin: int) -> bool:
    return any(_SOME_TEXT.search(texts[n]) for n in range(begin, len(texts)))


def _has_text(part: _Part, *, or_head: bool = False) -> bool:
    texts = chain(part.body, *part.notes, part.head if or_head else ())
    return any(map(_letters, texts))


@dataclass(slots=True)
class _File:
    """The text of the file, as the parser streams it."""

    files: Mapping[str, bytes]
    named: _Names
    _until: float
    parts: list[_Part] = field(default_factory=list)
    rows: list[_FileRow] = field(default_factory=list)
    unknown: Counter[str] = field(default_factory=Counter)
    names: Counter[str] = field(default_factory=Counter)
    """The signs in formulas that we may show by their name."""
    only_titles: list[tuple[list[str], int, str]] = field(default_factory=list)
    """Articles that have a title and nothing else, and their place in the text around them."""

    _open_files: list[str] = field(default_factory=list)
    _bytes: int = 0
    was_read: set[str] = field(default_factory=set)
    _annexes: Counter[bool] = field(default_factory=Counter)
    _is_annex: bool = False
    _tags: list[str] = field(default_factory=lambda: [""])
    _elements: list[int] = field(default_factory=lambda: [0])
    _count: int = 0
    _around: _Part = field(default_factory=lambda: _Part("txt"))
    _part: _Part | None = None
    _part_at: int = 0
    _slot: tuple[list[str], int] = field(default_factory=lambda: ([], 0))
    _into: list[list[str]] = field(default_factory=list)
    """Where the text goes: the lists of the elements that have their own, the last one first."""
    _into_at: list[int] = field(default_factory=list)
    _waiting: list[tuple[int, list[str], int]] = field(default_factory=list)
    """The numbers in the elements that are open: the text behind one goes on in its line, but
    not when the element ends without any and a number follows."""
    _past: list[tuple[list[str], int]] = field(default_factory=list)
    _formula: int = 0
    _limits: list[tuple[int, list[str], int]] = field(default_factory=list)
    """Each sum or integral that is open: where the text of its two limits goes."""
    _brackets: list[tuple[int, str]] = field(default_factory=list)
    _over: tuple[int, list[str], int] | None = None
    """What stands above a letter."""
    _empty: tuple[int, int] = (0, 0)
    """The last bar, and how much text there was when it began."""
    _function: tuple[int, list[str], int] | None = None
    """A function sign in which nothing stands so far, or only its limits without a text."""
    _list_marks: list[tuple[int, str]] = field(default_factory=list)
    _items: list[tuple[int, list[str], int]] = field(default_factory=list)
    _cells: int = 0
    _changes: list[_Change] = field(default_factory=list)
    _dead: int = 0
    _gone: _Went | None = None
    """The first of the deletions that the text here stands in."""
    absent: list[str] = field(default_factory=list)
    _label_at: int = 0
    _label_starts: bool = False
    _heading_at: int = 0
    _acts: list[str] = field(default_factory=list)
    _celex: str | None = None
    titles: dict[str, str] = field(default_factory=dict)
    """The title of each act that the file names, by its CELEX number."""
    _bib: tuple[int, list[str]] | None = None
    """The act that is being named: the element, and the text of its title."""
    _bib_title: int = 0
    _named_act: str = ""
    language: str = ""
    _in_language: bool = False
    _first_steps: dict[str, int] = field(default_factory=dict)
    _open_rows: list[_Row] = field(default_factory=list)
    _open_tables: list[tuple[int, bool]] = field(default_factory=list)
    """For each table, the count of rows before it, and whether it has whole texts."""
    _data: int = 0
    _quote: int = 0
    _note: int = 0
    _number: int = 0
    """In a number: we show a note in it as a part of it."""
    # Notes: the text of those in a deletion, the ids that text in force names, and the ids of
    # notes in force; then the note and the reference that are being read.
    _lost: dict[str, str] = field(default_factory=dict)
    _named: list[tuple[str, list[str], int]] = field(default_factory=list)
    _there: set[str] = field(default_factory=set)
    _lost_note: tuple[str, int, int, list[str]] | None = None
    _reference: tuple[str, int, list[str], int] | None = None

    def in_time(self) -> None:
        _in_time(self._until)

    def read(self, name: str, *, is_annex: bool) -> None:
        """Read a file and what it includes. Every file behind the act is an annex."""
        self._around = _Part("txt")
        self.parts.append(self._around)
        self._is_annex = is_annex
        self._parse(name)

    def _parse(self, name: str) -> None:
        if name in self._open_files or len(self._open_files) > _MAX_INSIDE:
            msg = "its files include each other"
            raise SecondReadingError(msg)
        self._open_files.append(name)
        self.was_read.add(name)
        xml = self.files[name]
        self._bytes += len(xml)  # a file can be included more than once
        if self._bytes > MAX_BYTES:
            msg = f"more than {MAX_BYTES} bytes of XML with the files in it"
            raise SecondReadingError(msg)
        _note_unknown(xml, self.unknown)
        before = self._first_steps, self._changes, self._dead, self._gone
        self._first_steps, self._changes, self._dead, self._gone = {}, [], 0, None
        for _, text in _MARK.findall(xml):
            at = _attributes(text.decode(errors="replace"))
            act, step = _whole_year(at.get("ACTIVE.DOC", "")), _step(at.get("ID", ""))
            if step is not None:
                self._first_steps[act] = min(step, self._first_steps.get(act, step))
        parser = expat.ParserCreate()
        parser.buffer_text = True
        parser.StartElementHandler = self._start
        parser.EndElementHandler = self._end
        parser.CharacterDataHandler = self._text
        parser.ProcessingInstructionHandler = self._mark
        parser.StartDoctypeDeclHandler = self._doctype
        try:
            parser.Parse(xml, True)
        except (expat.ExpatError, LookupError, ValueError) as error:  # also an unknown encoding
            msg = f"the XML cannot be read: {error}"
            raise SecondReadingError(msg) from error
        if any(change.kind == "DELETED" for change in self._changes):
            msg = "a deletion has no end"
            raise SecondReadingError(msg)
        self._first_steps, self._changes, self._dead, self._gone = before
        self._open_files.pop()

    def give_notes_back(self) -> None:
        """Put the notes that stand in a deletion where text in force refers to them."""
        for name, texts, place in self._named:
            if name in self._lost and name not in self._there:
                texts[place] = self._lost.pop(name)

    def _doctype(self, *_: object) -> None:
        msg = "the XML has a DOCTYPE"
        raise SecondReadingError(msg)

    def _add(self, text: str) -> tuple[list[str], int]:
        """Put the text in its place, and say where that is."""
        texts = self._place()
        texts.append(text)
        return texts, len(texts) - 1

    def _place(self) -> list[str]:
        return self._into[-1] if self._into else (self._part or self._around).body

    def _start(self, tag: str, at: dict[str, str]) -> None:
        self.in_time()
        self._count += 1
        if self._count > MAX_ELEMENTS:
            msg = f"more than {MAX_ELEMENTS} elements"
            raise SecondReadingError(msg)
        self._elements.append(self._count)
        self._tags.append(tag)
        self._label_starts = False
        if tag == "NO.CELEX":
            self._celex = ""
        elif tag == "LG.DOC":
            self._in_language = not self.language
        elif tag == "BIB.DATA" and self._bib is None:
            self._bib = self._count, []
            self._named_act = ""
        elif tag == "TITLE" and self._bib is not None and not self._bib_title:
            self._bib_title = self._count
        if self._data or tag in _DATA:
            self._data += 1
            return
        kind = "anx" if self._is_annex and len(self._tags) == 2 else _KINDS.get(tag)
        if kind and self._part is None and not (self._quote or self._note):
            hidden = at.get("IDENTIFIER", "").strip().lstrip("0")
            self._slot = self._add("")
            self._annexes[included := len(self._open_files) > 1] += kind == "anx"
            place = self._annexes[False] + self._annexes[True] * included
            came = any(change.kind in _FILLS for change in self._changes)
            self._part = _Part(kind, hidden, place, gone=self._gone, came=came)
            self._part.at = len(self.parts)
            self._part_at = self._count
            self.parts.append(self._part)
        elif (part := self._part) and self._elements[-2] == self._part_at:
            if tag == "TI.ART" and not part.title:
                self._go_into(part.title)
            elif tag == _HEADS.get(part.kind) and (tag != "TITLE" or not part.head):
                self._go_into(part.head)
        if self._part is not None:
            self._start_label(self._part, tag)
        if tag == "NOTE":
            self._start_note(at)
        elif tag == "ROW":
            if self._open_rows:
                self._open_rows[-1].inside = True
            self._open_rows.append(_Row(inside=bool(self._open_rows)))
            if len(self._open_rows) > MAX_ROWS_DEEP:
                msg = f"more than {MAX_ROWS_DEEP} table rows inside each other"
                raise SecondReadingError(msg)
        elif tag == "TBL":
            self._open_tables.append((len(self.rows), False))
        elif tag in _UNITS and self._open_rows and self._open_tables:
            self._open_tables[-1] = (self._open_tables[-1][0], True)
        elif tag == "CELL" and self._open_rows and not self._note:
            self._start_cell(self._open_rows[-1], at.get("COL", ""))
        if self._formula or tag in _FORMULAS or tag in _WHOLE_FORMULAS:
            if not self._formula:
                self._add(" ")
            self._formula += 1
            if not self._dead:
                self._start_in_formula(tag, at)
        elif tag not in _IN_LINE:
            self._end_line(tag)
        if tag in _NUMBERS or tag == "ROW":
            self._end_numbers(tag)
        if tag == "LIST":
            self._list_marks.append((self._count, _LIST_MARKS.get(at.get("TYPE", ""), "")))
        elif tag == "ITEM" and self._list_marks and self._elements[-2] == self._list_marks[-1][0]:
            if self._list_marks[-1][1]:
                self._end_numbers(tag)
            self._items.append((self._count, *self._add(f"{self._list_marks[-1][1]}{_GOES_ON}")))
        elif self._dead:
            pass
        elif tag == "HT" and not self._formula and at.get("TYPE") in {"SUB", "SUP"}:
            self._add(_RAISED if at["TYPE"] == "SUP" else _LOWERED)
        elif tag in _MARKS:
            self._add(_mark_of(at.get("CODE", "")))
        elif tag == "NO.P":
            for _, texts, place in self._items:
                texts[place] = ""  # an item with a number has no mark
        self._quote += tag == "QUOT.S"
        self._note += tag == "NOTE"
        self._number += tag in _NUMBERS
        given = at.get("FILEREF", "")
        if tag == "INCL.ELEMENT" and _is_xml(given) and not self._dead:
            inside = self.named.included(given, self._open_files[-1])
            if inside is not None:
                self._parse(inside)
            else:
                self.absent.append(given)

    def _start_label(self, part: _Part, tag: str) -> None:
        inside = self._elements[-2] == self._part_at
        if tag == _LABELS[part.kind] and not part.label and (inside or part.kind == "rct"):
            self._label_at = self._count
            self._label_starts = True
            part.label.append("")
            part.came |= any(change.kind in _FILLS for change in self._changes)
        elif tag == "STI.ART" and inside:
            self._heading_at = self._count

    def _start_in_formula(self, tag: str, at: dict[str, str]) -> None:
        self._empty = 0, 0  # what it is in has something in it
        inside = self._tags[-2]
        if not (tag in {"OVER", "UNDER"} and inside in {"FUNCTION", tag}) and not (
            tag == "IE" and inside in {"OVER", "UNDER"}
        ):
            self._function = None
        if tag not in _NEVER_BY_NAME:
            self.names[f"{tag} {at.get('TYPE', '')}".strip() if tag[:3] == "OP." else tag] += 1
        elif tag == "EXPR" and at.get("TYPE", "") not in _BRACKETS:
            self.names[at["TYPE"]] += 1
        if tag.startswith("OP."):
            self._add(_CODES.get((tag, at.get("TYPE", "")), " "))
        elif tag == "EXPR" and at.get("TYPE", "NONE") != "NONE":
            self._brackets.append((self._count, "|" if at["TYPE"] == "BAR" else ")"))
            self._add("|" if at["TYPE"] == "BAR" else "(")
        elif tag == "DIVISOR":
            self._add("/")
        elif tag == "ROOT":
            self._add("√")
        elif tag == "OVERLINE":
            self._add("overline")
        elif tag == "IND" and at.get("LOC") == "OVER" and not self._over:
            self._over = self._count, *self._add("^")
        elif tag == "EXPONENT" or (tag == "IND" and at.get("LOC") in {"SUP", "OVER"}):
            self._add("^")
        elif tag == "IND":
            self._add("_")
        elif tag == "HT" and at.get("TYPE") in {"SUB", "SUP"}:
            self._add("^" if at["TYPE"] == "SUP" else "_")
        elif tag == "FRACTION":
            self._add(" ")
        elif tag in _WITH_LIMITS:
            self._add(_WITH_LIMITS[tag])
            texts, place = self._add("")
            texts.append("")
            self._limits.append((self._count, texts, place))
        elif (
            tag in {"UNDER", "OVER"} and self._limits and self._elements[-2] == self._limits[-1][0]
        ):
            self._go_into([])
        elif tag == "OVER":
            self._empty = self._count, len(self._place())
        elif tag == "FUNCTION":
            self._function = self._count, self._place(), len(self._place())

    def _end_in_formula(self, tag: str, element: int) -> None:
        if tag in {"UNDER", "OVER"} and self._into_at and self._into_at[-1] == element:
            _, texts, place = self._limits[-1]
            if limit := "".join(self._into[-1]).strip():  # an empty one is not shown
                sign = "^" if tag == "OVER" else "_"
                texts[place + (tag == "OVER")] = f"{sign}{limit} "  # the lower one goes first
        elif self._brackets and self._brackets[-1][0] == element:
            self._add(self._brackets.pop()[1])
        elif self._over and self._over[0] == element:
            self._end_over(*self._over[1:])
        elif tag in {"ROOT", "FRACTION", "IND", "EXPONENT"}:
            self._add(" ")
        elif self._function and self._function[0] == element:
            _, texts, place = self._function
            texts[place:] = ["f"]  # the limits are not shown
            self._function = None
        elif self._empty == (element, len(self._place())):
            self._add("/")
        elif self._limits and self._limits[-1][0] == element:
            self._limits.pop()

    def _end_over(self, texts: list[str], place: int) -> None:
        """A dash above a letter is a bar: `overline(x)`."""
        self._over = None
        above = "".join(texts[place:]).strip("^ ")
        before = place - 1
        while before >= 0 and not texts[before]:
            before -= 1
        if (
            above
            and not above.strip(_DASHES)
            and _ONE_LETTER.search(texts[before] if before >= 0 else "")
        ):
            texts[before] = f"{texts[before][:-1]}overline{texts[before][-1]}"
            texts[place:] = [" "]

    def _end_numbers(self, tag: str) -> None:
        """A number without a text before the next number, or a table, has its own line."""
        for texts, place in self._past:
            if not _has_words(texts, place):
                texts[place] = " " if self._in_one_line(tag) else _LINE_ENDS
        self._past.clear()

    def _end_line(self, tag: str) -> None:
        """A cell and a note are one line, whatever is in them."""
        self._add(" " if self._in_one_line(tag) else _LINE_ENDS)

    def _in_one_line(self, tag: str) -> bool:
        return bool(self._note or self._open_rows) and tag not in {"CELL", "ROW", "NOTE"}

    def _go_into(self, texts: list[str]) -> None:
        self._into.append(texts)
        self._into_at.append(self._count)

    def _start_cell(self, row: _Row, column: str) -> None:
        before = len(row.cells)
        if column.isdecimal():
            if len(column) > 9 or int(column) > MAX_COLUMN:
                msg = f"a table has more than {MAX_COLUMN} columns"
                raise SecondReadingError(msg)
            row.cells += [""] * (int(column) - 1 - before)
        self._cells += len(row.cells) + 1 - before
        if self._cells > MAX_CELLS:
            msg = f"more than {MAX_CELLS} cells"
            raise SecondReadingError(msg)
        row.cell = len(self._place())

    def _start_note(self, at: dict[str, str]) -> None:
        if not self._number:
            note: list[str] = []
            (self._part or self._around).notes.append(note)
            self._go_into(note)
        if (name := at.get("NOTE.REF")) and not self._dead and self._reference is None:
            self._reference = name, self._count, *self._add("")
        if name := at.get("NOTE.ID"):
            if not self._dead:
                self._there.add(name)
            elif self._lost_note is None:
                self._lost_note = name, self._count, self._dead, []

    def _end(self, tag: str) -> None:
        element = self._elements.pop()
        self._tags.pop()
        if tag == "NO.CELEX" and self._celex is not None:
            self._acts.append(_whole_year(self._celex.strip()))
            self._celex = None
            if self._bib is not None and not self._named_act:
                self._named_act = self._acts[-1]
        self._in_language = False
        if self._bib is not None:
            self._end_of_an_act(tag, element, *self._bib)
        if self._lost_note is not None and self._lost_note[1] == element:
            self._lost.setdefault(self._lost_note[0], "".join(self._lost_note[3]))
            self._lost_note = None
        if self._reference is not None and self._reference[1] == element:
            name, _, into, place = self._reference  # it has no words of its own
            self._named.append((name, into, place))
            self._reference = None
        if self._data:
            self._data -= 1
            return
        self._quote -= tag == "QUOT.S"
        self._note -= tag == "NOTE"
        self._number -= tag in _NUMBERS
        if self._formula:
            self._formula -= 1
            self._end_in_formula(tag, element)
            if not self._formula:
                self._add(" ")
        elif tag not in _IN_LINE:
            self._end_line(tag)
        while self._waiting and self._waiting[-1][0] == element:
            self._past.append(self._waiting.pop()[1:])
        if self._part is not None and self._elements[-1] == self._part_at:
            self._end_numbers(tag)  # each part of an article is a text of its own
        if tag in _NUMBERS and not self._dead:
            self._waiting.append((self._elements[-1], *self._add(_GOES_ON)))
        elif self._list_marks and self._list_marks[-1][0] == element:
            self._list_marks.pop()
        elif self._items and self._items[-1][0] == element:
            _, texts, place = self._items.pop()
            if not _has_words(texts, place + 1):
                texts[place] = ""  # nor has an empty one
        if tag == "CELL" and self._open_rows and not self._note:
            row = self._open_rows[-1]
            row.cells.append("".join(self._place()[row.cell :]))
        if self._into_at and self._into_at[-1] == element:
            self._into.pop()
            self._into_at.pop()
        if element == self._label_at:
            self._label_at = 0
        elif element == self._heading_at:
            self._heading_at = 0
        if self._label_at and self._part is not None and tag not in _IN_LINE:
            self._part.label.append(_LINE_ENDS)
        if self._part is not None and self._part_at == element:
            if self._part.title and not _has_text(self._part, or_head=True):
                self.only_titles.append((*self._slot, "".join(self._part.title)))
            self._part = None
        if tag == "ROW":
            row = self._open_rows.pop()
            if values := _values("|".join(row.cells).split("|")):  # a cell can hold one
                self.rows.append(_FileRow(values, row.inside))
        elif tag == "TBL":
            begin, has_articles = self._open_tables.pop()
            if has_articles:
                self.rows[begin:] = [row._replace(texts=True) for row in self.rows[begin:]]

    def _end_of_an_act(self, tag: str, element: int, at: int, title: list[str]) -> None:
        if element == at:
            if self._named_act:
                self.titles.setdefault(self._named_act, " ".join("".join(title).split()))
            self._bib = None
        elif element == self._bib_title:
            self._bib_title = 0
        elif self._bib_title and tag not in _IN_LINE:
            title.append(" ")

    def _went(self, part: _Part, text: str) -> None:
        """Note which act took a piece of an article, and how its deleted number read."""
        if self._gone is None or not text.strip():
            return
        if self._label_at:
            if part.gone is not None:
                part.label.append(text)
        elif self._heading_at:
            part.head_went = max(self._gone, part.head_went or self._gone)
        else:
            part.went = max(self._gone, part.went or self._gone)

    def _text(self, text: str) -> None:
        self.in_time()
        if self._celex is not None:
            self._celex += text
        if self._in_language:
            self.language += text.strip().upper()
        if self._bib is not None and self._bib_title:
            self._bib[1].append(text)
        if self._reference is not None and text.strip():
            self._reference = None  # it has words of its own
        if self._data:
            return
        if self._lost_note is not None and self._dead <= self._lost_note[2]:
            self._lost_note[3].append(text)
        if self._dead:
            (self._part or self._around).cut = True
            if self._part is not None:
                self._went(self._part, text)
            return
        if self._label_at and self._part is not None:
            self._part.label.append(text)
            if self._label_starts:
                self._part.label_start.append(text)
        if text.strip():
            self._function = None
        self._add(text)

    def _mark(self, target: str, text: str) -> None:
        self.in_time()
        if target not in {_BEGIN, _END}:
            return
        at = _attributes(text)
        if target == _END:
            self._changes = [c for c in self._changes if c.mark != at.get("IDREF")]
        else:
            act = _whole_year(at.get("ACTIVE.DOC", ""))
            change = _Change(at.get("ID", ""), at.get("ACTION", ""), act, self._elements[-1])
            self._changes.append(change)
            if len(self._changes) > MAX_CHANGES:
                msg = f"more than {MAX_CHANGES} changes inside each other"
                raise SecondReadingError(msg)
            if self._label_at and self._part is not None:
                self._part.came |= change.kind in _FILLS
        gone = [
            change
            for place, change in enumerate(self._changes)
            if change.kind == "DELETED"
            and not any(self._fills(later, change) for later in self._changes[place + 1 :])
        ]
        self._dead = len(gone)
        self._gone = min(
            (_Went(self._when(change) or (0, -1), change.act) for change in gone), default=None
        )

    def _fills(self, new: _Change, old: _Change) -> bool:
        """Whether `new`, which began inside the deletion `old`, put text in its place: at the
        same level, and later. One by a corrigendum of an act that the file does not place never
        does."""
        if new.kind not in _FILLS or new.element != old.element:
            return False
        made, gone = self._when(new), self._when(old)
        if made is None or gone is None:
            msg = f"a change without a step: {(new.mark, old.mark)}"
            raise SecondReadingError(msg)
        is_placed = self._corrected(new) is not None or not _CORRIGENDUM.search(new.act)
        return is_placed and made > gone

    def _corrected(self, change: _Change) -> tuple[int, int] | None:
        """The first step and the place of the act that a corrigendum corrects."""
        act = _CORRIGENDUM.sub("", change.act)
        if act == change.act or act not in self._acts or act not in self._first_steps:
            return None
        return self._first_steps[act], self._acts.index(act)

    def _when(self, change: _Change) -> tuple[int, int] | None:
        """The step and the place of the act in the file's list. A corrigendum counts from the
        first step of the act that it corrects."""
        if (step := _step(change.mark)) is None:
            return None
        made = step, self._acts.index(change.act) if change.act in self._acts else -1
        corrected = self._corrected(change)
        return made if corrected is None else min(made, corrected)


# --- the comparison ------------------------------------------------------------------ #


def _letters(text: str) -> str:
    return _NOT_A_LETTER.sub("", text)


def _row(text: str, places: list[int] | None = None, *, every_dash: bool = False) -> str:
    """The letters and figures of a text in their order, with the signs that count: between two
    figures, before one, a dash behind one, and those that always do (`_ALWAYS`). Figures apart
    from each other stay apart. With `places` also where each of these characters stands in the
    text. With `every_dash` all dashes in front of a figure count, and not only the one in its
    line."""
    text = _NO_END.sub(" ", text.translate(_FLAT))
    row: list[str] = []
    end = 0
    figure = False
    for word in _WORD.finditer(text):
        gap = text[end : word.start()]
        between = ""
        if gap:
            lines = gap.split(_LINE_ENDS)
            if not word[0][0].isnumeric():  # ½ is a figure as well
                between = "".join(_SIGNS_ALWAYS.findall(gap))
                if figure and len(lines) == 1 and (dash := _A_DASH.search(gap)):
                    between += dash[0]
            elif figure and len(lines) == 1:
                between = "".join(_SIGNS_BETWEEN.findall(gap)) or " "
            else:
                before = _SIGN_BEFORE.findall(lines[-1])
                dashes = _A_DASH.findall(gap) if every_dash else before
                between = "".join(chain(_SIGNS_ALWAYS.findall(gap), dashes))
                between = between or " " * figure
            if figure and len(lines) > 1 and (dash := _A_DASH.search(lines[0])):
                between = dash[0] + between
            between = between.translate(_ONE_DASH)
            row.append(between)
            if places is not None:
                places += [word.start()] * len(between)
        row.append(word[0])
        if places is not None:
            places += range(word.start(), word.end())
        end = word.end()
        figure = word[0][-1].isnumeric()
    last = "".join(_SIGNS_ALWAYS.findall(text[end:]))
    if figure and _A_DASH.search(text[end:].split(_LINE_ENDS)[0]):
        last = f"-{last}"
    row.append(last)
    if places is not None:
        places += [end] * len(last)
    return "".join(row)


def _in_one(text: str) -> str:
    """The row of a text that is one line. A cell with only a dash can stand in front of a value
    with a minus, so here every dash counts."""
    return _row(text.replace(_LINE_ENDS, " "), every_dash=True)


def _values(cells: Iterable[str]) -> tuple[str, ...]:
    """The letters of a row by column, without the empty cells behind the last text."""
    values = [_letters(cell) for cell in cells]
    while values and not values[-1]:
        values.pop()
    return tuple(values)


class _Ours(NamedTuple):
    """A provision as we show it."""

    path: str
    number: str
    heading: str
    text: str
    notes: str


def _ours(unit: Text) -> _Ours:
    text, notes = unit.text, ""
    if begins := _FIRST_NOTE.search(text):
        text, notes = text[: begins.start()], text[begins.start() :]
    heading = unit.heading or ""
    if not _letters(text).startswith(_letters(heading)):
        text = f"{heading}\n{text}"
    return _Ours(
        unit.path,
        unit.number or "",
        heading,
        _in_lines(text),
        _NOTE.sub(rf"\1{_LINE_ENDS}", _in_lines(notes)),
    )


def _in_lines(text: str) -> str:
    return re.sub(r"[\n|]", _LINE_ENDS, text)


class _Theirs(NamedTuple):
    """An article, recital or annex as the file has it."""

    part: _Part
    text: str
    notes: str
    has_text: bool
    """More than a title."""


def _theirs(part: _Part) -> _Theirs:
    head, body = "".join(part.head), "".join(part.body)
    again = _letters(body).startswith(_letters(head))  # the heading is the first line too
    text = body if again else f"{head}{_LINE_ENDS}{body}"
    texts = filter(_SOME_TEXT.search, ("".join(note) for note in part.notes))
    notes = _LINE_ENDS.join(f"note {n}{_LINE_ENDS}{note}" for n, note in enumerate(texts, start=1))
    text, notes = text.replace("|", _LINE_ENDS), notes.replace("|", _LINE_ENDS)
    return _Theirs(part, text, notes, _has_text(part))


class _Pair(NamedTuple):
    """A text of the file and the one of ours that belongs to it."""

    path: str
    theirs: str
    ours: str


@dataclass(slots=True)
class _Found:
    """What differs, for `Reading`."""

    missing: Counter[str] = field(default_factory=Counter)
    extra: Counter[str] = field(default_factory=Counter)
    moved: int = 0
    order: int = 0
    signs: int = 0
    odd: int = 0
    other_number: int = 0
    deleted: int = 0
    sample: dict[str, str] = field(default_factory=dict)

    def compare(self, pair: _Pair) -> bool:
        """Both texts from the front and from the back: what is between is the difference. Gives
        whether they are the same."""
        as_such = pair.theirs.translate(_AS_SUCH)
        if as_such != pair.theirs and _row(as_such) == _row(pair.ours):
            return True
        # Otherwise an index or a power outside a formula is compared without its sign.
        theirs, ours = _row(pair.theirs), _row(pair.ours)
        if theirs == ours:
            return True
        begin, end = _begins(theirs, ours), 0
        end = _begins(theirs[begin:][::-1], ours[begin:][::-1])
        left, right = theirs[begin : len(theirs) - end], ours[begin : len(ours) - end]
        missing, extra = Counter(_letters(left)), Counter(_letters(right))
        missing, extra = missing - extra, extra - missing
        if _letters(left) == _letters(right):
            # A line that ends elsewhere is no difference: a sign at its end is there for both.
            if _in_one(pair.theirs) == _in_one(pair.ours):
                return True
            self.signs += 1
            self._say(pair, ["signs"], begin, None)
            return False
        if not missing and not extra:
            self.order += 1
            kinds = ["order"]
        else:
            self.moved += 1
            self.missing += missing
            self.extra += extra
            kinds = ["missing"] * bool(missing) + ["extra"] * bool(extra)
        self._say(pair, kinds, begin, end)
        return False

    def _say(self, pair: _Pair, kinds: Sequence[str], begin: int, end: int | None) -> None:
        """Say where it is, for the first of each kind."""
        if new := [kind for kind in kinds if kind not in self.sample]:
            says = (
                f"{pair.path}: the file has {_words(pair.theirs, begin, end)},"
                f" we show {_words(pair.ours, begin, end)}"
            )
            self.sample |= dict.fromkeys(new, says)

    def number(self, unit: _Ours, part: _Theirs) -> None:
        """The number we give, against the file. That of an article is its `IDENTIFIER`, or the
        one in its title if it has none; that of a recital stands in front of it, and old acts have
        recitals without one; that of an annex ends the first line of its title, or is its place."""
        title = " ".join("".join(part.part.title or part.part.head).translate(_FLAT).split())
        kind, number = part.part.kind, unit.number
        if kind == "rct":
            title = "".join(part.part.label)
            right = _letters(title) == _letters(number)
            read = "".join(part.part.label_start).strip().strip("()").strip()
            if not right and (number or "") == read:
                self.other_number += 1
                says = f"the number {number}" if number else "no number"
                says = f"{unit.path} has {says}, the file has {title}"
                self.sample.setdefault("other_number", says)
                right = True
        elif not number:
            right = False
        elif kind == "art":
            another = _is_another(number, title)
            hidden = part.part.hidden.casefold()
            right = number.casefold() == hidden if hidden else not another
            if right and another:
                self.odd += 1
                says = f"{unit.path} has the number {number}, its title in the file is {title}"
                self.sample.setdefault("number", says)
        else:
            right = self._number_of_an_annex(unit, part, title)
        if not right or unit.path[:3] != kind:
            shown = f"the number {number}" if number else "no number"
            self.wrong_number(f"{unit.path} has {shown}, the file has {title or part.text[:40]}")

    def _number_of_an_annex(self, unit: _Ours, part: _Theirs, title: str) -> bool:
        lines = ("".join(part.part.head) or part.text[:_BEGINNING]).translate(
            _FLAT
        )  # or a title deeper inside it
        last = [line.split()[-1] for line in lines.split(_LINE_ENDS) if line.split()]
        if title and last and _ROMAN_OR_FIGURE.fullmatch(last[0]):
            return unit.number == last[0]
        if unit.number != str(part.part.place):
            return not title and unit.number in last
        if (named := _NUMBER_IN_TITLE.match(title)) and (
            named[2] or (_roman(named[1]) or named[1]) != unit.number
        ):
            self.other_number += 1
            says = f"{unit.path} has its place as its number, its title in the file is {title}"
            self.sample.setdefault("other_number", says)
        return True

    def wrong_number(self, says: str) -> None:
        self.order += 1
        self.sample.setdefault("order", says)

    def paths(self, shown: Iterable[Text]) -> None:
        """A path is made of the kind and the number (`art_5`), and the second of that number has
        `@2` behind it. One without a number has its place: `rct@7`."""
        behind: dict[str, list[str]] = {}
        for unit in shown:
            kind = unit.path[:3]
            base, _, times = unit.path.partition("@")
            if base != (f"{kind}_{unit.number}" if unit.number else kind):
                self.wrong_number(f"{unit.path} is the path of number {unit.number}")
            elif unit.number:
                behind.setdefault(base, []).append(times)
        for base, times_ in behind.items():
            if sorted(times_) != sorted(["", *map(str, range(2, len(times_) + 1))]):
                self.wrong_number(
                    f"{base} is the path of {len(times_)}, with {times_[:9]} behind it"
                )

    def places(
        self, paths: Sequence[str], places: Mapping[str, int], deleted: Collection[str]
    ) -> None:
        """Whether the lines of what is deleted stand between the same articles as in the file."""
        known = [path for path in paths if path in places]
        for path, then in pairwise(known):
            if places[path] > places[then] and (path in deleted or then in deleted):
                self.wrong_number(f"{then} stands in front of {path} in the file")

    def line(self, path: str, says: str) -> None:
        self.deleted += 1
        self.sample.setdefault("deleted", f"{path}: {says}")

    def end(self) -> None:
        """What one article has too few and another too many has only moved."""
        missing, extra = self.missing - self.extra, self.extra - self.missing
        if self.moved and not missing and not extra:
            self.order += self.moved
            says = self.sample.get("missing") or self.sample["extra"]
            self.sample.setdefault("order", says)
        self.missing, self.extra = missing, extra
        for kind, letters in (("missing", missing), ("extra", extra)):
            if not letters:
                self.sample.pop(kind, None)


def _begins(one: str, other: str) -> int:
    """How many characters are the same from the front."""
    low, high = 0, min(len(one), len(other))
    while low < high:
        middle = (low + high + 1) // 2
        if one[low:middle] == other[low:middle]:
            low = middle
        else:
            high = middle - 1
    return low


def _words(text: str, begin: int, end: int | None) -> str:
    """A piece of a text for a person: the characters of its `_row` from `begin` to `end` from
    the back in brackets, and some words on each side. Without an `end` what stands between two
    words there: a sign."""
    text = _NO_END.sub(" ", text.translate(_FLAT))
    places: list[int] = []
    _row(text, places)
    if not places:
        return "nothing"
    if end is None:
        at = to = places[begin] if begin < len(places) else len(text)
        while at and not text[at - 1].isalnum():
            at -= 1
        while to < len(text) and not text[to].isalnum():
            to += 1
    else:
        last = len(places) - end
        at = places[begin] if begin < len(places) else len(text)
        to = places[last - 1] + 1 if last > begin else at
    while at < to and at > 0 and text[at].isalnum() and text[at - 1].isalnum():
        at -= 1
    while at < to < len(text) and text[to].isalnum() and text[to - 1].isalnum():
        to += 1
    before, inside, after = text[max(at - 200, 0) : at], text[at:to], text[to : to + 200]
    before, inside, after = (
        re.sub(rf"[\s{_LINE_ENDS}]+", " ", piece) for piece in (before, inside[:200], after)
    )
    if len(inside) > _INSIDE:
        inside = f"{inside[:_INSIDE]}…"
    return f"“{_cut(before.lstrip(), last=True)}[{inside}]{_cut(after.rstrip(), last=False)}”"


def _cut(text: str, *, last: bool) -> str:
    """The last or the first whole words of a text."""
    if len(text) <= _AROUND:
        return text
    if last:
        return f"…{text[-_AROUND:].partition(' ')[2]}"
    return f"{text[:_AROUND].rpartition(' ')[0]}…"


def _compare(file: _File, shown: Sequence[Text], deleted: frozenset[str]) -> Reading:
    in_force = [unit for unit in shown if unit.path not in deleted]
    found = _Found()
    if file.absent:
        found.sample["absent_file"] = f"the ZIP names {file.absent[0]} and does not hold it"
    for name in sorted(file.named.falling & file.was_read):
        found.wrong_number(f"{name} includes its parts in another order than that of their numbers")
    _compare_around(file, [unit for unit in in_force if _is_around(unit)], found)
    theirs = [_theirs(part) for part in file.parts if part.kind != "txt"]
    # A later act deleted all that is under a title. We show it with that act, not as text.
    titles = [one for one in theirs if one.part.cut and not one.has_text]
    theirs = [one for one in theirs if not one.part.cut or one.has_text]
    ours = [_ours(unit) for unit in in_force if not _is_around(unit)]
    found.paths(unit for unit in shown if not _is_around(unit))
    lines = [unit for unit in shown if unit.path in deleted]
    gone = [
        _Ours(unit.path, unit.number or "", unit.heading or "", unit.heading or "", "")
        for unit in lines
    ]
    places = _compare_lines(file, lines, ours, found)
    for one, other in ((theirs, ours), (titles, gone)):
        for part, unit in _side_by_side(file, one, other):
            file.in_time()
            text, notes = (part.text, part.notes) if part else ("", "")
            path, _, _, our_text, our_notes = unit or _Ours(_NOT_OURS, "", "", "", "")
            if part:
                text = _with_its_title(part, our_text)
                our_text = _without_a_deeper_title(part, unit, our_text)
            same = found.compare(_Pair(path, text, our_text))
            if (
                same
                and part
                and unit
                and (head := _other_heading(part.part, unit.heading)) is not None
            ):  # the text begins with its title once more, or with what we show as one
                found.compare(_Pair(f"the title of {path}", head, unit.heading))
            found.compare(_Pair(f"a note of {path}", notes, our_notes))
            if part and unit and unit.path not in deleted:
                found.number(unit, part)
                places[unit.path] = part.part.at
    found.places([unit.path for unit in shown], places, deleted)
    found.end()
    lost = _lost_rows(file, in_force)
    if lost:
        found.sample["rows"] = _beside_ours(lost[0], in_force)
    return Reading(
        missing=found.missing.total(),
        extra=found.extra.total(),
        rows=len(lost),
        order=found.order,
        signs=found.signs,
        deleted=found.deleted,
        contradicts=found.odd,
        other_number=found.other_number,
        absent_file=len(set(file.absent)),
        unknown=dict(file.unknown),
        sample={kind: text[:SAMPLE] for kind, text in found.sample.items()},
    )


def _number_of(part: _Part) -> str:
    """The number that we give an article, recital or annex which an act deleted, or nothing."""
    label = "".join(part.label)
    if part.kind == "art":
        return part.hidden or (label.split() or [""])[-1]
    if part.kind == "rct":
        return label.strip().strip("()").strip()
    first = next(filter(None, (line.split() for line in label.split(_LINE_ENDS))), [""])
    return first[-1] if _ROMAN_OR_FIGURE.fullmatch(first[-1]) else str(part.place)


def _compare_lines(
    file: _File, lines: Sequence[Text], ours: Sequence[_Ours], found: _Found
) -> dict[str, int]:
    """Our line for each article, recital and annex that an act deleted, against the file. Of those
    that had one number after each other we show the last. Gives the place of each in the file."""
    theirs: dict[tuple[str, str], list[tuple[_Part, _Went]]] = {}
    came = Counter(
        (part.kind, _number_of(part))
        for part in file.parts
        if part.came and _has_text(part, or_head=True)
    )
    for part in file.parts:
        went = part.went or part.head_went or part.gone
        if part.kind != "txt" and went and not _has_text(part) and (number := _number_of(part)):
            theirs.setdefault((part.kind, number), []).append((part, went))
    shown: dict[tuple[str, str], list[Text]] = {}
    for unit in lines:
        shown.setdefault((unit.path[:3], unit.number or ""), []).append(unit)
    in_force = {(unit.path[:3], unit.number) for unit in ours}
    places: dict[str, int] = {}
    known: dict[tuple[str, str], bool] = {}

    def says(line: str, act: str) -> bool:
        file.in_time()
        if (line, act) not in known:
            known[line, act] = _says(file, line, act)
        return known[line, act]

    for key in dict.fromkeys(chain(theirs, shown)):
        file.in_time()
        parts, units = theirs.get(key, []), shown.get(key, [])
        if len(units) == 1 and key not in in_force:
            parts = [max(parts, key=lambda one: one[1])] if parts else []
        at = 0
        for unit in units:
            while at < len(parts) - 1 and not says(unit.text, parts[at][1].act):
                at += 1
            if at == len(parts):
                found.line(unit.path, f"we show “{unit.text[:60]}”, the file does not say so")
                continue
            part, went = parts[at]
            at += 1
            places[unit.path] = part.at
            if not says(unit.text, went.act):
                act = went.act or "an act"
                found.line(unit.path, f"{act} deleted it, we show “{unit.text[:60]}”")
        if parts and not units and not (key in in_force and came[key]):
            act = parts[-1][1].act or "an act"
            found.line(" ".join(key), f"{act} deleted it, and we do not show that")
    return places


def _says(file: _File, line: str, act: str) -> bool:
    """Whether our line names the act that deleted: by its CELEX number, or by the beginning of its
    title in the file, up to its number."""
    begins = _LINE_OF.get(file.language, _LINE_OF["EN"])
    if not act:
        return line == begins.split()[0]
    if not line.startswith(begins):
        return False
    name, title = line.removeprefix(begins), file.titles.get(act, "")
    if name == act:
        return True
    ends, celex = _ENDS_WITH_NUMBER.search(name), _CELEX_NUMBER.match(act)
    if not name or ends is None or celex is None:
        return False
    behind = title[len(name) :][:1]
    is_cut = behind.isdigit() if name[-1].isdigit() else behind.isalpha()
    if title[: len(name)].casefold() != name.casefold() or is_cut:
        return False
    last = _NUMBER_AT_THE_END.search(title)
    own = {number.lstrip("0") for number in ends.groups()}
    return celex[2] in own or (last is not None and last.groups() == celex.groups())


def _is_around(unit: Text) -> bool:
    return unit.path.startswith("txt")


def _compare_around(file: _File, units: Sequence[Text], found: _Found) -> None:
    """The text around the articles, recitals and annexes."""
    lines = Counter(_letters(line) for unit in units for line in unit.text.split("\n"))
    if file.only_titles:
        around = "".join(chain.from_iterable(p.body for p in file.parts if p.kind == "txt"))
        lines -= Counter(map(_letters, around.split(_LINE_ENDS)))
    for texts, place, title in file.only_titles:
        if lines[_letters(title)] > 0:  # "(Articles 98 to 110: free)"
            lines[_letters(title)] -= 1
            texts[place] = f"{_LINE_ENDS}{title}{_LINE_ENDS}"
    theirs = [_theirs(part) for part in file.parts if part.kind == "txt"]
    ours = [_ours(unit) for unit in units]
    for path, one, other in (
        ("txt", [part.text for part in theirs], [unit.text for unit in ours]),
        ("a note of txt", [part.notes for part in theirs], [unit.notes for unit in ours]),
    ):
        found.compare(_Pair(path, _LINE_ENDS.join(one), _LINE_ENDS.join(other)))


def _other_heading(part: _Part, ours: str) -> str | None:
    """The heading in the file when ours has to be compared with it, or none. Words of the article's
    title can stand in front of it, or alone: those behind the number. An annex without a title can
    have one from deeper inside."""
    head, shown = "".join(part.head), _letters(ours)
    if own := _letters(head):
        return None if shown != own and shown.endswith(own) else head
    if part.kind == "anx" or not shown:
        return None
    title = "".join(part.title)
    number = _number_in(title)
    if number and _is_sentence(title, number) and shown == _letters(title):
        return title
    words = title[number.end() :] if number else title
    more = _MORE_NUMBERS if number is None or _NUMBER_OF_TITLE.match(number[0]) else _MORE_ROMAN
    if more.fullmatch(words) or not _letters(words).endswith(shown):
        return head
    return _last_words(words, shown)


def _number_in(title: str) -> re.Match[str] | None:
    """The number in an article's title: in figures, or else a Roman one."""
    return _NUMBER_OF_TITLE.search(title) or _ROMAN_IN_TITLE.search(title)


def _last_words(words: str, letters: str) -> str:
    """The end of `words` that has these letters, with the signs in front of it: `< 5 tonnes`."""
    at, left = len(words), len(letters)
    while left > 0:
        at -= 1
        left -= len(_letters(words[at]))
    signs = at
    while signs > 0 and not words[signs - 1].isalnum():
        signs -= 1
    return words[signs:at].lstrip(_BEFORE_WORDS) + words[at:]


def _is_sentence(title: str, number: re.Match[str]) -> bool:
    """Whether the number of an article stands in a sentence, "In Article 51 on reuse:", which we
    show as a whole."""
    in_front = title[: number.start()].split()
    return bool(in_front) and (in_front[0].startswith("(") or len(in_front) > 1)


def _with_its_title(part: _Theirs, ours: str) -> str:
    """The text with the words of the article's title that are not its number, if we show them:
    `(new)` in `Article 7 (new)` stands in front of our heading."""
    title = "".join(part.part.title)
    number = _number_in(title)
    if number is None:
        return part.text
    own, text = _letters(ours), _letters(part.text)
    words = own[: len(own) - len(text)]
    if not words or not own.endswith(text):
        return part.text
    if not (_is_sentence(title, number) and words == _letters(title)):
        title = title[number.end() :]  # the number itself is not one of the words
    if not _letters(title).endswith(words):
        return part.text
    return f"{_last_words(title, words)}{_LINE_ENDS}{part.text}"


def _without_a_deeper_title(part: _Theirs, unit: _Ours | None, ours: str) -> str:
    """An annex without a title of its own has the first title in it as our heading. That stands
    in its text too, so in front of the text it is left out here."""
    if unit is None or part.part.kind != "anx" or part.part.head or not unit.heading:
        return ours
    heading, text = _letters(unit.heading), _letters(part.text)
    if heading not in text or text.startswith(heading):
        return ours
    return ours.removeprefix(_in_lines(unit.heading))


def _side_by_side(
    file: _File, theirs: Sequence[_Theirs], ours: Sequence[_Ours]
) -> Iterator[tuple[_Theirs | None, _Ours | None]]:
    """Each article, recital and annex of the file with the one of ours in its place."""
    one = [(_row(part.text), _row(part.notes)) for part in theirs]
    other = [(_row(unit.text), _row(unit.notes)) for unit in ours]
    keep = [n for n, texts in enumerate(one) if any(texts)]
    theirs, one = [theirs[n] for n in keep], [one[n] for n in keep]
    keep = [n for n, texts in enumerate(other) if any(texts)]
    ours, other = [ours[n] for n in keep], [other[n] for n in keep]
    file.in_time()

    def beside(
        i: int, j: int, k: int, m: int, size: int | None
    ) -> Iterator[tuple[_Theirs | None, _Ours | None]]:
        """`size`: how many characters must be the same, None for all of them."""
        left = [tuple(text[:size] for text in texts) for texts in one[i:j]]
        right = [tuple(text[:size] for text in texts) for texts in other[k:m]]
        times = Counter(right)
        if sum(times[text] for text in left) * min(len(left), len(right)) > _MANY:
            # No act has so many that are the same: only one beside the other.
            yield from zip_longest(theirs[i:j], ours[k:m])
            return
        for what, a, b, c, d in SequenceMatcher(None, left, right, autojunk=False).get_opcodes():
            if what == "equal" or b - a == d - c:
                yield from zip(theirs[i + a : i + b], ours[k + c : k + d], strict=True)
            elif size is None and what == "replace":
                yield from beside(i + a, i + b, k + c, k + d, _SAME_BEGINNING)
            else:
                yield from zip_longest(theirs[i + a : i + b], ours[k + c : k + d])

    yield from beside(0, len(one), 0, len(other), None)


def _lost_rows(file: _File, units: Sequence[Text]) -> list[tuple[str, ...]]:
    """The rows of the file that no line of ours gives with every value in its column.

    Two kinds count as shown in another shape: a row of a table inside a cell, whose letters
    stand together in our text; and a row of a table that sets articles or recitals side by side,
    which we give one after another."""
    lines = [line for unit in units for line in unit.text.split("\n")]
    have = Counter(_values(line.split("|")) for line in lines)
    whole = _letters("".join(lines))
    lost: list[tuple[str, ...]] = []
    for values, inside, texts in sorted(file.rows, key=lambda row: row.inside or row.texts):
        file.in_time()
        if have[values]:
            have[values] -= 1
        elif not (
            (inside and "".join(values) in whole) or (texts and all(v in whole for v in values))
        ):
            lost.append(values)
    return lost


def _beside_ours(row: tuple[str, ...], units: Iterable[Text]) -> str:
    """A row of the file, beside the line of ours with the same letters."""
    says = f"the file has “{' | '.join(row)}”"
    for unit in units:
        for line in unit.text.split("\n"):
            if _letters(line) == "".join(row):
                return f"{unit.path}: {says}, we show “{line}”"
    return says


def _roman(numeral: str) -> str:
    """A Roman number in figures, or nothing."""
    if set(numeral) - set(_ROMAN):
        return ""
    values = [_ROMAN[letter] for letter in numeral]
    return str(
        sum(-one if one < then else one for one, then in zip(values, [*values[1:], 0], strict=True))
    )


def _is_another(number: str, title: str) -> bool:
    """Whether an article's title in the file has another number than we give. The figures decide,
    and the letter: a plain one, or that of a numeral ("2 bis" is 2A). A title with no number or
    more than one ("Articles 98 to 110") says nothing, and nor does a very long one."""
    if len(title) > _LONG_TITLE:
        return False
    plain = _A_WORD.sub("", title).casefold()
    plain = _FIRST.sub(lambda word: "1" if word[0] == "premier" else "", plain)
    plain = plain.replace(" decies", "decies")
    if len(re.findall(r"\d+", plain)) != 1 or re.fullmatch(r"\d+[a-z]*", number.casefold()) is None:
        return False
    ours = re.match(r"(\d+)([a-z]*)", number.casefold())
    if ours is not None and (numerals := _WITH_NUMERALS.search(plain)):
        letters = "".join(_NUMERALS[one] for one in re.findall(_ONE_NUMERAL, numerals[1]))
        return ours[1] not in plain or ours[2] not in {letters, _letters(numerals[1])}
    figures, letter = re.findall(r"(\d+)[ \xa0]?([a-z]{0,2}\b)?", plain)[0]
    return ours is not None and (ours[1] != figures or (bool(letter) and ours[2] != letter))
