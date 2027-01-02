"""Chosen documents of GOV.UK: a whole copy first, then each day what changed.

GOV.UK gives no earlier text, so a day without a copy is lost. This collector has no reader yet: a
run keeps the answers (`lawc.runs.collect_only`). The search lists the documents, the content API
gives each one, and its answer names the attachments: pages of their own, and files. The files of
the types in `files_of` are copied too. docs/sources/uk-govuk.md.
"""

import hashlib
import json
import logging
import re
from collections import Counter, deque
from collections.abc import AsyncIterator, Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode, urlsplit
from zoneinfo import ZoneInfo

import httpx2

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
from lawc.fetch import FetchOutcome
from lawc.fetch.errors import HostClosedError, NoAnswerError, PauseTooLongError
from lawc.fetch.policy import has_a_step

if TYPE_CHECKING:
    from lawc.collectors.source_config import SourceConfig

log = logging.getLogger("lawc.collectors.uk_govuk")

HOST = "www.gov.uk"
SITE = f"https://{HOST}"
ROUTE = "api"
FILES = "files"
"""The endpoint of the file server, and the route that asks only the types in `files_of`, but each
document of them: for the files of documents that an earlier copy has without them."""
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
MOST_FALLEN = 50
"""When the number that the search counts falls by more during a reading, it lost documents."""
SLICES = 30
"""Each document is asked once in so many days, whatever the search says of it."""
ANSWER_LAG = timedelta(hours=1)
"""An answer can be this much older than the moment it came. GOV.UK keeps answers for 5 minutes."""

TYPE = "content_store_document_type"
FIELDS = ("link", "updated_at", TYPE, "is_withdrawn")
"""Never `attachments`: one page of them was 74 MB."""
ATTACHMENT = "html_publication"
"""The type of an attachment that is a page of its own. The search does not list them, so it is not
asked for them; `[document_types]` names how many a copy of everything has at least."""
PAGE_KIND = "html"
NO_PAGE = frozenset({"file", "external"})
"""Attachments that are no page of GOV.UK: a file, or a page of another site. Any other kind but
`PAGE_KIND` is unknown, and could be one."""
WITH_LIST = frozenset(
    {
        "statutory_guidance",
        "regulation",
        "consultation",
        "open_consultation",
        "closed_consultation",
        "consultation_outcome",
        "detailed_guide",
        "manual_section",
    }
)
"""Types whose documents all have a list of attachments, if only an empty one: so it was for all
that were looked at on 2027-01-01. Without it nobody knows whether pages are missing. Manuals and
HMRC's sections have none, and of a case without attachments nothing is known."""
TEXT_NOT_EXPECTED = frozenset({"hmrc_manual", "manual"})
"""Their text is in their sections."""
FILE = "file"
"""The kind of such an attachment, and what the run calls it in place of a type."""
NOT_THERE = frozenset({404, 410})
NO_SUCH_FILE = NOT_THERE | {406}
"""What a run counts as an answer without a file."""
NO_DOCUMENT = frozenset({"redirect", "gone", "placeholder"})
"""The types of a content item that says where a document went, or that there is none."""

MOST_NOT_THERE = 20
ONE_IN = 50
"""More documents of a type that are not there are a gap, when they are also more than one in 50.
The same goes for its files."""
MOST_NOT_THERE_IN_ALL = 200
"""More are a gap whatever their types: 2% of the HMRC sections would be 1,724 documents."""
ALL_NOT_THERE = 5
"""A type of which nothing is there is a gap from so many on. A day asks for few of a small type."""
MOST_WITHOUT_TEXT = 20
"""More of a type are a gap, when they are also more than half of it."""
MOST_NOT_ASKED = 20
"""More documents and attachments that cannot be asked are a gap. Fewer are only named: one wrong
address would otherwise keep every copy incomplete, and each day would ask for everything."""
MOST_FAILED_FILES = 10
"""After so many files in a row that failed, the run asks for no more."""
LARGEST_ERROR = 1_000_000
"""Nothing larger is read as JSON, to see whether it is an error in place of a file."""
STOPS = {FetchOutcome.BLOCKED: "refused one", FetchOutcome.THROTTLED: "asked for a pause"}
"""The answers of the file server after which the run asks for no more files, for the gap."""
SHUT = {
    HostClosedError: STOPS[FetchOutcome.BLOCKED],
    PauseTooLongError: STOPS[FetchOutcome.THROTTLED],
    NoAnswerError: "gave no answer",
}
"""The same, when the fetch layer did not send the request at all."""
JUDGED_FROM = 20
"""A type with fewer documents may be mostly withdrawn."""
LISTED_LATER = timedelta(hours=1)
"""The search was up to 26 minutes behind the documents, and then gives its own later time."""
CAN_BE_OLD = timedelta(days=7)
"""An answer with an older text than the list names is old only when that change is so new, or newer
than the answer. Of an older change the portal has nothing better to give: the two disagree."""
MOST_OLD = 20
"""More old answers are a gap. Fewer wait for their turn of the slow pass. The log names all."""
NAMED = 3
"""How many addresses a reason names. The log names all."""

