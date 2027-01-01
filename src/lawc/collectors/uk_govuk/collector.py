"""Chosen documents of GOV.UK: a whole copy first, then each day what changed.

GOV.UK gives no earlier text, so a day without a copy is lost. This collector has no reader yet: a
run keeps the answers (`lawc.runs.collect_only`). The search lists the documents, the content API
gives each one, and its answer names the attachments that are pages of their own.
docs/sources/uk-govuk.md.
"""

import hashlib
import json
import logging
import re
from collections import Counter, deque
from collections.abc import AsyncIterator, Collection, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from lawc.collectors.base import (
    CollectorError,
    CollectorWithoutReader,
    DocRef,
    Fetched,
    FetchFailedError,
    RawSnapshot,
    Route,
    SourceHttp,
)

if TYPE_CHECKING:
    from lawc.collectors.source_config import SourceConfig

log = logging.getLogger("lawc.collectors.uk_govuk")

HOST = "www.gov.uk"
SITE = f"https://{HOST}"
ROUTE = "api"
LONDON = ZoneInfo("Europe/London")

PAGE_SIZES = (1500, 1490, 1480)
"""The search gives at most 1,500 documents a page. A list that is not whole is read again, each
time in pages of another size: a copy keeps one answer for each address, so the same pages would
replace the first ones, and a later reading would miss what only those named."""
OVERLAP = 50
"""So many documents are on two pages. One that is published anew while the list is read moves to
its end, and all behind it move up."""
MOST_BROKEN = 3
"""After so many broken pages in a row the search is not asked any more."""
SLICES = 30
"""Each document is asked at least once in so many days, whatever the search says of it."""

TYPE = "content_store_document_type"
FIELDS = ("link", "updated_at", TYPE, "is_withdrawn")
"""Never `attachments`: one page of them was 74 MB."""
ATTACHMENT = "html_publication"
"""The type of an attachment that is a page of its own. The search does not list them."""
NOT_THERE = frozenset({404, 410})
NO_DOCUMENT = frozenset({"redirect", "gone", "placeholder"})
"""The types of a content item that says where a document went, or that there is none."""

MOST_NOT_THERE = 20
ONE_IN = 50
"""More documents of a type that are not there are a gap, when they are also more than one in 50."""
JUDGED_FROM = 20
"""A type with fewer documents may be mostly withdrawn."""
LISTED_LATER = timedelta(hours=1)
"""The search was up to 26 minutes behind the documents, and then gives its own later time."""
NAMED = 3
"""How many addresses a reason names. The log names all."""

LEFT_OUT = "left out by a person"
NO_ADDRESS = "no address that can be asked"

PATH = re.compile(r"/(?!/)[^\s\\]+")


class ListError(CollectorError):
    """A page of the search that is broken, or a list without any good page."""


class NotTheDocumentError(CollectorError):
    """An answer of the content API that is not the document that was asked for."""


@dataclass(frozen=True, slots=True)
class Listed:
    """What the search says of one document."""

    type: str
    updated: datetime | None
    """Its last publication, a small edit included. None when the search gives no time."""
    withdrawn: bool


@dataclass(slots=True)
class Listing:
    """What all pages that were read say together."""

    total: int = 0
    """How many documents the search counts, by the last good page."""
    documents: dict[str, Listed] = field(default_factory=dict)
    wrong: dict[str, None] = field(default_factory=dict)
    """The addresses that cannot be asked, as the log shows them."""

    @property
    def named(self) -> int:
        return len(self.documents) + len(self.wrong)

    @property
    def is_whole(self) -> bool:
        return 0 < self.total <= self.named


