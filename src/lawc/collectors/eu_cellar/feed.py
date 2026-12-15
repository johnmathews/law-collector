"""The CELLAR ingestion notification feed: one Atom page of work notifications.

Each `<entry>` announces that CELLAR created or updated one work. Its Atom `<id>`,
`<title>` and `<link>` are unfilled template text (`${item.cellarUri}_<time>`, F22), so
the reader ignores them: an entry is keyed on `notifEntry:cellarId`, and a work notified
several times keeps its latest notification by `<updated>` (`latest_by_work`).
"""

import xml.etree.ElementTree as ET
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime

from lawc.collectors.base import ParseError
from lawc.collectors.eu_cellar._xml import read_xml

ATOM = "{http://www.w3.org/2005/Atom}"
REQUEST = "{http://publications.europa.eu/atom/notificationRequest}"
ENTRY = "{http://publications.europa.eu/atom/notificationEntry}"
CELLAR_PREFIX = "cellar:"
DELETE = "delete"


@dataclass(frozen=True, slots=True)
class FeedEntry:
    """One notification: the work, when, what kind, its CDM classes and identifiers.

    `classes` are local names (`act_consolidated`); `identifiers` are as the feed gives
    them (`celex:02014R0833-20261127`, `oj:C_202606591`).
    """

    cellar_id: str
    updated: datetime
    type: str
    classes: frozenset[str]
    identifiers: tuple[str, ...]

    @property
    def is_delete(self) -> bool:
        return self.type == DELETE


@dataclass(frozen=True, slots=True)
class FeedPage:
    """One page: its entries in feed order, its number, and whether more pages follow."""

    entries: tuple[FeedEntry, ...]
    page: int
    more: bool


def parse_feed_page(body: bytes) -> FeedPage:
    """Read one feed page. ParseError for anything that is not one."""
    root = read_xml(body, "feed page")
    if root.tag != f"{ATOM}feed":
        msg = f"not an Atom feed page (root element {root.tag!r})"
        raise ParseError(msg)
    page = _text(root.find(f"{REQUEST}page")) or "1"
    more = (_text(root.find(f"{REQUEST}moreEntries")) or "false").lower() == "true"
    entries = tuple(_entry(element) for element in root.findall(f"{ATOM}entry"))
    try:
        number = int(page)
    except ValueError:
        msg = f"the feed page number is not a number: {page!r}"
        raise ParseError(msg) from None
    return FeedPage(entries=entries, page=number, more=more)


def latest_by_work(entries: Iterable[FeedEntry]) -> dict[str, FeedEntry]:
    """The latest notification of each work, keyed by CELLAR UUID (never the Atom id)."""
    works: dict[str, FeedEntry] = {}
    for entry in entries:
        kept = works.get(entry.cellar_id)
        if kept is None or entry.updated >= kept.updated:
            works[entry.cellar_id] = entry
    return works


def _entry(element: ET.Element) -> FeedEntry:
    raw_id = _text(element.find(f"{ENTRY}cellarId"))
    if not raw_id or not raw_id.startswith(CELLAR_PREFIX) or raw_id == CELLAR_PREFIX:
        msg = f"a feed entry has no notifEntry:cellarId (got {raw_id!r})"
        raise ParseError(msg)
    updated_text = _text(element.find(f"{ATOM}updated"))
    try:
        updated = datetime.fromisoformat(updated_text or "")
    except ValueError:
        msg = f"feed entry {raw_id}: <updated> is not a timestamp: {updated_text!r}"
        raise ParseError(msg) from None
    if updated.tzinfo is None:
        msg = f"feed entry {raw_id}: <updated> has no time zone: {updated_text!r}"
        raise ParseError(msg)
    classes = frozenset(
        (_text(c) or "").rpartition("#")[2] for c in element.iter(f"{ENTRY}class") if _text(c)
    )
    identifiers = tuple(
        value for i in element.iter(f"{ENTRY}identifier") if (value := _text(i)) is not None
    )
    return FeedEntry(
        cellar_id=raw_id.removeprefix(CELLAR_PREFIX),
        updated=updated.astimezone(UTC),
        type=(_text(element.find(f"{ENTRY}type")) or "").lower(),
        classes=classes,
        identifiers=identifiers,
    )


def _text(element: ET.Element | None) -> str | None:
    if element is None or element.text is None:
        return None
    return element.text.strip() or None