LEFT_OUT = "left out by a person"
NO_ADDRESS = "no address that can be asked"

PATH = re.compile(r"/(?!/)[^\s\\]+")


class ListError(CollectorError):
    """A page of the search that is broken, or a list without any good page."""


class NotTheDocumentError(CollectorError):
    """An answer of the content API that is not the document that was asked for."""


class NotAFileError(CollectorError):
    """An answer of the file server that is no file, or a refusal."""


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
    highest: int = 0
    """The most that any page counted."""
    cut: bool = False
    """Whether the last reading ended sooner than the highest number of its pages asks for."""
    documents: dict[str, Listed] = field(default_factory=dict)
    read_at: datetime | None = None
    """When its last good page came. No change can be later than that."""
    wrong: dict[str, None] = field(default_factory=dict)
    """The addresses that cannot be asked, as the log shows them."""

    @property
    def named(self) -> int:
        return len(self.documents) + len(self.wrong)

    @property
    def has_fallen(self) -> bool:
        return self.highest - self.total > MOST_FALLEN

    @property
    def is_whole(self) -> bool:
        return 0 < self.total <= self.named and not self.cut and not self.has_fallen


class GovUkCollector(CollectorWithoutReader):
    emits_withdrawals = False  # a withdrawn document keeps its text; the reader will read the mark

    def __init__(self, config: "SourceConfig", http: SourceHttp) -> None:
        super().__init__(config, http)
        self._skipped: Counter[str] = Counter()
        self.skipped = self._skipped
        self._counted: dict[str, Any] = {}
        self.counted = self._counted
        self._left_out = {str(httpx2.URL(one.address)): one.address for one in config.leave_out}
        self._matched: set[str] = set()
        self._listed_until: datetime | None = None
        self._route = ROUTE
        self._attachments: deque[DocRef] = deque()
        """Named by the document that was fetched last, and not yet asked for."""
        self._failed_files = 0
        """In a row."""
        self._no_files: str | None = None
        """Why no file is asked for any more."""
        self._files_not_asked = 0
        self._no_address: list[str] = []
        self._old: list[str] = []
        self._no_good_before: frozenset[str] = frozenset()
        """What the last complete copy had no good answer for, and this one asks for again: the
        paths of documents, and the addresses of files."""

    def routes(self) -> Sequence[Route]:
        api = Route(name=ROUTE, description="GOV.UK's search and content API", hosts=(HOST,))
        if not self.config.files_of:
            return (api,)
        hosts = (HOST, str(urlsplit(self.config.endpoint(FILES)).hostname))
        files = "every document of the types in files_of, with its files"
        return (replace(api, hosts=hosts), Route(name=FILES, description=files, hosts=hosts))

    async def discover(self, since: datetime, *, route: str | None = None) -> AsyncIterator[DocRef]:
        """What the last copy had no good answer for, each document that the list names as newer
        than what the copies have, the slice of all others whose turn it is, and after each its
        attachments. Through the route `files` every
        document of the types in `files_of`, whatever the copies have.

        The run fetches a document before it asks for the next one, so by then `fetch` has noted
        the attachments, also those in an answer that an earlier run got. What a copy can lack
        without a failed request goes in `gaps`."""
        self._route = self.route(route).name  # refuses an unknown one
        self._name_what_is_left_out()
        types = self._listed_types()
        listing = await self._read_the_list(types)
        self._check_the_list(listing, types)
        if self._route == FILES:
            due, everything = list(listing.documents.items()), False
        else:
            self.knows_until = self._listed_until
            due = self._due(listing, since, await self.http.last_answers())
            everything = len(due) == len(listing.documents)
            due = self._again(listing, due, await self.http.to_ask_again()) + due
        log.info("%d documents are listed, and %d are asked", len(listing.documents), len(due))
        del listing
        for path, listed in due:
            if (ref := self._ref(path, listed.type, listed.updated)) is not None:
                yield ref
            while self._attachments:
                attached = self._attachments.popleft()
                if self._no_files is not None and attached.hints["type"] == FILE:
                    self._files_not_asked += 1
                else:
                    yield attached
        self._check_the_answers()
        if everything:
            self._check_the_whole()
        log.info("what the documents hold: %s", json.dumps(self._counted, sort_keys=True))

    async def fetch(self, ref: DocRef) -> RawSnapshot:
        assert ref.url is not None  # noqa: S101 - `_ref` gives each one its address
        if ref.hints["type"] == FILE:
            return await self._fetch_file(ref, ref.url)
        kind, path = str(ref.hints["type"]), ref.native_id
        listed, parent = ref.source_modified, str(ref.hints["in"])
        answer = await self.http.get(
            ref.url, usable=lambda had: _is_document(had, path) and not _is_old(had, path, listed)
        )
        if answer.result.status in NOT_THERE:
            self._note_not_there(kind, path, parent)
        snapshot = answer.snapshot(ref)
        item = _item(snapshot.body, path)
        if item["document_type"] in NO_DOCUMENT:
            self._note_not_there(kind, path, parent)
            return snapshot
        self._count_what_it_holds(kind, item)
        if _is_old(answer, path, listed):
            self.ask_again[path] = kind
            self._old.append(path)
            log.warning("an answer is older than the change that the list names: %s", path)
        if self._is_listed_wrongly(ref, item):
            self._count(kind, "listed_with_another_date")
        if item["document_type"] in WITH_LIST and "attachments" not in item["details"]:
            self._cannot_ask(f"the attachments of {path}, which names none")
        for each in _attachments(item):
            attachment = each if isinstance(each, dict) else {}
            if (what := _type_of(attachment)) in NO_PAGE:
                continue
            address = _path(attachment.get("url")) if what == PAGE_KIND else None
            if address is not None:
                if (page := self._ref(address, ATTACHMENT, parent=parent)) is not None:
                    self._attachments.append(page)
            elif what == PAGE_KIND:
                self._cannot_ask(f"{attachment.get('url')!r} in {path}")
            else:
                self._cannot_ask(f"an attachment of the unknown type {what!r} in {path}")
        if kind in self.config.files_of:
            self._note_files(kind, item, parent)
        return snapshot

    def _note_not_there(self, kind: str, path: str, parent: str) -> None:
        """One that was not there in the last copy either is counted apart. Each day asks for it,
        and on a quiet day for little else of its type, so it would be a gap on every one."""
        self.ask_again[path] = kind if path == parent else f"{kind} {parent}"
        self._count(kind, "still_not_there" if path in self._no_good_before else "not_there")

    def _ref(
        self, path: str, kind: str, updated: datetime | None = None, *, parent: str | None = None
    ) -> DocRef | None:
        """What to ask for, unless a person left it out. The run passes over one that it had.
        `parent` is the document of the list through which an attachment came."""
        url = self._address(path)
        if url is None:
            self._cannot_ask(repr(path))
            return None
        if url in self._left_out:
            self._matched.add(url)
            return None
        return DocRef(
            native_id=path,
            url=url,
            route=self._route,
            source_modified=updated,
            hints={"type": kind, "in": parent or path},
        )

    def _address(self, path: str, endpoint: str = "content") -> str | None:
        """The address of a document or a file, as it is sent, or None when it would lead
        elsewhere. An answer of the portal names the path, and `robots.txt` forbids some of its
        pages, so what is sent is looked at once more, after everything that changes an address."""
        server = self.config.endpoint(endpoint)
        try:
            url = str(httpx2.URL(server + path))
        except httpx2.InvalidURL:
            return None
        return url if url.startswith(server + "/") else None

    def _due(
        self, listing: Listing, since: datetime, had: Mapping[str, datetime]
    ) -> list[tuple[str, Listed]]:
        """What the copies lack, or have in an older form than the list names. `had` tells when
        each answer came, so it does not matter how late the list names a change, and a document
        of a new type is asked at once. What changed comes first: a run that breaks off then lacks
        the least. The slice goes by the day on which the copy began: `since` stands still while no
        copy is complete, and one document that fails every day would keep all others from their
        turn. And a later reading, for which the list comes now, has to ask the same."""
        began = self.http.copy_began or listing.read_at
        assert began is not None  # noqa: S101 - a list without a good page is an error
        turn = due_slice(began)
        changed, rest = [], []
        for path, listed in listing.documents.items():
            last = had.get(self._address(path) or "")
            if (
                last is None
                or listed.updated is None
                or listed.updated >= min(since, last - ANSWER_LAG)
            ):
                changed.append((path, listed))
            elif slice_of(path) == turn:
                rest.append((path, listed))
        return changed + rest

    def _again(
        self, listing: Listing, due: list[tuple[str, Listed]], before: Mapping[str, str]
    ) -> list[tuple[str, Listed]]:
        """What the last complete copy had no good answer for, and nothing else asks for, such as a
        document that was a redirect for one day. For a file or a page it is the document that
        names it: that one can name another by now. One that the list does not name any more was
        removed: asked each day for ever, such documents would add up to a gap."""
        self._no_good_before = frozenset(before)
        already, again, gone = {path for path, _ in due}, {}, 0
        for name, what in before.items():
            path = what.partition(" ")[2] or name
            listed = listing.documents.get(path)
            if listed is None:
                gone += 1
            elif path not in already:
                again[path] = listed
        if gone:
            log.info("%d that were not there are not asked again: the list has them no more", gone)
        return list(again.items())

    # --- files ---------------------------------------------------------------------------- #

    def _note_files(self, kind: str, item: dict[str, Any], parent: str) -> None:
        """Have the document's files asked for next, but for those that a person left out."""
        for each in _of_kind(item, FILE):
            address = self._file_address(each.get("url"))
            if address is None:
                self._count(kind, "files_elsewhere")
                log.warning("not on the file server: %r in %s", each.get("url"), item["base_path"])
            elif address in self._left_out:
                self._matched.add(address)
            else:
                size = each.get("file_size")
                is_json = "json" in str(each.get("content_type"))
                ref = DocRef(
                    native_id=address,
                    url=address,
                    route=self._route,
                    size=size if type(size) is int and size >= 0 else None,
                    hints={
                        "type": FILE,
                        "of": kind,
                        "in": parent,
                        "is_json": is_json,
                    },
                )
                self._attachments.append(ref)

    def _file_address(self, address: object) -> str | None:
        """The address as it is asked, or None for one that is not on the file server."""
        server = self.config.endpoint(FILES)
        if not isinstance(address, str) or not address.startswith(server):
            return None
        path = _path(address.removeprefix(server))
        return None if path is None else self._address(path, FILES)

    async def _fetch_file(self, ref: DocRef, url: str) -> RawSnapshot:
        """One file. A server that refuses, or fails ten times in a row, is not asked for another
        one, and the documents go on: they are on another host, and a day without them is lost."""
        kind = str(ref.hints["of"])
        try:
            answer = await self.http.get(url, usable=lambda had: _is_file(had, ref))
            result = answer.result
            if result.outcome in STOPS:
                self._no_files = STOPS[result.outcome]
                # Not FetchFailedError itself: that of a refusal ends the run.
                raise NotAFileError(str(FetchFailedError(result)))
            snapshot = answer.snapshot(ref)
            _check_file(snapshot.body, ref)
        except (HostClosedError, PauseTooLongError, NoAnswerError) as stop:
            self._no_files = SHUT[type(stop)]
            raise NotAFileError(str(stop)) from stop
        except CollectorError as error:
            if isinstance(error, FetchFailedError) and error.result.status in NO_SUCH_FILE:
                self._failed_files = 0
                self.ask_again[url] = f"{kind} {ref.hints['in']}"
                before = url in self._no_good_before
                self._count(kind, "files_still_not_there" if before else "files_not_there")
                raise
            self._failed_files += 1
            if self._failed_files == MOST_FAILED_FILES:
                self._no_files = self._no_files or f"failed {MOST_FAILED_FILES} times in a row"
            raise
        self._failed_files = 0
        self._count(kind, "files_copied")
        self._count(kind, "files_copied_bytes", len(snapshot.body))
        if ref.size not in (None, len(snapshot.body)):
            self._count(kind, "files_of_another_size")
            log.warning("%d bytes, and %d are stated: %s", len(snapshot.body), ref.size, url)
        return snapshot

    # --- the list ------------------------------------------------------------------------- #

    async def _read_the_list(self, types: Collection[str]) -> Listing:
        """The whole list of these types, before any document: that takes a minute, so little
        moves meanwhile."""
        listing, broken, why = Listing(), 0, ""
        for size in PAGE_SIZES:
            start = most = 0
            while start == 0 or start + OVERLAP < listing.total:
                try:
                    page = await self._page(start, size, types)
                    self._add_page(listing, page.require_body(), types)
                    listing.read_at = page.result.fetched_at
                    most = max(most, listing.total)
                    broken = 0
                except CollectorError as error:
                    why = error.result.reason if isinstance(error, FetchFailedError) else str(error)
                    log.warning("the page of the search from %d on is broken: %s", start, why)
                    broken += 1
                    if broken == MOST_BROKEN:
                        break
                start += size - OVERLAP
            listing.cut = start + OVERLAP < most
            if listing.is_whole or broken == MOST_BROKEN:
                break
            log.warning(
                "the list names %d of %d documents, and the search counted up to %d",
                listing.named,
                listing.total,
                listing.highest,
            )
        if not listing.documents:
            msg = f"the search names no document: {why}"
            raise ListError(msg)
        return listing

    async def _page(self, start: int, size: int, types: Collection[str]) -> Fetched:
        asked = [
            ("count", str(size)),
            ("start", str(start)),
            *((f"filter_{TYPE}[]", name) for name in types),
            ("order", "public_timestamp"),
            ("debug", "include_withdrawn"),
            ("fields", ",".join(FIELDS)),
        ]
        url = f"{self.config.endpoint('search')}?{urlencode(asked, safe='[],')}"
        return await self.http.get(url)

    def _listed_types(self) -> dict[str, int]:
        """The types to ask the search for, in the order of the setting, each with the fewest."""
        asked = self.config.files_of if self._route == FILES else self.config.document_types
        return {
            name: fewest
            for name, fewest in self.config.document_types.items()
            if name in asked and name != ATTACHMENT
        }

    def _add_page(self, listing: Listing, body: bytes, types: Collection[str]) -> None:
        total, rows = _rows(body, types)
        listing.total, listing.highest = total, max(listing.highest, total)
        for row in rows:
            path = _path(row.get("link"))
            if path is None:
                listing.wrong[repr(row.get("link"))] = None
                continue
            updated = _time(row.get("updated_at"))
            listing.documents[path] = Listed(row[TYPE], updated, row.get("is_withdrawn") is True)

    def _check_the_list(self, listing: Listing, types: Mapping[str, int]) -> None:
        """What a list lacks though the search answered, by its own count or by ours."""
        for address in listing.wrong:
            self._cannot_ask(address)
        if listing.named < listing.total:
            self.gaps.append(
                f"the list names {listing.named} of the {listing.total} documents that it counts"
            )
        elif not listing.is_whole:
            self.gaps.append(
                "the number of documents that the search counts fell from "
                f"{listing.highest} to {listing.total}"
            )
        found = Counter(listed.type for listed in listing.documents.values())
        withdrawn = Counter(each.type for each in listing.documents.values() if each.withdrawn)
        for name, fewest in types.items():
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
        assert listing.read_at is not None  # noqa: S101 - a list without a good page is an error
        passed = [time for time in times if time <= listing.read_at]
        if early := len(times) - len(passed):
            log.warning(
                "the list has %d document%s with a date in the future: asked each day",
                early,
                "" if early == 1 else "s",
            )
        self._listed_until = max(passed, default=None)
        if self._listed_until is None:
            self.gaps.append("the list gives no document a date that has passed")

    # --- what the documents hold ------------------------------------------------------------ #

    def _count(self, kind: str, name: str, by: int = 1) -> None:
        if by:
            counts = self._counted.setdefault(kind, {})
            counts[name] = counts.get(name, 0) + by

    def _count_what_it_holds(self, kind: str, item: dict[str, Any]) -> None:
        """For the owner's choice about the files of the types that `files_of` does not name."""
        self._count(kind, "documents")
        self._count(kind, "withdrawn", bool(item.get("withdrawn_notice")))
        links = item.get("links")
        languages = links.get("available_translations") if isinstance(links, dict) else None
        self._count(kind, "translations", max(0, len(languages or ()) - 1))
        body = item["details"].get("body")
        text = body.strip() if isinstance(body, str) else ""
        self._count(kind, "without_text", not text)
        pages = bool(_of_kind(item, PAGE_KIND))
        self._count(kind, "with_pages", pages)
        files = _of_kind(item, FILE)
        if kind in self.config.files_of:
            self._count(kind, "files", len(files))
            return
        sizes = [size for each in files if isinstance(size := each.get("file_size"), int)]
        self._count(kind, "files", len(files))
        self._count(kind, "files_without_size", len(files) - len(sizes))
        self._count(kind, "file_bytes", sum(sizes))
        for each in files:
            formats = self._counted[kind].setdefault("formats", {})
            name = str(each.get("content_type"))
            formats[name] = formats.get(name, 0) + 1
        if files and not pages:
            self._count(kind, "only_files")
            self._count(kind, "only_files_files", len(files))
            self._count(kind, "only_files_without_size", len(files) - len(sizes))
            self._count(kind, "only_files_bytes", sum(sizes))
            self._count(kind, "only_files_text", len(text))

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
        log.warning("a document or an attachment cannot be asked: %s", address[:500])

    def _check_the_answers(self) -> None:
        in_all = files_gone = 0
        for kind, counts in self._counted.items():
            missing, had = counts.get("not_there", 0), counts.get("documents", 0)
            asked = missing + had
            in_all += missing + counts.get("still_not_there", 0)
            if not had and missing >= ALL_NOT_THERE:
                self.gaps.append(f"none of the {asked} documents of type {kind} is there")
            elif _too_many(missing, asked):
                self.gaps.append(f"{missing} of {asked} documents of type {kind} are not there")
            bare = counts.get("without_text", 0)
            if kind not in TEXT_NOT_EXPECTED and bare > MOST_WITHOUT_TEXT and bare * 2 > had:
                self.gaps.append(f"{bare} of {had} documents of type {kind} have no text")
            gone = counts.get("files_still_not_there", 0)
            files_gone += gone + counts.get("files_not_there", 0)
            files, copied = counts.get("files", 0) - gone, counts.get("files_copied", 0)
            for name, what in FILE_FAULTS.items():
                wrong = counts.get(name, 0)
                good = copied - wrong if name == "files_of_another_size" else copied
                if not good and wrong >= ALL_NOT_THERE:
                    self.gaps.append(f"all {wrong} files of type {kind} {what}")
                elif _too_many(wrong, files):
                    self.gaps.append(f"{wrong} of {files} files of type {kind} {what}")
        if in_all > MOST_NOT_THERE_IN_ALL:
            self.gaps.append(f"{in_all} documents in all are not there")
        if files_gone > MOST_NOT_THERE_IN_ALL:
            self.gaps.append(f"{files_gone} files in all are not there")
        if (count := len(self._old)) > MOST_OLD:
            self.gaps.append(
                f"{count} answers are older than the change that the list names: "
                f"{', '.join(self._old[:NAMED])} and {count - NAMED} more"
            )
        if count := self._files_not_asked:
            self.gaps.append(
                f"{count} file{' was' if count == 1 else 's were'} not asked for, as the file "
                f"server {self._no_files}"
            )
        if (count := len(self._no_address)) > MOST_NOT_ASKED:
            self.gaps.append(
                f"{count} documents or attachments cannot be asked: "
                f"{', '.join(self._no_address[:NAMED])} and {count - NAMED} more"
            )

    def _check_the_whole(self) -> None:
        """What only a copy of everything can tell."""
        pages = self._counted.get(ATTACHMENT, {}).get("documents", 0)
        fewest = self.config.document_types.get(ATTACHMENT, 0)
        if pages < fewest:
            self.gaps.append(
                f"the copy has {pages} documents of type {ATTACHMENT}, and at least {fewest} are "
                "expected"
            )
        for url, address in self._left_out.items():
            if url not in self._matched:
                log.warning("nothing was left out for %s", address)