class GovUkCollector(CollectorWithoutReader):
    emits_withdrawals = False  # a withdrawn document keeps its text; the reader will read the mark

    def __init__(self, config: "SourceConfig", http: SourceHttp) -> None:
        super().__init__(config, http)
        self._skipped: Counter[str] = Counter()
        self.skipped = self._skipped
        self._counted: dict[str, Any] = {}
        self.counted = self._counted
        self._left_out = {one.address for one in config.leave_out}
        self._listed_until: datetime | None = None
        self._attachments: deque[str] = deque()
        """Named by the document that was fetched last, and not yet asked for."""
        self._no_address: list[str] = []

    def routes(self) -> Sequence[Route]:
        return (Route(name=ROUTE, description="GOV.UK's search and content API", hosts=(HOST,)),)

    async def discover(self, since: datetime, *, route: str | None = None) -> AsyncIterator[DocRef]:
        """Each document that was published since `since`, the slice of all others whose turn it
        is, and after each its attachments.

        The run fetches a document before it asks for the next one, so by then `fetch` has noted
        the attachments, also those in an answer that an earlier run got. What a copy can lack
        without a failed request goes in `gaps`."""
        self.route(route)  # refuses an unknown route name
        self._name_what_is_left_out()
        listing = await self._read_the_list()
        self._check_the_list(listing, since)
        due = list(_due(listing, since))
        log.info("%d documents are listed, and %d are asked", len(listing.documents), len(due))
        del listing
        for path, listed in due:
            if (ref := self._ref(path, listed.type, listed.updated)) is not None:
                yield ref
            while self._attachments:
                if (ref := self._ref(self._attachments.popleft(), ATTACHMENT)) is not None:
                    yield ref
        self._check_the_answers()
        log.info("what the documents hold: %s", json.dumps(self._counted, sort_keys=True))

    async def fetch(self, ref: DocRef) -> RawSnapshot:
        assert ref.url is not None  # noqa: S101 - `_ref` gives each one its address
        kind, path = str(ref.hints["type"]), ref.native_id
        answer = await self.http.get(ref.url, usable=lambda had: _is_document(had, path))
        if answer.result.status in NOT_THERE:
            self._count(kind, "not_there")
        snapshot = answer.snapshot(ref)
        item = _item(snapshot.body, path)
        if item["document_type"] in NO_DOCUMENT:
            self._count(kind, "not_there")
            return snapshot
        self._count_what_it_holds(kind, item)
        if self._is_listed_wrongly(ref, item):
            self._count(kind, "listed_with_another_date")
        for each in _attachments(item, "html"):
            address = _path(each.get("url"))
            if address is None:
                self._cannot_ask(f"{each.get('url')!r} in {path}")
            else:
                self._attachments.append(address)
        return snapshot

    def _ref(self, path: str, kind: str, updated: datetime | None = None) -> DocRef | None:
        """What to ask for, unless a person left it out. The run passes over one that it had."""
        url = self.config.endpoint("content") + path
        if url in self._left_out:
            return None
        return DocRef(
            native_id=path, url=url, route=ROUTE, source_modified=updated, hints={"type": kind}
        )

    # --- the list ------------------------------------------------------------------------- #

    async def _read_the_list(self) -> Listing:
        """The whole list, before any document: that takes a minute, so little moves meanwhile."""
        listing, broken, why = Listing(), 0, ""
        for size in PAGE_SIZES:
            start = 0
            while start == 0 or start + OVERLAP < listing.total:
                try:
                    self._add_page(listing, await self._page(start, size))
                    broken = 0
                except CollectorError as error:
                    why = error.result.reason if isinstance(error, FetchFailedError) else str(error)
                    log.warning("the page of the search from %d on is broken: %s", start, why)
                    broken += 1
                    if broken == MOST_BROKEN:
                        break
                start += size - OVERLAP
            if listing.is_whole or broken == MOST_BROKEN:
                break
            log.warning("the list names %d of %d documents", listing.named, listing.total)
        if not listing.documents:
            msg = f"the search names no document: {why}"
            raise ListError(msg)
        return listing

    async def _page(self, start: int, size: int) -> bytes:
        asked = [
            ("count", str(size)),
            ("start", str(start)),
            *((f"filter_{TYPE}[]", name) for name in self.config.document_types),
            ("order", "public_timestamp"),
            ("debug", "include_withdrawn"),
            ("fields", ",".join(FIELDS)),
        ]
        url = f"{self.config.endpoint('search')}?{urlencode(asked, safe='[],')}"
        return (await self.http.get(url)).require_body()

    def _add_page(self, listing: Listing, body: bytes) -> None:
        total, rows = _rows(body, self.config.document_types)
        listing.total = total
        for row in rows:
            path = _path(row.get("link"))
            if path is None:
                listing.wrong[repr(row.get("link"))] = None
                continue
            updated = _time(row.get("updated_at"))
            listing.documents[path] = Listed(row[TYPE], updated, row.get("is_withdrawn") is True)

    def _check_the_list(self, listing: Listing, since: datetime) -> None:
        """What a list lacks though the search answered, by its own count or by ours."""
        for address in listing.wrong:
            self._cannot_ask(address)
        if not listing.is_whole:
            self.gaps.append(
                f"the list names {listing.named} of the {listing.total} documents that it counts"
            )
        found = Counter(listed.type for listed in listing.documents.values())
        withdrawn = Counter(each.type for each in listing.documents.values() if each.withdrawn)
        for name, fewest in self.config.document_types.items():
            if found[name] < fewest:
                self.gaps.append(
                    f"the list names {found[name]} documents of type {name}, and at least "
                    f"{fewest} are expected"
                )
            if found[name] >= JUDGED_FROM and withdrawn[name] * 2 > found[name]:
                self.gaps.append(
                    f"{withdrawn[name]} of the {found[name]} documents of type {name} are withdrawn"
                )
        if not withdrawn:
            self.gaps.append("the list names no withdrawn document, and it was asked for them")
        times = [listed.updated for listed in listing.documents.values() if listed.updated]
        if undated := len(listing.documents) - len(times):
            log.warning(
                "the list has %d document%s without a date: asked each day",
                undated,
                "" if undated == 1 else "s",
            )
        self._listed_until = max(times, default=None)
        if self._listed_until is None or self._listed_until < since:
            self.gaps.append(f"the list names no change since {since:%Y-%m-%d %H:%M %Z}")

    # --- what the documents hold ------------------------------------------------------------ #

    def _count(self, kind: str, name: str, by: int = 1) -> None:
        if by:
            counts = self._counted.setdefault(kind, {})
            counts[name] = counts.get(name, 0) + by

    def _count_what_it_holds(self, kind: str, item: dict[str, Any]) -> None:
        """For the owner's choice about files: a file is on another host, and is not copied."""
        self._count(kind, "documents")
        self._count(kind, "withdrawn", bool(item.get("withdrawn_notice")))
        links = item.get("links")
        languages = links.get("available_translations") if isinstance(links, dict) else None
        self._count(kind, "translations", max(0, len(languages or ()) - 1))
        pages = len(list(_attachments(item, "html")))
        self._count(kind, "with_pages", pages > 0)
        files = list(_attachments(item, "file"))
        sizes = [size for each in files if isinstance(size := each.get("file_size"), int)]
        self._count(kind, "files", len(files))
        self._count(kind, "files_without_size", len(files) - len(sizes))
        self._count(kind, "file_bytes", sum(sizes))
        for each in files:
            formats = self._counted[kind].setdefault("formats", {})
            name = str(each.get("content_type"))
            formats[name] = formats.get(name, 0) + 1
        if files and not pages:
            body = item["details"].get("body")
            self._count(kind, "only_files")
            self._count(kind, "only_files_files", len(files))
            self._count(kind, "only_files_without_size", len(files) - len(sizes))
            self._count(kind, "only_files_bytes", sum(sizes))
            self._count(kind, "only_files_text", len(body) if isinstance(body, str) else 0)

    def _is_listed_wrongly(self, ref: DocRef, item: dict[str, Any]) -> bool:
        """Whether the document has another time than the list said, and the list had later ones:
        then it knew less than it seemed to. No change after the list was read."""
        listed, updated = ref.source_modified, _time(item.get("updated_at"))
        if listed is None or updated is None or self._listed_until is None:
            return False
        return updated <= self._listed_until and abs(updated - listed) > LISTED_LATER

    # --- what is missing ------------------------------------------------------------------- #

    def _name_what_is_left_out(self) -> None:
        """In each run, also for one that was not due: nothing else tells that it is missing."""
        for one in self.config.leave_out:
            self._skipped[LEFT_OUT] += 1
            log.warning("left out since %s: %s (%s)", one.since, one.address, one.reason)

    def _cannot_ask(self, address: str) -> None:
        self._skipped[NO_ADDRESS] += 1
        self._no_address.append(address[:120])
        log.warning("a document is left out, as its address cannot be asked: %s", address[:500])

    def _check_the_answers(self) -> None:
        for kind, counts in self._counted.items():
            missing = counts.get("not_there", 0)
            asked = missing + counts.get("documents", 0)
            if missing > MOST_NOT_THERE and missing * ONE_IN > asked:
                self.gaps.append(f"{missing} of {asked} documents of type {kind} are not there")
        if count := len(self._no_address):
            more = f" and {count - NAMED} more" if count > NAMED else ""
            one = count == 1
            self.gaps.append(
                f"{count} document{'' if one else 's'} cannot be asked, as "
                f"{'its' if one else 'their'} address is missing or wrong: "
                f"{', '.join(self._no_address[:NAMED])}{more}"
            )


