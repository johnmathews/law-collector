"""The eu_cellar collector: EU legislation and the Official Journal (docs/sources/eu-cellar.md).

Discovery merges two signals per work, keyed on the CELLAR UUID:

- the **ingestion feed** (`feed.py`) at work level, from `since` to the end of today
  (Brussels time), every page. Keyed on `notifEntry:cellarId`, never on the Atom id,
  which is template text (F22). An entry whose classes are clearly out of scope is
  skipped; a `delete` notification is skipped and counted, never withdrawn (F4).
- a **SPARQL sweep** of the three collected classes by `cmr:lastModificationDate`,
  which covers a gap in the feed. It pages by key (the last work URI of the page
  before), never by offset.

The candidates' metadata comes from SPARQL in batches. An answer that reaches the row
cap may be cut short, so it is never used: the batch is asked for again in two halves,
down to one work, and each halving is logged and counted in
`lawc_collector_metadata_batch_halvings_total`. `classify.py` decides the class and the
languages, and each (CELLAR work, language) becomes one reference whose hints carry the
UUID and the metadata, so `parse` needs nothing else. The reference's `native_id` is the work it
belongs to: the UUID, or for a consolidation its base act's series,
`consolidated:<base CELEX>`; its `expression_native_id` is `<uuid>.<language>`.

Routes: `feed` (both signals, the primary), `sparql` (the sweep only; also the default
backfill route, F12), and one backfill-only route per part of `sparql.SCOPE` (W32):
`sparql-consolidated-in-force`, `sparql-acts-in-force` and `sparql-oj-by-date`. Each
pages its part by key as the sweep pages, through the same metadata, classification and
references, and is a run of its own. All need SPARQL for the metadata. Every request
goes to publications.europa.eu; no policy exists for EUR-Lex.

`lawc reparse` (W38) pairs a stored Formex ZIP with a reference by the Official Journal
key both carry (`stored_snapshot_key`, `ref_snapshot_key`; docs/sources/eu-cellar.md §4.2).
"""

import io
import logging
import re
import zipfile
from collections import Counter
from collections.abc import AsyncIterator, Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from urllib.parse import parse_qs, urlencode
from zoneinfo import ZoneInfo

from prometheus_client import Counter as PrometheusCounter
from pydantic import JsonValue

from lawc.collectors.base import (
    BaseCollector,
    CollectorError,
    DocRef,
    Fetched,
    FetchFailedError,
    KnownVersion,
    Listed,
    ListedWork,
    LookBackBatch,
    NormalizedDocument,
    NormalizedProvision,
    ParseError,
    RawSnapshot,
    Route,
    SourceHttp,
)
from lawc.collectors.eu_cellar import second_reading
from lawc.collectors.eu_cellar.classify import (
    ACT_CONSOLIDATED,
    DELETE_NOTIFICATION,
    LANGUAGES,
    NO_BASE_ACT,
    NO_METADATA,
    NO_START_DATE,
    OUT_OF_SCOPE,
    SCOPE_HINTS,
    bucket,
    classify,
    work_native_id,
)
from lawc.collectors.eu_cellar.compare import on_part, why_gone
from lawc.collectors.eu_cellar.document import (
    declared_schema,
    known_version,
    parse_document,
    stored_provisions,
    version_from,
)
from lawc.collectors.eu_cellar.feed import FeedEntry, latest_by_work, parse_feed_page
from lawc.collectors.eu_cellar.formex import ZIP_MAGIC
from lawc.collectors.eu_cellar.sparql import (
    CELLAR_URI,
    METADATA_ROW_CAP,
    PAGE_SIZE,
    SCOPE,
    ScopePart,
    group_metadata,
    metadata_query,
    modified_query,
    parse_modified,
    parse_select,
    parse_work_list,
    scope_count_query,
    scoped_query,
    standing_query,
)
from lawc.collectors.eu_cellar.sparql import cellar_id as cellar_id_of
from lawc.collectors.eu_cellar.xhtml import is_xhtml_zip
from lawc.collectors.metrics import SKIPPED
from lawc.collectors.source_config import SourceConfig
from lawc.fetch import FetchOutcome

log = logging.getLogger("lawc.collectors.eu_cellar")