FILE_FAULTS = {
    "files_not_there": "are not there",
    "files_of_another_size": "have another size than stated",
    "files_elsewhere": "are not on the file server",
}


def _too_many(wrong: int, of: int) -> bool:
    return wrong > MOST_NOT_THERE and wrong * ONE_IN > of


# --- which documents are due -------------------------------------------------------------- #


def slice_of(path: str) -> int:
    """The day in the slow pass on which a document has its turn: the same in every process, which
    Python's own `hash` is not."""
    return int.from_bytes(hashlib.sha256(path.encode()).digest()[:8]) % SLICES


def due_slice(began: datetime) -> int:
    """Whose turn it is on the day in London on which the copy began. Never by the clock, nor by the
    time of an answer, which is that of the reading when a copy is read later."""
    return began.astimezone(LONDON).date().toordinal() % SLICES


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
    if isinstance(details, dict) and not isinstance(details.get("attachments", []), list):
        msg = f"the attachments in the answer for {path} are no list"
        raise NotTheDocumentError(msg)
    return item


def _is_document(had: Fetched, path: str) -> bool:
    """Whether a stored answer needs no second question. A document that is not there, or moved,
    gets one: a fault of the portal can look like that."""
    try:
        return _item(had.require_body(), path)["document_type"] not in NO_DOCUMENT
    except CollectorError:
        return False