# --- which documents are due -------------------------------------------------------------- #


def slice_of(path: str) -> int:
    """The day in the slow pass on which a document has its turn: the same in every process, which
    Python's own `hash` is not."""
    return int.from_bytes(hashlib.sha256(path.encode()).digest()[:8]) % SLICES


def due_slice(since: datetime) -> int:
    """Whose turn it is in a run from `since` on, by the day in London. Never by the clock: a later
    reading of the copy has to ask the same."""
    return since.astimezone(LONDON).date().toordinal() % SLICES


def _due(listing: Listing, since: datetime) -> Iterator[tuple[str, Listed]]:
    """What changed first: a run that breaks off then lacks the least."""
    turn = due_slice(since)
    rest = []
    for path, listed in listing.documents.items():
        if listed.updated is None or listed.updated >= since:
            yield path, listed
        elif slice_of(path) == turn:
            rest.append((path, listed))
    yield from rest


# --- reading the answers ------------------------------------------------------------------- #


def _rows(body: bytes, types: Collection[str]) -> tuple[int, list[dict[str, Any]]]:
    """The documents of a page of the search, and how many the search counts in all."""
    try:
        page = json.loads(body)
    except ValueError as error:
        msg = f"it is no JSON: {error}"
        raise ListError(msg) from error
    page = page if isinstance(page, dict) else {}
    total, rows = page.get("total"), page.get("results")
    if type(total) is not int or not isinstance(rows, list) or not rows:
        msg = "it names no documents, or not how many there are"
        raise ListError(msg)
    for row in rows:
        kind = row.get(TYPE) if isinstance(row, dict) else None
        if kind not in types:
            msg = f"it names a document of type {str(kind)[:80]!r}, which was not asked for"
            raise ListError(msg)
    return total, rows