BRUSSELS = ZoneInfo("Europe/Brussels")
HOST = "publications.europa.eu"
FEED, SPARQL = "feed", "sparql"
SCOPED_ROUTES: dict[str, ScopePart] = {
    f"sparql-{part.name.replace('_', '-')}": part for part in SCOPE
}
"""One backfill-only route per part of the scope: `sparql-<part name>`."""
MAX_FEED_PAGES = 500  # 500,000 notifications: a guard against a paging loop
SWEEP_WARN_PAGES = 100
MAX_SWEEP_PAGES = 2000
DOCUMENTS_PER_WORK = 3.9
"""References (one a language) a work averages: docs/sources/eu-cellar.md §7."""
SECONDS_PER_DOCUMENT = 3.1
"""A document's fetch, parse and staging at one request every 1.5 seconds. An estimate until
a run measures it: 4.1 s at 2 seconds a request (production run 15, 517 s for 125 documents),
less half a second for each of its two requests (docs/sources/eu-cellar.md §4.1)."""
COUNT_SHORTFALL = 0.005
"""A scoped part that found more than this share fewer works than its count fails."""
LISTS_FAILED_IN_A_ROW = 3  # the look-back's lists: then the portal is away
LIST_ERROR_LENGTH = 100  # of the last one's error, for the run's row: the log has it whole
MAX_NAMED_UNDATED = 50
UNDATED_ACTS, UNDATED_SHARE = 10, 0.25
"""Discovery fails with more acts without a date than this number and this share of them. The
most seen in the three days that a daily run reads is 7, among 189 laws (December 2026)."""
METADATA_BATCH = 40
MAX_NAMED_WORKS = 100  # one run of named works; about 400 documents, 20 minutes
MEDIA_TYPES = {"fmx4": "application/zip;mtype=fmx4", "xhtml": "application/xhtml+xml"}
XHTML_ZIP = "application/zip;mtype=xhtml"
"""All the XHTML files of a language in one ZIP: the end-user manual's "content stream
collection" (docs/sources/eu-cellar.md §5)."""
ATOM = "application/atom+xml"
SPARQL_JSON = "application/sparql-results+json"
SQL_STATE = "x-sql-state"
"""Virtuoso's mark of a partial ("anytime") answer: HTTP 200 with the rows found so far."""
_FALLBACK_STATUSES = frozenset({404, 406})
_SEVERAL_FILES = 300
"""CELLAR's answer when a language's XHTML is several files: a page that lists them."""
_FORMEX_MEMBER = re.compile(r"^([A-Z]+)_(\d{4})(\d{5})([A-Z]{2})\.")
"""A Formex member name of an OJ act since 2023: series, year, number, language."""
_OJ_REFERENCE = re.compile(r"^(?:([A-Z]+)/)?(\d{4})/(\d+)$")
OJ_COLLECTION_PREFIX = "OJ-"
_QUERIED_WORK = re.compile(r"cellar:([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})")
"""A work named in a SPARQL query, as `metadata_query` names it."""

METADATA_HALVINGS = PrometheusCounter(
    "lawc_collector_metadata_batch_halvings",
    "Metadata batches asked for again in two halves because the answer reached the row cap.",
    ["source"],
)


