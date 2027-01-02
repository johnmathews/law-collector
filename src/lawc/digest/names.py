"""What a person calls a document, and the portal's own page about it.

The portals' ids are for machines: an EU act has a UUID, and a mail program turns one that ends in
".nl" into a link to somewhere else. So no id of that kind is ever shown. The pages are the
portals', since we have none of our own. Their addresses are made from the id alone: nothing is
asked of a portal here, and no collector reads these pages.
"""

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from urllib.parse import quote, unquote

from lawc.collectors.nl_op.collections import IN_SCOPE

EU_PAGE = "https://eur-lex.europa.eu/legal-content/EN/ALL/?uri="
BWB_PAGE = "https://wetten.overheid.nl/"
GOVUK_PAGE = "https://www.gov.uk"
OP_PAGE = "https://zoek.officielebekendmakingen.nl/{}.html"
"""The address in `nl_op`'s `AUTHENTIC_URL`. A test compares the two."""

FCA_PAGE = "https://handbook.fca.org.uk/handbook/"
"""With the id of a chapter behind it, as `prin2a`. Nothing of ours ever asks for it."""

MAX_NAME, MAX_SUBJECT = 80, 90
NUMBERLESS = "An EU document without a number"

_FCA_STANDARD = re.compile(r"s\d+c\d+")

_UUID = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}(?:\.[a-z]{2,3}\b)?", re.IGNORECASE)
_SERIES = "consolidated:"
_CELEX = re.compile(r"3(\d{4})([RLD])(\d{4})")
_KINDS = {"R": "Regulation", "L": "Directive", "D": "Decision"}
_ONE_NUMBERING = 2015
"""Since this year every EU act is called by its year and then its number. Before it that
depended on the kind of act, so the number is not put into words."""
_NUMBERED = re.compile(r"((?:(?! of ).)*?\d+/\d+(?:/[A-Z]+)?) of\b")
_SUBJECT = re.compile(r" of \d{1,2} [A-Z][a-z]+ \d{4},? (.+)")
_BWB = re.compile(r"(BWB\w\d+)(?:_(\d{4}-\d{2}-\d{2})_\d+)?")
_YEARS = re.compile(r"(\d{4})(\d{4})")


@dataclass(frozen=True, slots=True)
class Named:
    """A document as a person knows it."""

    name: str
    url: str = ""
    """The portal's page about it. Empty when its source has none that we know."""
    about: str = ""
    """What it is about, in a few words of its title."""
    shown: bool = True
    """False when the address holds an id for machines: then it is only behind the link."""


def without_ids(text: str) -> str:
    """`text` without the ids that mean nothing to a person."""
    return _UUID.sub("a document without a number", text)


def has_id(text: str) -> bool:
    return _UUID.search(text) is not None


def short(text: str, most: int) -> str:
    """One line of at most `most` characters, cut after a word where there is one."""
    plain = " ".join("".join(char if char.isprintable() else " " for char in text).split())
    if len(plain) <= most:
        return plain
    cut = plain[:most]
    return f"{cut.rpartition(' ')[0] or cut[:-1]}…"


def law_of(source: str, document: str) -> tuple[str, str | None, date | None]:
    """The law, the language and the start of a version, as far as its own id says them."""
    if source == "nl_bwb" and (found := _BWB.fullmatch(document)):
        try:
            return found[1], None, date.fromisoformat(found[2]) if found[2] else None
        except ValueError:
            return found[1], None, None
    if source == "eu_cellar" and has_id(document):
        law, _, language = document.partition(".")
        return law, language or None, None
    return document, None, None


DUTCH_ONLY = frozenset({"nl_bwb", "nl_op"})
"""Sources whose documents are in one language, which then goes without saying."""


def label(source: str, document: str) -> int:
    """Which text it is of those that start on one day: the Dutch laws count them, from 0."""
    last = document.rpartition("_")[2] if source == "nl_bwb" and _BWB.fullmatch(document) else ""
    return int(last) if last.isdecimal() else 0