def _item(body: bytes, path: str) -> dict[str, Any]:
    """The content item in an answer. NotTheDocumentError for anything but the one asked for."""
    try:
        item = json.loads(body)
    except ValueError as error:
        msg = f"the answer is no JSON: {error}"
        raise NotTheDocumentError(msg) from error
    if not isinstance(item, dict) or item.get("base_path") != path:
        named = item.get("base_path") if isinstance(item, dict) else None
        msg = f"the answer is not {path}, but {str(named)[:200]!r}"
        raise NotTheDocumentError(msg)
    kind, details = item.get("document_type"), item.get("details")
    if not isinstance(kind, str):
        msg = f"the answer for {path} has no type"
        raise NotTheDocumentError(msg)
    if kind not in NO_DOCUMENT and not (isinstance(details, dict) and details):
        msg = f"the answer for {path} holds no document"
        raise NotTheDocumentError(msg)
    return item


def _is_document(had: Fetched, path: str) -> bool:
    """Whether a stored answer needs no second question. A document that is not there, or moved,
    gets one: a fault of the portal can look like that."""
    try:
        return _item(had.require_body(), path)["document_type"] not in NO_DOCUMENT
    except CollectorError:
        return False


def _attachments(item: dict[str, Any], kind: str) -> Iterator[dict[str, Any]]:
    """Its attachments of one kind: `html` is a page of its own, `file` a file to download."""
    listed = item["details"].get("attachments")
    for each in listed if isinstance(listed, list) else ():
        if isinstance(each, dict) and each.get("attachment_type") == kind:
            yield each


def _path(address: object) -> str | None:
    """The path of a page of GOV.UK, or None for an address that cannot be asked."""
    if not isinstance(address, str):
        return None
    path = re.split(r"[?#]", address.removeprefix(SITE), maxsplit=1)[0]
    return path if PATH.fullmatch(path) else None


def _time(value: object) -> datetime | None:
    try:
        time = datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None
    return time.replace(tzinfo=LONDON) if time is not None and time.tzinfo is None else time