class EuCellarCollector(BaseCollector):
    emits_withdrawals = False  # CELLAR's `delete` notifications are skipped (F4)
    named_works_route = SPARQL  # with the next one: ComparesWorks
    named_works_max = MAX_NAMED_WORKS
    documents_per_work = DOCUMENTS_PER_WORK  # with the next three: CountsWorks
    seconds_per_document = SECONDS_PER_DOCUMENT
    stored_snapshot_media_type = "application/zip"  # with the next three: PairsStoredSnapshots

    def __init__(self, config: SourceConfig, http: SourceHttp) -> None:
        super().__init__(config, http)
        self._skipped: Counter[str] = Counter()
        self.skipped = self._skipped
        self._read: set[str] = set()
        """The works that `discover` read, or knows as deleted: `look_back` leaves them out."""

    def countable_routes(self) -> Sequence[str]:
        return tuple(SCOPED_ROUTES)

    def routes(self) -> Sequence[Route]:
        return (
            Route(FEED, "ingestion feed plus a SPARQL sweep, SPARQL metadata", hosts=(HOST,)),
            Route(
                SPARQL,
                "SPARQL sweep by last modification only; the backfill route",
                hosts=(HOST,),
                backfill=True,
            ),
            *(
                Route(
                    name,
                    f"backfill only, SPARQL: {part.description}",
                    hosts=(HOST,),
                    backfill=True,
                    discover=False,
                )
                for name, part in SCOPED_ROUTES.items()
            ),
        )

    def now(self) -> datetime:
        """The current time, which ends the feed window."""
        return datetime.now(UTC)

    # --- discovery ------------------------------------------------------------------- #

    async def discover(self, since: datetime, *, route: str | None = None) -> AsyncIterator[DocRef]:
        if not self.route(route).discover:
            msg = f"route {route} is for backfill only; discover through {FEED} or {SPARQL}"
            raise CollectorError(msg)
        chosen = self.route(route).name
        skipped: Counter[tuple[str, str]] = Counter()
        candidates: dict[str, datetime | None] = {}
        labels: dict[str, str] = {}
        deleted: set[str] = set()
        if chosen == FEED:
            for entry in (await self._feed(since)).values():
                if entry.is_delete:
                    deleted.add(entry.cellar_id)
                    skipped[DELETE_NOTIFICATION, bucket(entry.classes)] += 1
                elif entry.classes and not entry.classes & SCOPE_HINTS:
                    skipped[OUT_OF_SCOPE, bucket(entry.classes)] += 1
                else:
                    candidates[entry.cellar_id] = entry.updated
                    labels[entry.cellar_id] = bucket(entry.classes)
        async for cellar_id, modified in self._sweep(since, None):
            if cellar_id not in deleted:
                candidates.setdefault(cellar_id, modified)
        self._read = deleted | candidates.keys()
        refs = await self._references(candidates, chosen, skipped, labels)
        self._count(skipped, chosen)
        _check_dates(refs, skipped)
        for ref in refs:
            yield ref

    async def look_back(
        self, since: datetime, may_go_on: Callable[[], bool], listed: Listed
    ) -> AsyncIterator[LookBackBatch]:
        """The works of the three classes changed since `since`, by the sweep's query, a
        metadata batch at a time (docs/sources/eu-cellar.md §3.1). The feed is not read: it
        names the same works by the day of a notice, and a work that is complete again may
        get none."""
        changed = await self._changed_since(since, may_go_on, listed)
        works = sorted(changed, key=lambda work: (changed[work], work))
        for start in range(0, len(works), METADATA_BATCH):
            batch = works[start : start + METADATA_BATCH]
            skipped: Counter[tuple[str, str]] = Counter()
            refs = await self._references(dict.fromkeys(batch), SPARQL, skipped, {})
            self._count(skipped, SPARQL)
            aliases = {
                str(ref.expression_native_id): ("cellar", str(ref.hints["cellar_id"]))
                for ref in refs
            }
            left = len(works) - start - len(batch)
            no_formex = {str(r.expression_native_id) for r in refs if r.hints["format"] != "fmx4"}
            yield LookBackBatch(len(batch), left, refs, aliases, no_formex)

    async def _changed_since(
        self, since: datetime, may_go_on: Callable[[], bool], listed: Listed
    ) -> dict[str, datetime]:
        """The works changed since the day `since` that `discover` did not read, and when, from
        one list for all days and one for each day. Each list lacks works that another has
        (docs/sources/eu-cellar.md §3.1). The one list comes first, because it names most:
        `LISTS_FAILED_IN_A_ROW` end the asking, an outage with three tries each. `listed` hears
        what came of them however they end: a refusal or a long pause leaves in the middle."""
        days = [since + timedelta(days=n) for n in range((self.now() - since).days + 1)]
        lists: list[tuple[str, datetime, datetime | None]] = [
            (f"since {since:%Y-%m-%d}", since, None),
            *((f"{day:%Y-%m-%d}", day, day + timedelta(days=1)) for day in days),
        ]
        changed: dict[str, datetime] = {}
        failed: list[str] = []
        why = ""
        read = in_a_row = 0
        try:
            for name, start, end in lists:
                if in_a_row == LISTS_FAILED_IN_A_ROW or not may_go_on():
                    break
                try:
                    async for work, modified in self._sweep(start, end):
                        if work not in self._read:
                            changed.setdefault(work, modified or start)
                    read += 1
                    in_a_row = 0
                except CollectorError as error:
                    if self.http.outcomes[FetchOutcome.BLOCKED.value]:
                        raise  # a refusal, also a plain 403: the look-back ends the run for it
                    failed.append(name)
                    why = _in_short(error)
                    in_a_row += 1
                    extra = {"source": self.config.key}
                    log.warning("the look-back's list %s: %s", name, error, extra=extra)
        finally:
            left = len(lists) - read - len(failed)
            said = f"{len(failed)} of {len(lists)} lists failed"
            said += f", {left} not read" if left else ""
            said += f": {', '.join(failed)}; {why}" if failed else ""
            listed(len(changed), said if failed or left else None)
        return changed

    async def backfill(
        self, start: date, end: date, *, route: str | None = None
    ) -> AsyncIterator[DocRef]:
        """`sparql`: every work of the three classes last modified on a day in `[start, end]`
        (UTC). A scoped route: the works of its part of `SCOPE` (`_scoped`)."""
        chosen = self.route(route or SPARQL)
        if not chosen.backfill:
            backfills = ", ".join(r.name for r in self.routes() if r.backfill)
            msg = f"route {chosen.name} cannot backfill; use one of {backfills}"
            raise ValueError(msg)
        if chosen.name in SCOPED_ROUTES:
            async for ref in self._scoped(chosen.name, start, end):
                yield ref
            return
        day = start
        while day <= end:
            first = datetime.combine(day, time(), tzinfo=UTC)
            candidates = {w: m async for w, m in self._sweep(first, first + timedelta(days=1))}
            skipped: Counter[tuple[str, str]] = Counter()
            refs = await self._references(candidates, chosen.name, skipped, {})
            self._count(skipped, chosen.name)
            for ref in refs:
                yield ref
            day += timedelta(days=1)

    def check_works(self, works: Sequence[str], route: str) -> None:
        """At most `MAX_NAMED_WORKS` CELLAR work ids, through `sparql`."""
        if route != SPARQL:
            msg = f"route {route} cannot collect named works; use {SPARQL}"
            raise ValueError(msg)
        if not works:
            msg = "the list names no work"
            raise ValueError(msg)
        bad = [work for work in works if cellar_id_of(f"{CELLAR_URI}{work}") != work]
        if bad:
            msg = (
                f"not a CELLAR work id: {', '.join(map(repr, bad))} (an id is a lower-case "
                "UUID, as in a document's CELLAR address)"
            )
            raise ValueError(msg)
        if len(works) > MAX_NAMED_WORKS:
            msg = (
                f"the list names {len(works)} works, more than the {MAX_NAMED_WORKS} one run "
                "takes; use a window or a scoped route for more"
            )
            raise ValueError(msg)

    async def named_works(self, works: Sequence[str], *, route: str) -> AsyncIterator[DocRef]:
        """The documents of exactly these works, from their metadata: no feed, no sweep."""
        self.check_works(works, route)
        skipped: Counter[tuple[str, str]] = Counter()
        left_out: dict[str, str] = {}
        candidates: dict[str, datetime | None] = dict.fromkeys(works)
        refs = await self._references(candidates, route, skipped, {}, left_out)
        self._count(skipped, route)
        if left_out:
            named = ", ".join(f"{work} ({reason})" for work, reason in left_out.items())
            msg = (
                f"{len(left_out)} of the {len(works)} named works cannot be collected: {named}. "
                f"{NO_METADATA} means that CELLAR does not know the work. Nothing was "
                "downloaded; take them off the list and run again"
            )
            raise CollectorError(msg)
        for ref in refs:
            yield ref

    async def _scoped(self, route: str, start: date, end: date) -> AsyncIterator[DocRef]:
        """The works of the route's part of `SCOPE`, page by page.

        Each page's works become references as the `sparql` backfill's do (same metadata
        batches, classification, skips and references) and are yielded before the next
        page is asked for, so a part of tens of thousands of works streams. A part that
        is not windowed reads what is in force now: a window of more than one day says
        otherwise, so it is logged as ignored. A windowed part whose window ends today
        (in Brussels) or later is logged too: works that appear later that day and sort
        before the page key are missed.

        The part counts its works (`scope_count_query`, the same pattern) before its
        first page, so a count that cannot run fails the run before any page, and again
        after its last. If that last count fails, the first stands in for it: days of
        paging are not lost to one failed request. Found more than `COUNT_SHORTFALL`
        short of the count compared, the pages missed works, so the run fails
        (CollectorError) rather than publish a part that ended early. Finding more is no
        error: works enter and leave a part while a run of days pages through it, and
        the endpoint's answers drift.
        """
        part = SCOPED_ROUTES[route]
        extra = {"source": self.config.key, "route": route, "part": part.name}
        if not part.windowed and start != end:
            log.warning(
                "route %s ignores the window %s to %s: it reads what is in force now; "
                "pass one day to --from and --to (today)",
                route,
                start,
                end,
                extra=extra,
            )
        today = self.now().astimezone(BRUSSELS).date()
        if part.windowed and end >= today:
            log.warning(
                "route %s reads up to %s, today or later: works published later that day "
                "whose URI sorts before the page key are missed; end the window yesterday",
                route,
                end,
                extra=extra,
            )
        before = await self.count_works([route], start, end)

        def page(after: str | None) -> str:
            return scoped_query(part, start, end, after=after)

        found = 0
        async for rows in self._pages(f"the scoped backfill's part {part.name}", page):
            candidates = dict(parse_work_list(rows))
            found += len(candidates)
            skipped: Counter[tuple[str, str]] = Counter()
            refs = await self._references(candidates, route, skipped, {})
            self._count(skipped, route)
            for ref in refs:
                yield ref
        after: int | None
        try:
            after = await self.count_works([route], start, end)
        except CollectorError as error:
            log.warning(
                "scoped backfill part %s: the count after the last page failed (%s); "
                "comparing with the count before the first",
                part.name,
                error,
                extra=extra,
            )
            after = None
        counted, used = (before, "first") if after is None else (after, "last")
        log.info(
            "scoped backfill part %s: found %d works; counted %d before the first page "
            "and %s after the last; compared with the %s count",
            part.name,
            found,
            before,
            "none" if after is None else after,
            used,
            extra={**extra, "found": found, "counted_before": before, "counted_after": after},
        )
        if counted - found > COUNT_SHORTFALL * counted:
            msg = (
                f"the scoped backfill's part {part.name} found {found} works but counts "
                f"{counted}: more than {COUNT_SHORTFALL:.1%} short, so pages missed works"
            )
            raise CollectorError(msg)

    async def count_works(self, routes: Sequence[str], start: date, end: date) -> int:
        """The distinct works of the scoped routes' parts together, by one COUNT query;
        the window as the routes take it. `lawc count` asks it too."""
        unknown = [route for route in routes if route not in SCOPED_ROUTES]
        if unknown or not routes:
            msg = f"only the scoped routes can count: {', '.join(SCOPED_ROUTES)}"
            raise ValueError(msg)
        parts = [SCOPED_ROUTES[route] for route in routes]
        rows = await self._sparql(scope_count_query(parts, start, end))
        try:
            [row] = rows
            return int(row["works"])
        except (ValueError, KeyError) as error:
            msg = f"not a COUNT answer: {rows!r}"
            raise ParseError(msg) from error

    def _count(self, skipped: Counter[tuple[str, str]], route: str) -> None:
        for (reason, label), count in sorted(skipped.items()):
            SKIPPED.labels(source=self.config.key, reason=reason, collection=label).inc(count)
            self._skipped[reason] += count
        if skipped:
            log.info(
                "skipped %d works: %s",
                sum(skipped.values()),
                ", ".join(
                    f"{label} {reason} {n}" for (reason, label), n in sorted(skipped.items())
                ),
                extra={"source": self.config.key, "route": route},
            )

    # --- comparing with what is published (`lawc compare`, W64) ------------------------ #

    def comparable_routes(self) -> Sequence[str]:
        return [name for name, part in SCOPED_ROUTES.items() if not part.windowed]

    def covers(self, route: str, work_type: str, metadata: Mapping[str, object]) -> bool:
        return on_part(SCOPED_ROUTES[route], work_type, metadata)

    def work_of(self, expression_native_id: str) -> str:
        return expression_native_id.rpartition(".")[0]

    async def listed_pages(self, route: str) -> AsyncIterator[list[str]]:
        part, today = SCOPED_ROUTES[route], self.now().date()

        def page(after: str | None) -> str:
            return scoped_query(part, today, today, after=after)

        async for rows in self._pages(f"the list of {part.name}", page):
            yield [work for work, _ in parse_work_list(rows)]

    def describe_batch(self) -> int:
        return METADATA_BATCH

    async def describe_works(self, works: Sequence[str]) -> list[ListedWork]:
        """Decided as `_references` decides it: the same metadata and the same `classify`."""
        metadata = await self._metadata(works)
        described: list[ListedWork] = []
        for work in works:
            found = metadata.get(work, {})
            decision = classify(work, found)
            described.append(
                ListedWork(
                    work=work,
                    name=next(iter(found.get("celex", ())), ""),
                    documents={
                        language: _expression_id(work, language) for language in decision.languages
                    },
                    left_out=decision.skip_reason if found else NO_METADATA,
                    described=bool(found),
                    law=(work_native_id(decision.cls, work, found) or "") if decision.cls else "",
                    version=version_from(decision.cls, found) if decision.cls else None,
                )
            )
        return described

    async def why_gone(self, route: str, works: Sequence[str]) -> dict[str, str]:
        metadata = await self._metadata(works)
        rows = await self._sparql(standing_query(works))
        if len(rows) >= METADATA_ROW_CAP:
            msg = f"the standing of {len(works)} works reached the cap of {METADATA_ROW_CAP} rows"
            raise CollectorError(msg)
        standing = group_metadata(rows)
        part = SCOPED_ROUTES[route]
        reasons = {
            work: why_gone(part, work, metadata.get(work), standing.get(work, {})) for work in works
        }
        return {work: reason for work, reason in reasons.items() if reason is not None}

    # --- references ------------------------------------------------------------------ #

    # --- published documents, read again from storage (lawc reparse --expressions) ------ #

    def described_works(self, url: str) -> Sequence[str]:
        """The works of a stored metadata answer, by its URL. None for another question, for
        another form of this one, and for works that `_references` would not ask for in this
        one question: more than a batch, or in another order."""
        base, _, parameters = url.partition("?")
        if base != self.config.endpoint("sparql"):
            return []
        query = parse_qs(parameters).get("query", [""])[0]
        works = _QUERIED_WORK.findall(query)
        if not works or len(works) > METADATA_BATCH or works != sorted(set(works)):
            return []
        return works if query == metadata_query(works, limit=METADATA_ROW_CAP) else []

    async def described_documents(self, works: Sequence[str], *, url: str) -> list[DocRef]:
        """The documents of these works, from their metadata: no feed, no sweep. A work that
        is out of scope today gives none."""
        del url  # the question is made again from the works
        return await self._references(dict.fromkeys(works), SPARQL, Counter(), {})

    async def _references(
        self,
        candidates: dict[str, datetime | None],
        route: str,
        skipped: Counter[tuple[str, str]],
        labels: dict[str, str],
        left_out: dict[str, str] | None = None,
    ) -> list[DocRef]:
        """One reference per (work, language) in scope, in UUID order; skips counted.

        `labels` holds the feed's bucket of each work, for a work SPARQL does not know.
        `left_out`, when given, gets each skipped work with its reason."""

        def skip(cellar_id: str, reason: str, label: str) -> None:
            skipped[reason, label] += 1
            if left_out is not None:
                left_out[cellar_id] = reason

        ids = sorted(candidates)
        undated: list[str] = []
        refs: list[DocRef] = []
        for batch_start in range(0, len(ids), METADATA_BATCH):
            batch = ids[batch_start : batch_start + METADATA_BATCH]
            metadata = await self._metadata(batch)
            for cellar_id in batch:
                found = metadata.get(cellar_id)
                if not found:
                    skip(cellar_id, NO_METADATA, labels.get(cellar_id, "other"))
                    continue
                decision = classify(cellar_id, found)
                if decision.cls is None:
                    skip(cellar_id, str(decision.skip_reason), decision.bucket)
                    if decision.skip_reason == NO_START_DATE:
                        undated.append(cellar_id)
                    continue
                native_id = work_native_id(decision.cls, cellar_id, found)
                if native_id is None:  # pragma: no cover - classify skips it as no_base_act
                    skip(cellar_id, NO_BASE_ACT, decision.bucket)
                    continue
                modified = candidates[cellar_id]
                if modified is None and (dates := found.get("modified")):  # a named work
                    modified = parse_modified(dates[-1])
                for language, fmt in decision.languages.items():
                    hints: dict[str, JsonValue] = {
                        "cellar_id": cellar_id,
                        "class": decision.cls,
                        "language_code": LANGUAGES[language],
                        "format": fmt,
                        "formats": list(decision.formats[language]),
                        "metadata": {key: list(values) for key, values in found.items()},
                    }
                    refs.append(
                        DocRef(
                            native_id=native_id,
                            url=f"{self.config.endpoint('cellar').rstrip('/')}/{cellar_id}",
                            expression_native_id=_expression_id(cellar_id, language),
                            language=language,
                            accept=MEDIA_TYPES[fmt],
                            route=route,
                            source_modified=modified,
                            hints=hints,
                        )
                    )
        if undated:
            log.info(
                "%d acts have no date to start from: %s",
                len(undated),
                ", ".join(undated[:MAX_NAMED_UNDATED]),
                extra={"source": self.config.key, "route": route},
            )
        return refs

    # --- signals --------------------------------------------------------------------- #

    async def _feed(self, since: datetime) -> dict[str, FeedEntry]:
        """The latest notification per work from `since` to the end of today (Brussels)."""
        start = since.astimezone(BRUSSELS).replace(tzinfo=None, microsecond=0)
        end = datetime.combine(self.now().astimezone(BRUSSELS).date(), time(23, 59, 59))
        entries: list[FeedEntry] = []
        page = 1
        while True:
            if page > MAX_FEED_PAGES:
                msg = f"the ingestion feed has more than {MAX_FEED_PAGES} pages since {start}"
                raise CollectorError(msg)
            parameters = {
                "startDate": start.isoformat(),
                "endDate": end.isoformat(),
                "wemiClasses": "work",
                "page": str(page),
            }
            url = f"{self.config.endpoint('feed')}?{urlencode(parameters)}"
            fetched = await self.http.get(url, headers={"Accept": ATOM}, conditional=False)
            result = parse_feed_page(_body(fetched, "ingestion feed"))
            entries += result.entries
            if not result.more or not result.entries:
                break
            page += 1
        return latest_by_work(entries)

    async def _sparql(self, query: str) -> list[dict[str, str]]:
        """The rows of one SPARQL answer. An answer the endpoint marks as partial is a
        failed fetch: Virtuoso's "anytime" answer, sent when a query reaches the
        endpoint's execution limit, is HTTP 200 with the rows found so far and says so
        only in `X-SQL-State` (and `X-SQL-Message`). Read as a whole answer, a cut page
        would end a sweep or a part early, silently.

        The fetch layer asks again for a cut answer (`incomplete_if`), under the host's
        retry policy: three tries with backoff. One cut on every try is an `error` fetch,
        raised as a FetchFailedError naming the state and message."""
        url = f"{self.config.endpoint('sparql')}?{urlencode({'query': query})}"
        fetched = await self.http.get(
            url,
            headers={"Accept": SPARQL_JSON},
            conditional=False,
            incomplete_if=(SQL_STATE,),
        )
        result = fetched.result
        if not fetched.ok and (state := result.headers.get(SQL_STATE)) is not None:
            message = result.headers.get("x-sql-message", "no X-SQL-Message")
            reason = (
                f"partial SPARQL answer after {result.attempts} attempts: "
                f"X-SQL-State {state} ({message})"
            )
            raise FetchFailedError(replace(result, reason=reason))
        return parse_select(_body(fetched, "SPARQL"))

    async def _sweep(
        self, start: datetime, end: datetime | None
    ) -> AsyncIterator[tuple[str, datetime | None]]:
        """Works of the three classes last modified in `[start, end)`, page by page."""

        def page(after: str | None) -> str:
            return modified_query(start, end, after=after)

        async for rows in self._pages(f"the SPARQL sweep from {start}", page):
            for item in parse_work_list(rows):
                yield item

    async def _pages(
        self, what: str, query: Callable[[str | None], str]
    ) -> AsyncIterator[list[dict[str, str]]]:
        """The rows of a keyset-paged query, one page at a time: the sweep's, and each
        scoped backfill part's. `query(after)` is the page after the work `after` (None
        for the first).

        Keyset paging: each page asks for the works after the last one of the page before.
        A page whose last work does not sort after that key (an endpoint that ignored it
        would answer the same page forever) and more than `MAX_SWEEP_PAGES` pages are
        errors, never a silent cut.
        """
        after: str | None = None
        for page in range(1, MAX_SWEEP_PAGES + 1):
            rows = await self._sparql(query(after))
            yield rows
            if len(rows) < PAGE_SIZE:
                return
            last = cellar_id_of(rows[-1].get("work", ""))
            if last is None or (after is not None and last <= after):
                msg = (
                    f"{what} did not move past {after or 'its start'} "
                    f"on page {page} (last work {rows[-1].get('work')!r})"
                )
                raise CollectorError(msg)
            if page == SWEEP_WARN_PAGES:
                log.warning(
                    "%s holds more than %d pages; paging on",
                    what,
                    SWEEP_WARN_PAGES,
                    extra={"source": self.config.key},
                )
            after = last
        msg = f"{what} has more than {MAX_SWEEP_PAGES} pages"
        raise CollectorError(msg)

    async def _metadata(self, batch: Iterable[str]) -> dict[str, dict[str, list[str]]]:
        """The grouped metadata of a batch of works.

        An answer that reaches the row cap may have been cut short by the endpoint, so it
        is never used: the batch is asked for again in two halves, recursively, each
        halving logged and counted. The floor is one work: one whose metadata alone
        reaches the cap is an error naming it.
        """
        ids = list(batch)
        rows = await self._sparql(metadata_query(ids, limit=METADATA_ROW_CAP))
        if len(rows) < METADATA_ROW_CAP:
            return group_metadata(rows)
        if len(ids) == 1:
            msg = (
                f"the SPARQL metadata of work {ids[0]} alone reached the cap of "
                f"{METADATA_ROW_CAP} rows and may be cut short; refusing to use it"
            )
            raise CollectorError(msg)
        middle = len(ids) // 2
        METADATA_HALVINGS.labels(source=self.config.key).inc()
        log.warning(
            "the SPARQL metadata of %d works (%s to %s) reached the cap of %d rows; "
            "asking for it in two halves of %d and %d",
            len(ids),
            ids[0],
            ids[-1],
            METADATA_ROW_CAP,
            middle,
            len(ids) - middle,
            extra={"source": self.config.key},
        )
        return {**await self._metadata(ids[:middle]), **await self._metadata(ids[middle:])}

    # --- fetch and parse ------------------------------------------------------------- #

    async def fetch(self, ref: DocRef) -> RawSnapshot:
        """The expression's file through content negotiation; XHTML when Formex is missing,
        in a ZIP when the XHTML is several files."""
        fmt = str(ref.hints.get("format", "fmx4"))
        formats = ref.hints.get("formats")
        listed = [str(f) for f in formats] if isinstance(formats, list) else [fmt]
        code = str(ref.hints.get("language_code", ""))
        if fmt == "xhtml":
            return await self._xhtml(ref, code)
        try:
            return await self._negotiate(ref, fmt, code)
        except FetchFailedError as error:
            if "xhtml" not in listed or error.result.status not in _FALLBACK_STATUSES:
                raise
            log.info(
                "%s %s: no Formex (HTTP %s), fetching XHTML",
                ref.native_id,
                ref.language,
                error.result.status,
                extra={"source": self.config.key},
            )
        return await self._xhtml(ref, code)

    async def _xhtml(self, ref: DocRef, code: str) -> RawSnapshot:
        """The language's XHTML: its one file, or a ZIP of all when CELLAR answers that there
        are several. The ZIP is asked for once, and any other answer to that is a failure."""
        try:
            return await self._negotiate(ref, "xhtml", code)
        except FetchFailedError as error:
            if error.result.status != _SEVERAL_FILES:
                raise
        log.info(
            "%s %s: the XHTML is several files, fetching them as a ZIP",
            ref.native_id,
            ref.language,
            extra={"source": self.config.key},
        )
        return await self._negotiate(ref, "xhtml", code, accept=XHTML_ZIP)

    async def _negotiate(
        self, ref: DocRef, fmt: str, code: str, *, accept: str | None = None
    ) -> RawSnapshot:
        """One request for the file in a format. The reference gets the format's own Accept
        whatever `accept` was sent, as discovery sets it: a rerun matches a stored file on
        it (`lawc.runs.reuse`), and the ZIP is how CELLAR delivers this XHTML."""
        if ref.url is None:
            msg = f"{ref.native_id} has no url to fetch"
            raise CollectorError(msg)
        headers = {"Accept": accept or MEDIA_TYPES[fmt], "Accept-Language": code.lower()}
        # Never conditional: the URL is the same for every language (docs §5).
        fetched = await self.http.get(ref.url, headers=headers, conditional=False)
        updated = ref.model_copy(
            update={"accept": MEDIA_TYPES[fmt], "hints": {**ref.hints, "format": fmt}}
        )
        result = fetched.result
        try:
            body = fetched.require_body()
        except FetchFailedError as error:
            raise FetchFailedError(error.result, updated) from None
        return RawSnapshot.from_bytes(
            updated,
            body,
            source_url=result.final_url,
            retrieved_at=result.fetched_at,
            media_type=result.content_type,
            blob_key=result.blob.key if result.blob is not None else None,
        )

    def declared_schema_version(self, raw: RawSnapshot) -> str | None:
        return declared_schema(raw.body)

    # --- pairing a stored file with its reference (lawc reparse) ---------------------- #

    def stored_snapshot_key(self, body: bytes) -> str | None:
        """The OJ key of a stored Formex ZIP: `L/2026/1695|NL` from member names such as
        `L_202601695NL.002601.fmx.tif`, the number without its leading zeros. None for a
        file that is not a ZIP, names no OJ act this way (pre-2023 issues are named
        `L_2006367NL...`; a consolidation `CL...`) or names more than one. Reads only the
        ZIP's directory; pure."""
        if not body.startswith(ZIP_MAGIC):
            return None
        try:
            names = zipfile.ZipFile(io.BytesIO(body)).namelist()
        except (zipfile.BadZipFile, ValueError):
            return None
        keys = {
            f"{found[1]}/{found[2]}/{int(found[3])}|{found[4]}"
            for name in names
            if (found := _FORMEX_MEMBER.match(name.rpartition("/")[2]))
        }
        return keys.pop() if len(keys) == 1 else None

    def ref_snapshot_key(self, ref: DocRef) -> str | None:
        """A reference's OJ key: its `oj_reference` (`L/2026/1695`) and its language. A
        reference without the series (`2026/1566`) takes it from its `oj_collection`
        (`.../OJ-L`). None when either is missing, or when the metadata names more than
        one distinct reference or collection (`ref_snapshot_ambiguity` says which): the
        lists are sorted, so a first value is no choice. Pure."""
        if self.ref_snapshot_ambiguity(ref) is not None or ref.language is None:
            return None
        references = _oj_references(ref)
        found = _OJ_REFERENCE.match(references[0]) if len(references) == 1 else None
        if found is None or found.group(1) is None:
            return None  # none, unreadable, or no series and no collection to give one
        return f"{references[0]}|{ref.language.upper()}"

    def ref_snapshot_ambiguity(self, ref: DocRef) -> str | None:
        """Why a reference cannot be paired by one key: its metadata names several OJ
        references or several OJ collections. References are compared normalised
        (`_oj_references`), so `L/2026/1695` and `2026/1695` with collection OJ-L are
        one. None otherwise. Pure."""
        references = _oj_references(ref)
        if len(references) > 1:
            return f"several OJ references: {', '.join(references)}"
        collections = _oj_values(ref, "oj_collection")
        if len(collections) > 1:
            names = ", ".join(value.rpartition("/")[2] for value in collections)
            return f"several OJ collections: {names}"
        return None

    def stored_snapshot_ref(self, ref: DocRef, body: bytes) -> DocRef:
        """The reference as a fetch of this stored file would have left it: its format
        (`fmx4` for a ZIP, but `xhtml` for a ZIP of HTML files and for any other file) and
        Accept, as `_negotiate` sets them."""
        fmt = "fmx4" if body.startswith(ZIP_MAGIC) and not is_xhtml_zip(body) else "xhtml"
        return ref.model_copy(
            update={"accept": MEDIA_TYPES[fmt], "hints": {**ref.hints, "format": fmt}}
        )

    def version_of(self, ref: DocRef) -> KnownVersion | None:
        return known_version(ref)

    def stored_provisions(self, body: bytes) -> Sequence[NormalizedProvision]:
        return stored_provisions(body)

    def parse(self, raw: RawSnapshot) -> NormalizedDocument:
        return parse_document(raw, schema_versions=self.config.schema_versions)

    # `lawc.runs.text_check.ReadsTwice`: the texts are compared with a second reading.

    @staticmethod
    def second_reading(
        body: bytes, shown: Iterable[second_reading.Text], deleted: Collection[str], *, on: date
    ) -> second_reading.Reading | None:
        del on  # each file has the text of one day, so nothing in it depends on the day
        return second_reading.read_again(body, shown, deleted)

    @staticmethod
    def unknown_names(body: bytes) -> dict[str, int]:
        return second_reading.unknown_names(body)

    @staticmethod
    def is_known(name: str) -> bool:
        return second_reading.is_known(name)


