"""The nl_op collector: national gazettes and parliamentary papers (docs/sources/nl-op.md).

Discovery reads two signals (signals.py) and merges them per publication:

- the repository's daily **event files**, which name every manifestation added or
  removed, and so are the only signal for withdrawals (F6);
- **SRU day slices** on `repository.overheid.nl`, one query per day over the seven
  collections (`dt.modified` and `c.product-area`), which catch a change the event files
  miss and say whether a publication has an XML. Never deep offsets: a day too big for
  one slice is split into one query per collection.

A `Verwijderd` becomes a withdrawal only once the fetch layer confirms the XML is gone
(404 or 410, or a redirect to the host root, which is how the repository answers a
removed file): the repository replaces a publication by removing and re-adding it, and a
run between the two events must not tombstone a live work.

The routes: `events` (both signals, the primary), `sru` (SRU only, no withdrawals; also
the backfill route) and `event-files` (event files only, 31 days back at most).

Publications can also be named by their identifiers (`named_works`, `lawc backfill --works`):
one SRU query each.
"""

import dataclasses
import logging
import re
from collections import Counter
from collections.abc import AsyncIterator, Iterable, Sequence
from datetime import date, datetime, timedelta
from urllib.parse import urlencode, urlsplit
from zoneinfo import ZoneInfo

from lawc.collectors.base import (
    BaseCollector,
    CollectorError,
    DocRef,
    DocRefKind,
    Fetched,
    NormalizedDocument,
    RawSnapshot,
    Route,
)
from lawc.collectors.nl_op.collections import (
    IN_SCOPE,
    NO_XML_REASON,
    metric_label,
    skip_reason,
)
from lawc.collectors.nl_op.metrics import SKIPPED
from lawc.collectors.nl_op.publication import (
    LANGUAGE,
    parse_metadata,
    parse_publication,
    schema_version,
)
from lawc.collectors.nl_op.signals import (
    ADDED,
    REMOVED,
    PublicationState,
    SruPage,
    SruRecord,
    day_query,
    identifier_query,
    latest_states,
    parse_event_file,
    parse_sru_page,
)
from lawc.fetch import FetchOutcome

log = logging.getLogger("lawc.collectors.nl_op")

AMSTERDAM = ZoneInfo("Europe/Amsterdam")
REPOSITORY_HOST = "repository.officiele-overheidspublicaties.nl"
SRU_HOST = "repository.overheid.nl"
EVENTS, SRU, EVENT_FILES = "events", "sru", "event-files"
MAX_EVENT_DAYS = 31  # event files read back from today at most; SRU covers older days
SRU_PAGE_SIZE = 1000
MAX_SLICE = 5000  # a day slice above this is split into one query per collection
MAX_SRU_PAGES = 100  # per query: a guard against a paging loop, not a limit
MAX_NAMED_WORKS = 100  # of one run: one SRU query and two downloads each
IDENTIFIER = re.compile(r"[a-z]+(-[0-9A-Za-z]+)+")
"""A publication's identifier: `stcrt-2026-46054`, `kst-36625-1`, `kst-CLXXV-A`. No
character of it means something in a query."""
METADATA_FILE = ["metadata", "metadata.xml"]  # under <collection>/<group>/<id>/<version>/
UNKNOWN_REASON = "unknown"  # of a named publication: SRU has no record of it
ALL_NAMES = tuple(collection.publication_name for collection in IN_SCOPE.values())
# Why a `Verwijderd` was not withdrawn: the XML is still served (a replacement caught
# half-way), or the check itself failed (5xx, 429, ...). A later run that reads the same
# event file (the schedule's overlap rereads the days before) asks again.
WITHDRAWAL_UNCONFIRMED = "withdrawal_unconfirmed"
WITHDRAWAL_CHECK_FAILED = "withdrawal_check_failed"
SERVED = (FetchOutcome.OK, FetchOutcome.NOT_MODIFIED)


@dataclasses.dataclass(frozen=True, slots=True)
class _Place:
    """Where the repository keeps a publication."""

    collection: str
    group: str
    identifier: str
    version: str