def _is_old(had: Fetched, path: str, listed: datetime | None) -> bool:
    """Whether the portal gave the text from before a change that the list names."""
    if listed is None:
        return False
    updated = _time(_item(had.require_body(), path).get("updated_at"))
    if updated is None or listed - updated <= LISTED_LATER:
        return False
    return listed >= had.result.fetched_at - CAN_BE_OLD


def _check_file(body: bytes, ref: DocRef) -> None:
    """NotAFileError for an answer that is no file. The fetch layer finds a web page, and a body
    that is shorter than its Content-Length."""
    if not body:
        msg = "the file is empty"
        raise NotAFileError(msg)
    start = body[:100].lstrip()[:1]
    if start in (b"{", b"[") and len(body) <= LARGEST_ERROR and not ref.hints["is_json"]:
        try:
            json.loads(body)
        except ValueError:
            return
        msg = f"the answer is no file, but JSON: {body[:200]!r}"
        raise NotAFileError(msg)


def _is_file(had: Fetched, ref: DocRef) -> bool:
    """Whether a stored answer needs no second question. One of another size than its document
    says is asked for again, in whole: it can be a fault, or a document with an old number."""
    try:
        body = had.require_body()
        _check_file(body, ref)
    except CollectorError:
        return False
    return ref.size in (None, len(body))