def _oj_values(ref: DocRef, key: str) -> list[str]:
    """The distinct values of one SPARQL metadata field in a reference's hints, sorted."""
    metadata = ref.hints.get("metadata")
    values = metadata.get(key) if isinstance(metadata, dict) else None
    if not isinstance(values, list):
        return []
    return sorted({str(value) for value in values})


def _oj_references(ref: DocRef) -> list[str]:
    """The distinct OJ references of a reference's metadata, normalised and sorted: the
    series from its one `oj_collection` given to a reference without one, the number's
    leading zeros dropped (`2026/01695` with OJ-L is `L/2026/1695`). A reference that
    does not read as one, or lacks a series with no single collection to give it, stays
    as it is."""
    collections = _oj_values(ref, "oj_collection")
    series: str | None = None
    if len(collections) == 1:
        name = collections[0].rpartition("/")[2]
        if name.startswith(OJ_COLLECTION_PREFIX) and len(name) > len(OJ_COLLECTION_PREFIX):
            series = name.removeprefix(OJ_COLLECTION_PREFIX)
    normalised: set[str] = set()
    for value in _oj_values(ref, "oj_reference"):
        found = _OJ_REFERENCE.match(value)
        given = found.group(1) or series if found is not None else None
        if found is None or given is None:
            normalised.add(value)
        else:
            normalised.add(f"{given}/{found.group(2)}/{int(found.group(3))}")
    return sorted(normalised)