def _eu(law: str, number: str | None, title: str | None) -> Named:
    celex = law.removeprefix(_SERIES) if law.startswith(_SERIES) else number
    if not celex or has_id(celex):
        name = short(title, MAX_NAME) if title else NUMBERLESS
        return Named(name, f"{EU_PAGE}CELLAR:{quote(law, safe='')}", shown=False)
    celex = short(celex, MAX_NAME)
    url = f"{EU_PAGE}CELEX:{quote(celex, safe='')}"
    title = title or ""
    if called := _NUMBERED.match(title):
        subject = _SUBJECT.search(title)
        about = short(subject[1], MAX_SUBJECT) if subject else ""
        return Named(f"{short(called[1], MAX_NAME)} ({celex})", url, about)
    if title:
        return Named(f"{short(title, MAX_NAME)} ({celex})", url)
    if found := _CELEX.fullmatch(celex):
        year, kind, count = int(found[1]), _KINDS[found[2]], int(found[3])
        if year >= _ONE_NUMBERING:
            return Named(f"{kind} {year}/{count} ({celex})", url)
        return Named(f"{kind} {celex}", url)
    return Named(f"EU document {celex}", url)


def _bwb(law: str, _: str | None, title: str | None) -> Named:
    number = short(law, MAX_NAME)
    name = f"{short(title, MAX_NAME)} ({number})" if title else f"Dutch law {number}"
    return Named(name, BWB_PAGE + quote(law, safe=""))


def _op(law: str, _: str | None, title: str | None) -> Named:
    """`stcrt-2026-46054` is "Staatscourant 2026, 46054"."""
    url = OP_PAGE.format(quote(law, safe=""))
    about = short(title, MAX_SUBJECT) if title else ""
    for code, collection in IN_SCOPE.items():
        if law.startswith(f"{code}-"):
            rest = law.removeprefix(f"{code}-")
            # A paper of parliament has the number of its file, which can have a dash itself.
            group, _, number = rest.rpartition("-") if code == "kst" else rest.partition("-")
            group = _YEARS.sub(r"\1-\2", group)
            said = ", ".join(part for part in (group, number) if part)
            return Named(short(f"{collection.publication_name} {said}", MAX_NAME), url, about)
    return Named(short(law, MAX_NAME), url, about)


def _govuk(document: str, _: str | None, title: str | None) -> Named:
    """A page by its path, and a file by its name: the rest of its address is an id."""
    if document.startswith("/"):
        name = title or unquote(document.strip("/"))
        return Named(short(name, MAX_NAME), GOVUK_PAGE + document)
    name = unquote(document.rstrip("/").rpartition("/")[2])
    return Named(short(name or document, MAX_NAME), document, shown=False)


def _fca(document: str, _: str | None, title: str | None) -> Named:
    """A chapter by its name in the FCA's own list. The address of a technical standard's page is
    not known: its id is one for machines."""
    if document == "glossary":
        return Named("The FCA's glossary")
    if _FCA_STANDARD.match(document):
        return Named(short(title or "A technical standard of the FCA", MAX_NAME))
    name = title or f"FCA Handbook, {document.upper()}"
    return Named(short(name, MAX_NAME), FCA_PAGE + quote(document, safe=""))


NAMERS: dict[str, Callable[[str, str | None, str | None], Named]] = {
    "eu_cellar": _eu,
    "nl_bwb": _bwb,
    "nl_op": _op,
    "uk_govuk": _govuk,
    "uk_fca_handbook": _fca,
}
"""How each source's documents are called. A test asks for one for every source we collect."""


def named(source: str, law: str, number: str | None = None, title: str | None = None) -> Named:
    """What to call `law`, an id of `source`. `number` is its official number where the id is not
    one, and `title` that of a version we have."""
    if namer := NAMERS.get(source):
        found = namer(law, number, title)
    else:
        found = Named(short(title or law, MAX_NAME))
    return Named(without_ids(found.name), found.url, without_ids(found.about), found.shown)