class NlOpCollector(BaseCollector):
    def routes(self) -> Sequence[Route]:
        return (
            Route(
                EVENTS,
                "event files plus SRU day slices on repository.overheid.nl",
                hosts=(REPOSITORY_HOST, SRU_HOST),
            ),
            Route(
                SRU,
                "SRU day slices only: no withdrawals; the backfill route",
                hosts=(SRU_HOST, REPOSITORY_HOST),
                backfill=True,
            ),
            Route(
                EVENT_FILES,
                "event files only, 31 days back at most",
                hosts=(REPOSITORY_HOST,),
                history_days=MAX_EVENT_DAYS,
            ),
        )

    def today(self) -> date:
        """Today in Amsterdam, the zone the event files are dated in."""
        return datetime.now(AMSTERDAM).date()

    # --- discovery ------------------------------------------------------------------- #

    async def discover(self, since: datetime, *, route: str | None = None) -> AsyncIterator[DocRef]:
        chosen = self.route(route).name
        today = self.today()
        first = since.astimezone(AMSTERDAM).date()
        states: dict[str, PublicationState] = {}
        if chosen in (EVENTS, EVENT_FILES):
            states = await self._event_states(
                max(first, today - timedelta(days=MAX_EVENT_DAYS)), today
            )
        records: list[SruRecord] = []
        if chosen in (EVENTS, SRU):
            records = [record async for record in self._sru_days(first, today)]
        for ref in self._merge(states, records, chosen, use_sru=chosen != EVENT_FILES):
            if ref.kind is DocRefKind.WITHDRAWN:
                confirmed = await self._confirmed_withdrawal(ref)
                if confirmed is None:
                    continue
                ref = confirmed
            yield ref

    async def backfill(
        self, start: date, end: date, *, route: str | None = None
    ) -> AsyncIterator[DocRef]:
        """Every publication last modified on a day in `[start, end]`, by SRU day slices."""
        chosen = self.route(route or SRU)
        if not chosen.backfill:
            msg = f"route {chosen.name} cannot backfill; use {SRU}"
            raise ValueError(msg)
        records = [record async for record in self._sru_days(start, end)]
        for ref in self._merge({}, records, chosen.name, use_sru=True):
            yield ref

    def check_works(self, works: Sequence[str], route: str) -> None:
        """At most `MAX_NAMED_WORKS` identifiers of publications, through `sru`."""
        if route != SRU:
            msg = f"route {route} cannot collect named works; use {SRU}"
            raise ValueError(msg)
        if not works:
            msg = "the list names no work"
            raise ValueError(msg)
        bad = [work for work in works if IDENTIFIER.fullmatch(work) is None]
        if bad:
            msg = (
                f"not a publication's identifier: {', '.join(map(repr, bad))} (an identifier "
                "looks like stcrt-2026-46054)"
            )
            raise ValueError(msg)
        if len(works) > MAX_NAMED_WORKS:
            msg = (
                f"the list names {len(works)} works, more than the {MAX_NAMED_WORKS} one run "
                "takes; use a window for more"
            )
            raise ValueError(msg)

    async def named_works(self, works: Sequence[str], *, route: str) -> AsyncIterator[DocRef]:
        """Exactly these publications, each asked of SRU by its identifier."""
        self.check_works(works, route)
        refs: list[DocRef] = []
        left_out: dict[str, str] = {}
        for work in works:
            page = await self._sru_page(identifier_query(work), 1)
            record = {found.identifier: found for found in page.records}.get(work)  # the last wins
            if record is None:
                left_out[work] = UNKNOWN_REASON
            elif (reason := skip_reason(record.collection)) is not None:
                left_out[work] = reason
            elif not record.has_xml:
                left_out[work] = NO_XML_REASON
            else:
                refs.append(self._record_ref(record, route))
        if left_out:
            named = ", ".join(f"{work} ({reason})" for work, reason in left_out.items())
            msg = (
                f"{len(left_out)} of the {len(works)} named works cannot be collected: {named}. "
                f"{UNKNOWN_REASON} means that SRU has no record of the publication. Nothing was "
                "downloaded; take them off the list and run again"
            )
            raise CollectorError(msg)
        for ref in refs:
            yield ref

    def _merge(
        self,
        states: dict[str, PublicationState],
        records: Iterable[SruRecord],
        route: str,
        *,
        use_sru: bool,
    ) -> list[DocRef]:
        """One reference per publication in scope; every other publication counted once.

        Per publication: the XML's last event `Verwijderd` gives a withdrawal (it wins
        over SRU, which lists no deletions); `Toegevoegd` gives a document; with no XML
        event, an SRU record with an XML gives a document (a metadata-only change), and
        anything else has no text to collect (`no_xml`).
        """
        listed = {record.identifier: record for record in records}  # a later day's wins
        skipped: Counter[tuple[str, str]] = Counter()
        refs: list[DocRef] = []
        for state in sorted(states.values(), key=lambda s: s.last_at):
            reason = skip_reason(state.collection)
            listing = listed.pop(state.identifier, None)
            if reason is not None:
                skipped[reason, metric_label(state.collection)] += 1
            elif state.xml_action == REMOVED:
                refs.append(self._withdrawal(state, route))
            elif state.xml_action == ADDED:
                refs.append(self._document_ref(state, route))
            elif use_sru and listing is not None and listing.has_xml:
                refs.append(self._record_ref(listing, route))
            else:
                skipped[NO_XML_REASON, metric_label(state.collection)] += 1
        for record in listed.values():
            reason = skip_reason(record.collection)
            if reason is not None:
                skipped[reason, metric_label(record.collection)] += 1
            elif record.has_xml:
                refs.append(self._record_ref(record, route))
            else:
                skipped[NO_XML_REASON, metric_label(record.collection)] += 1
        for (reason, collection), count in sorted(skipped.items()):
            SKIPPED.labels(source=self.config.key, reason=reason, collection=collection).inc(count)
        if skipped:
            log.info(
                "skipped %d publications: %s",
                sum(skipped.values()),
                ", ".join(f"{c} {r} {n}" for (r, c), n in sorted(skipped.items())),
                extra={"source": self.config.key, "route": route},
            )
        return refs

    # --- references ------------------------------------------------------------------ #

    def _xml_url(self, collection: str, group: str, identifier: str, version: str) -> str:
        return self._repository(f"{collection}/{group}/{identifier}/{version}/xml/{identifier}.xml")

    def _document(
        self,
        collection: str,
        group: str,
        identifier: str,
        version: str,
        route: str,
        modified: datetime | None,
    ) -> DocRef:
        return DocRef(
            native_id=identifier,
            url=self._xml_url(collection, group, identifier, version),
            expression_native_id=identifier,
            language=LANGUAGE,
            route=route,
            source_modified=modified,
            hints={"collection": collection, "group": group, "version": version},
        )

    def _document_ref(self, state: PublicationState, route: str) -> DocRef:
        return self._document(
            state.collection, state.group, state.identifier, state.version, route, state.last_at
        )

    def _record_ref(self, record: SruRecord, route: str) -> DocRef:
        return self._document(
            record.collection,
            record.group,
            record.identifier,
            record.version,
            route,
            record.modified,
        )

    def _withdrawal(self, state: PublicationState, route: str) -> DocRef:
        _, at = state.last["xml"]
        day = at.astimezone(AMSTERDAM).date().isoformat()
        return DocRef(
            native_id=state.identifier,
            kind=DocRefKind.WITHDRAWN,
            route=route,
            source_modified=state.last_at,
            hints={"collection": state.collection, "group": state.group, "version": state.version},
            note=(
                f"the repository removed the text of {state.identifier} "
                f"(event file {day}: xml Verwijderd)"
            ),
        )

    async def _confirmed_withdrawal(self, ref: DocRef) -> DocRef | None:
        """The withdrawal, once the publication's XML is absent; else None, counted.

        Absent is `_absent`'s test, the one event files use: 404 or 410 from the repository's host,
        or a redirect to its root that answers an empty 204. The repository answers a
        removed file that way, 301 to its root, which answers 204, exactly as it answers an
        identifier that never existed; it answers no 404 (2026-12-24, W45). A live file
        answers 200 directly. The request goes through the fetch layer (host policy,
        politeness, conditional validators). A text still served at its own URL (200, or
        304) is a replacement in progress; any other answer (a 5xx, a 429, a 403, a redirect
        elsewhere or to a root that does not answer 204, a network error) leaves the
        question open. Neither is withdrawn; a later run that reads the same event file asks
        again.
        """
        collection, group, version = (
            ref.hints.get(key) for key in ("collection", "group", "version")
        )
        if not (
            isinstance(collection, str) and isinstance(group, str) and isinstance(version, str)
        ):  # pragma: no cover - _withdrawal always sets them
            msg = f"{ref.native_id}: the withdrawal's hints lack its collection and group"
            raise CollectorError(msg)
        url = self._xml_url(collection, group, ref.native_id, version)
        fetched = await self.http.get(url)
        result = fetched.result
        if _absent(fetched, url):
            if result.final_url == url:
                how = f"its XML answers {result.status}"
            elif result.outcome is FetchOutcome.NO_CONTENT:
                how = f"its XML redirects to the repository root, which answers {result.status}"
            else:
                how = f"its XML redirects to a page that answers {result.status}"
            return ref.model_copy(update={"note": f"{ref.note}; {how}"})
        # Still served means served at the XML's own URL, not a page it redirects to.
        served = result.outcome in SERVED and result.final_url == url
        reason = WITHDRAWAL_UNCONFIRMED if served else WITHDRAWAL_CHECK_FAILED
        SKIPPED.labels(
            source=self.config.key, reason=reason, collection=metric_label(collection)
        ).inc()
        log.warning(
            "%s: the event files say Verwijderd, but its XML answers %s (%s); not withdrawn "
            "in this run",
            ref.native_id,
            result.status if result.status is not None else result.outcome.value,
            reason,
            extra={"source": self.config.key, "native_id": ref.native_id, "url": url},
        )
        return None

    # --- signals --------------------------------------------------------------------- #

    def _repository(self, path: str) -> str:
        return f"{self.config.endpoint('repository').rstrip('/')}/{path}"

    async def _event_states(self, first: date, last: date) -> dict[str, PublicationState]:
        events = []
        for day in _days(first, last):
            url = self._repository(f"_events/{day.isoformat()}.xml")
            fetched = await self.http.get(url)
            if _absent(fetched, url):
                log.info("no event file for %s", day, extra={"source": self.config.key})
            else:
                events += parse_event_file(fetched.require_body())
        return latest_states(events)

    async def _sru_days(self, first: date, last: date) -> AsyncIterator[SruRecord]:
        for day in _days(first, last):
            async for record in self._sru_day(day):
                yield record

    async def _sru_day(self, day: date) -> AsyncIterator[SruRecord]:
        """One day's records: one slice over the seven collections, or one per collection
        when the day holds more than MAX_SLICE records."""
        first = await self._sru_page(day_query(day, ALL_NAMES), 1)
        if first.total <= MAX_SLICE:
            for record in first.records:
                yield record
            async for record in self._sru_pages(day_query(day, ALL_NAMES), first.next_position, 1):
                yield record
            return
        log.info(
            "SRU slice %s holds %d records: querying each collection",
            day,
            first.total,
            extra={"source": self.config.key},
        )
        for name in ALL_NAMES:
            query = day_query(day, (name,))
            page = await self._sru_page(query, 1)
            if page.total > MAX_SLICE:
                log.warning(
                    "SRU slice %s %s holds %d records: paging it",
                    day,
                    name,
                    page.total,
                    extra={"source": self.config.key},
                )
            for record in page.records:
                yield record
            async for record in self._sru_pages(query, page.next_position, 1):
                yield record

    async def _sru_pages(
        self, query: str, position: int | None, previous: int
    ) -> AsyncIterator[SruRecord]:
        """The pages after the first, while the next position moves forward."""
        pages = 1
        while position is not None and position > previous and pages < MAX_SRU_PAGES:
            page = await self._sru_page(query, position)
            for record in page.records:
                yield record
            pages += 1
            previous, position = position, page.next_position

    async def _sru_page(self, query: str, start: int) -> SruPage:
        parameters = {
            "operation": "searchRetrieve",
            "version": "2.0",
            "query": query,
            "maximumRecords": str(SRU_PAGE_SIZE),
            "startRecord": str(start),
        }
        url = f"{self.config.endpoint('sru')}?{urlencode(parameters)}"
        fetched = await self.http.get(url, conditional=False)
        return parse_sru_page(fetched.require_body())

    # --- fetch and parse ------------------------------------------------------------- #

    async def fetch(self, ref: DocRef) -> RawSnapshot:
        """The publication's XML, with its metadata record added to the reference's hints."""
        collection, group = ref.hints.get("collection"), ref.hints.get("group")
        version = ref.hints.get("version", "1")
        if not (
            isinstance(collection, str) and isinstance(group, str) and isinstance(version, str)
        ):
            msg = f"{ref.native_id}: the reference's hints lack its collection and group"
            raise CollectorError(msg)
        snapshot = await self.http.snapshot(ref)
        url = self._repository(
            "/".join((collection, group, ref.native_id, version, *METADATA_FILE))
        )
        fetched = await self.http.get(url)
        metadata: list[list[str]] = parse_metadata(fetched.require_body())
        hints = {**ref.hints, "metadata": metadata}
        return dataclasses.replace(snapshot, ref=ref.model_copy(update={"hints": hints}))

    # `lawc.runs.correct.DescribesFromStorage`: published documents are read again from storage.

    def work_of(self, expression_native_id: str) -> str:
        return expression_native_id  # a publication is one document

    def described_works(self, url: str) -> Sequence[str]:
        """The publication whose metadata record has this URL."""
        place = self._metadata_place(url)
        return [] if place is None else [place.identifier]

    async def described_documents(self, works: Sequence[str], *, url: str) -> list[DocRef]:
        """The publication of a stored metadata record, as `fetch` leaves its reference."""
        place = self._metadata_place(url)
        if place is None or skip_reason(place.collection) is not None:
            return []
        fetched = await self.http.get(url)
        metadata: list[list[str]] = parse_metadata(fetched.require_body())
        ref = self._document(
            place.collection, place.group, place.identifier, place.version, SRU, None
        )
        hints = {**ref.hints, "metadata": metadata}
        return [ref.model_copy(update={"hints": hints})] if place.identifier in works else []

    def stored_snapshot_ref(self, ref: DocRef, body: bytes) -> DocRef:
        del body  # a publication is always the same XML file
        return ref

    def _metadata_place(self, url: str) -> "_Place | None":
        prefix = self._repository("")
        parts = url.removeprefix(prefix).split("/")
        # <collection>/<group>/<identifier>/<version>/metadata/metadata.xml
        if not url.startswith(prefix) or len(parts) != 6 or parts[4:] != METADATA_FILE:
            return None
        return _Place(*parts[:4]) if all(parts) else None

    def declared_schema_version(self, raw: RawSnapshot) -> str | None:
        """Never None: a file that declares nothing is named too (`schema_version`), so
        an unrecognised one counts as drift."""
        return schema_version(raw)

    def parse(self, raw: RawSnapshot) -> NormalizedDocument:
        return parse_publication(raw, schema_versions=self.config.schema_versions)


def _days(first: date, last: date) -> Iterable[date]:
    day = first
    while day <= last:
        yield day
        day += timedelta(days=1)


def _absent(fetched: Fetched, url: str) -> bool:
    """The repository has no such file: a 404 or 410 from its own host, or a redirect to
    its own root that answers an empty 204.

    A missing event file (a day without one, or today until it is written) answers 301
    to the repository root, which answers 204 (recorded 2026-12-14), and so does a
    removed publication's XML, or one that never existed (2026-12-24, W45). Anything
    else at the root, or on another host, is not absence.
    """
    result = fetched.result
    final, asked = urlsplit(result.final_url), urlsplit(url)
    # Only the host asked speaks for its files: SRU's host has a fetch policy too.
    if final.netloc != asked.netloc:
        return False
    if result.outcome in (FetchOutcome.NOT_FOUND, FetchOutcome.GONE):
        return True
    # The redirect alone is not the answer: a root that fails, refuses or serves a page
    # leaves the question open. Only its empty 204 says "no such file".
    return (
        result.final_url != url
        and final.path in ("", "/")
        and result.outcome is FetchOutcome.NO_CONTENT
    )