def _attachments(item: dict[str, Any]) -> list[Any]:
    listed: list[Any] = item["details"].get("attachments", [])
    return listed


def _of_kind(item: dict[str, Any], kind: str) -> list[dict[str, Any]]:
    """`PAGE_KIND` is a page of its own, `FILE` a file to download."""
    listed = (each for each in _attachments(item) if isinstance(each, dict))
    return [each for each in listed if _type_of(each) == kind]


def _type_of(attachment: dict[str, Any]) -> object:
    """The type of an attachment. CMA cases of 2015 name files without one: there the format says
    that it is no page. Without a format too it stays unknown."""
    named, form = attachment.get("attachment_type"), attachment.get("content_type")
    if named is None and isinstance(form, str) and form and "html" not in form.lower():
        return FILE
    return named


def _path(address: object) -> str | None:
    """The path of a page of GOV.UK, or None for an address that cannot be asked. One with a step
    up in it, encoded or not, could lead to a page that `robots.txt` forbids."""
    if not isinstance(address, str):
        return None
    path = re.split(r"[?#]", address.removeprefix(SITE), maxsplit=1)[0]
    return path if PATH.fullmatch(path) and not has_a_step(path) else None


def _time(value: object) -> datetime | None:
    try:
        time = datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None
    return time.replace(tzinfo=LONDON) if time is not None and time.tzinfo is None else time