def _in_short(error: CollectorError) -> str:
    """The error for the run's row, cut: what happened first, then where, then the rest. A search
    has an address of two thousand letters."""
    if isinstance(error, FetchFailedError):
        result = error.result
        status = f" (HTTP {result.status})" if result.status else ""
        where = result.url.partition("?")[0]
        return f"{result.outcome.value}{status} for {where}: {result.reason}"[:LIST_ERROR_LENGTH]
    return str(error)[:LIST_ERROR_LENGTH]


def _check_dates(refs: Sequence[DocRef], skipped: Mapping[tuple[str, str], int]) -> None:
    """A few answers lack the date for a time. Many at once mean that CELLAR's search is not
    well or names the date otherwise, and skipping them would lose acts in silence."""
    undated = sum(count for (reason, _), count in skipped.items() if reason == NO_START_DATE)
    dated = {ref.native_id for ref in refs if ref.hints["class"] != ACT_CONSOLIDATED}
    acts = undated + len(dated)
    if undated > UNDATED_ACTS and undated > UNDATED_SHARE * acts:
        msg = (
            f"{undated} of {acts} acts have no date to start from: CELLAR's answers are "
            "incomplete, or it names the date otherwise"
        )
        raise CollectorError(msg)


def _expression_id(cellar_id: str, language: str) -> str:
    """The native id of a work's document in one language."""
    return f"{cellar_id}.{language}"


def _body(fetched: Fetched, what: str) -> bytes:
    """The bytes of a successful signal fetch, or CollectorError naming the signal."""
    if fetched.ok and fetched.body is not None:
        return fetched.body
    result = fetched.result
    msg = (
        f"the {what} request failed: {result.outcome.value} "
        f"({result.reason or result.status}) for {result.url}"
    )
    raise CollectorError(msg)
