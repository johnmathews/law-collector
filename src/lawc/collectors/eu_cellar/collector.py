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

Routes: `feed` (both signals, the primary) and `sparql` (the sweep only; also the
backfill route, F12). Both need SPARQL for the metadata. Every request goes to
publications.europa.eu; no policy exists for EUR-Lex.
"""

import logging
from collections import Counter
from collections.abc import AsyncIterator, Iterable, Sequence
from datetime import UTC, date, datetime, time, timedelta
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from prometheus_client import Counter as PrometheusCounter
from pydantic import JsonValue

from lawc.collectors.base import (
    BaseCollector,
    CollectorError,
    DocRef,
    Fetched,
    FetchFailedError,
    NormalizedDocument,
    RawSnapshot,
    Route,
)
from lawc.collectors.eu_cellar.classify import (
    DELETE_NOTIFICATION,
    LANGUAGES,
    NO_BASE_ACT,
    NO_METADATA,
    OUT_OF_SCOPE,
    SCOPE_HINTS,
    bucket,
    classify,
    work_native_id,
)
from lawc.collectors.eu_cellar.document import declared_schema, parse_document
from lawc.collectors.eu_cellar.feed import FeedEntry, latest_by_work, parse_feed_page
from lawc.collectors.eu_cellar.sparql import (
    METADATA_ROW_CAP,
    PAGE_SIZE,
    group_metadata,
    metadata_query,
    modified_query,
    parse_select,
    parse_work_list,
)
from lawc.collectors.eu_cellar.sparql import cellar_id as cellar_id_of
from lawc.collectors.metrics import SKIPPED

log = logging.getLogger("lawc.collectors.eu_cellar")

BRUSSELS = ZoneInfo("Europe/Brussels")
HOST = "publications.europa.eu"
FEED, SPARQL = "feed", "sparql"
MAX_FEED_PAGES = 500  # 500,000 notifications: a guard against a paging loop
SWEEP_WARN_PAGES = 100
MAX_SWEEP_PAGES = 2000
METADATA_BATCH = 40
MEDIA_TYPES = {"fmx4": "application/zip;mtype=fmx4", "xhtml": "application/xhtml+xml"}
ATOM = "application/atom+xml"
SPARQL_JSON = "application/sparql-results+json"
_FALLBACK_STATUSES = frozenset({404, 406})

METADATA_HALVINGS = PrometheusCounter(
    "lawc_collector_metadata_batch_halvings",
    "Metadata batches asked for again in two halves because the answer reached the row cap.",
    ["source"],
)


class EuCellarCollector(BaseCollector):
    def routes(self) -> Sequence[Route]:
        return (
            Route(FEED, "ingestion feed plus a SPARQL sweep, SPARQL metadata", hosts=(HOST,)),
            Route(
                SPARQL,
                "SPARQL sweep by last modification only; the backfill route",
                hosts=(HOST,),
                backfill=True,
            ),
        )

    def now(self) -> datetime:
        """The current time, which ends the feed window."""
        return datetime.now(UTC)

    # --- discovery ------------------------------------------------------------------- #

    async def discover(self, since: datetime, *, route: str | None = None) -> AsyncIterator[DocRef]:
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
        refs = await self._references(candidates, chosen, skipped, labels)
        self._count(skipped, chosen)
        for ref in refs:
            yield ref

    async def backfill(
        self, start: date, end: date, *, route: str | None = None
    ) -> AsyncIterator[DocRef]:
        """Every work of the three classes last modified on a day in `[start, end]` (UTC)."""
        chosen = self.route(route or SPARQL)
        if not chosen.backfill:
            msg = f"route {chosen.name} cannot backfill; use {SPARQL}"
            raise ValueError(msg)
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

    def _count(self, skipped: Counter[tuple[str, str]], route: str) -> None:
        for (reason, label), count in sorted(skipped.items()):
            SKIPPED.labels(source=self.config.key, reason=reason, collection=label).inc(count)
        if skipped:
            log.info(
                "skipped %d works: %s",
                sum(skipped.values()),
                ", ".join(
                    f"{label} {reason} {n}" for (reason, label), n in sorted(skipped.items())
                ),
                extra={"source": self.config.key, "route": route},
            )

    async def _references(
        self,
        candidates: dict[str, datetime | None],
        route: str,
        skipped: Counter[tuple[str, str]],
        labels: dict[str, str],
    ) -> list[DocRef]:
        """One reference per (work, language) in scope, in UUID order; skips counted.

        `labels` holds the feed's bucket of each work, for a work SPARQL does not know."""
        ids = sorted(candidates)
        refs: list[DocRef] = []
        for batch_start in range(0, len(ids), METADATA_BATCH):
            batch = ids[batch_start : batch_start + METADATA_BATCH]
            metadata = await self._metadata(batch)
            for cellar_id in batch:
                found = metadata.get(cellar_id)
                if not found:
                    skipped[NO_METADATA, labels.get(cellar_id, "other")] += 1
                    continue
                decision = classify(cellar_id, found)
                if decision.cls is None:
                    skipped[str(decision.skip_reason), decision.bucket] += 1
                    continue
                native_id = work_native_id(decision.cls, cellar_id, found)
                if native_id is None:  # pragma: no cover - classify skips it as no_base_act
                    skipped[NO_BASE_ACT, decision.bucket] += 1
                    continue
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
                            expression_native_id=f"{cellar_id}.{language}",
                            language=language,
                            accept=MEDIA_TYPES[fmt],
                            route=route,
                            source_modified=candidates[cellar_id],
                            hints=hints,
                        )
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
        url = f"{self.config.endpoint('sparql')}?{urlencode({'query': query})}"
        fetched = await self.http.get(url, headers={"Accept": SPARQL_JSON}, conditional=False)
        return parse_select(_body(fetched, "SPARQL"))

    async def _sweep(
        self, start: datetime, end: datetime | None
    ) -> AsyncIterator[tuple[str, datetime | None]]:
        """Works of the three classes last modified in `[start, end)`, page by page.

        Keyset paging: each page asks for the works after the last one of the page before.
        """
        after: str | None = None
        for page in range(1, MAX_SWEEP_PAGES + 1):
            rows = await self._sparql(modified_query(start, end, after=after))
            for item in parse_work_list(rows):
                yield item
            if len(rows) < PAGE_SIZE:
                return
            last = cellar_id_of(rows[-1].get("work", ""))
            if last is None or (after is not None and last <= after):
                msg = (
                    f"the SPARQL sweep from {start} did not move past {after or 'its start'} "
                    f"on page {page} (last work {rows[-1].get('work')!r})"
                )
                raise CollectorError(msg)
            if page == SWEEP_WARN_PAGES:
                log.warning(
                    "the SPARQL sweep from %s holds more than %d pages; paging on",
                    start,
                    SWEEP_WARN_PAGES,
                    extra={"source": self.config.key},
                )
            after = last
        msg = f"the SPARQL sweep from {start} has more than {MAX_SWEEP_PAGES} pages"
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
        """The expression's file through content negotiation; XHTML when Formex is missing."""
        fmt = str(ref.hints.get("format", "fmx4"))
        formats = ref.hints.get("formats")
        listed = [str(f) for f in formats] if isinstance(formats, list) else [fmt]
        code = str(ref.hints.get("language_code", ""))
        try:
            return await self._negotiate(ref, fmt, code)
        except FetchFailedError as error:
            fallback = fmt == "fmx4" and "xhtml" in listed
            if not fallback or error.result.status not in _FALLBACK_STATUSES:
                raise
            log.info(
                "%s %s: no Formex (HTTP %s), fetching XHTML",
                ref.native_id,
                ref.language,
                error.result.status,
                extra={"source": self.config.key},
            )
        return await self._negotiate(ref, "xhtml", code)

    async def _negotiate(self, ref: DocRef, fmt: str, code: str) -> RawSnapshot:
        if ref.url is None:
            msg = f"{ref.native_id} has no url to fetch"
            raise CollectorError(msg)
        headers = {"Accept": MEDIA_TYPES[fmt], "Accept-Language": code.lower()}
        # Never conditional: the URL is the same for every language (docs §5).
        fetched = await self.http.get(ref.url, headers=headers, conditional=False)
        body = fetched.require_body()
        result = fetched.result
        updated = ref.model_copy(
            update={"accept": MEDIA_TYPES[fmt], "hints": {**ref.hints, "format": fmt}}
        )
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

    def parse(self, raw: RawSnapshot) -> NormalizedDocument:
        return parse_document(raw, schema_versions=self.config.schema_versions)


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
