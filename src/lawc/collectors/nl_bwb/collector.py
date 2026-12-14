"""The nl_bwb collector: Dutch consolidated legislation from the Basiswettenbestand.

docs/sources/nl-bwb.md explains the source and every choice here. In short:

- **Signals.** The repository's daily event files and SRU `dcterms.modified` name the
  regulations (BWB-ids) and toestanden that changed (F14: each misses something the
  other reports).
- **Manifests.** For each named regulation, its manifest gives every toestand's dates,
  SHA-512 and deletion flag. Discovery yields the toestanden a signal named or whose
  manifest entry changed since `since`: a deleted one as a withdrawal, the others as
  documents carrying the SHA-512 (checked by the fetch layer) and the manifest's dates in
  `hints`, because the file itself does not state its einddatum.
- **Routes.** `events` (both signals), `sru` (SRU only), `manifests` (event files only),
  and `sru-all` (every SRU record: the backfill, and the slowest full sweep).

`parse` is `toestand.parse_toestand`: pure.
"""

import logging
from collections import OrderedDict
from collections.abc import AsyncIterator, Sequence
from datetime import date, datetime, timedelta
from urllib.parse import urlencode, urlsplit
from zoneinfo import ZoneInfo

from lawc.collectors.base import (
    BaseCollector,
    DocRef,
    DocRefKind,
    Fetched,
    NormalizedDocument,
    RawSnapshot,
    Route,
)
from lawc.collectors.nl_bwb.manifest import (
    OPEN_END,
    Manifest,
    ManifestExpression,
    label_order,
    parse_manifest,
)
from lawc.collectors.nl_bwb.signals import (
    REMOVED,
    SruRecord,
    latest_actions,
    parse_event_file,
    parse_sru_page,
)
from lawc.collectors.nl_bwb.toestand import LANGUAGE, declared_schema, parse_toestand
from lawc.fetch import FetchOutcome

log = logging.getLogger("lawc.collectors.nl_bwb")

AMSTERDAM = ZoneInfo("Europe/Amsterdam")
REPOSITORY_HOST = "repository.officiele-overheidspublicaties.nl"
SRU_HOST = "zoekservice.overheid.nl"
MAX_EVENT_DAYS = 31  # event files read back from today at most; SRU covers older changes
SRU_PAGE_SIZE = 1000
MAX_SRU_PAGES = 1000  # 1,000,000 records: a guard against a paging loop, not a limit
MANIFEST_CACHE = 256  # manifests a backfill keeps, for records of one regulation on two pages
ALL_RECORDS = "cql.allRecords=1"

EVENTS, SRU, MANIFESTS, SRU_ALL = "events", "sru", "manifests", "sru-all"

# Per named toestand: the last event-file action, or None when only SRU named it.
Named = dict[str, str | None]


class NlBwbCollector(BaseCollector):
    def routes(self) -> Sequence[Route]:
        return (
            Route(
                EVENTS,
                "event files and SRU dcterms.modified, then each named regulation's manifest",
                hosts=(REPOSITORY_HOST, SRU_HOST),
            ),
            Route(
                SRU,
                "SRU dcterms.modified only, then manifests: for when the event files break",
                hosts=(SRU_HOST, REPOSITORY_HOST),
            ),
            Route(
                MANIFESTS,
                "event files only, then a sweep of each named regulation's manifest: "
                "for when SRU is down (misses a repeal without a new toestand)",
                hosts=(REPOSITORY_HOST,),
                history_days=MAX_EVENT_DAYS,
            ),
            Route(
                SRU_ALL,
                "every SRU record (cql.allRecords), then manifests: the backfill, and a "
                "full sweep that takes hours",
                hosts=(SRU_HOST, REPOSITORY_HOST),
                backfill=True,
            ),
        )

    def today(self) -> date:
        """Today in Amsterdam, the last event-file day to read."""
        return datetime.now(AMSTERDAM).date()

    # --- discovery ------------------------------------------------------------------ #

    async def discover(self, since: datetime, *, route: str | None = None) -> AsyncIterator[DocRef]:
        chosen = self.route(route).name
        if chosen == SRU_ALL:
            async for ref in self._sweep(chosen, since=since):
                yield ref
            return
        named: dict[str, Named] = {}
        if chosen in (EVENTS, MANIFESTS):
            for (bwb_id, label), action in (await self._event_actions(since)).items():
                named.setdefault(bwb_id, {})[label] = action
        if chosen in (EVENTS, SRU):
            query = f"dcterms.modified>={since.astimezone(AMSTERDAM).date().isoformat()}"
            async for record in self._sru_records(query):
                named.setdefault(record.bwb_id, {}).setdefault(record.label, None)
        for bwb_id, labels in named.items():
            async for ref in self._from_manifest(bwb_id, labels, since, chosen):
                yield ref

    async def backfill(
        self, start: date, end: date, *, route: str | None = None
    ) -> AsyncIterator[DocRef]:
        chosen = self.route(route or SRU_ALL)
        if not chosen.backfill:
            msg = f"route {chosen.name} cannot backfill; use {SRU_ALL}"
            raise ValueError(msg)
        async for ref in self._sweep(chosen.name, window=(start, end)):
            yield ref

    # --- signals -------------------------------------------------------------------- #

    def _repository(self, path: str) -> str:
        return f"{self.config.endpoint('repository').rstrip('/')}/{path}"

    async def _event_actions(self, since: datetime) -> dict[tuple[str, str], str]:
        today = self.today()
        day = max(since.astimezone(AMSTERDAM).date(), today - timedelta(days=MAX_EVENT_DAYS))
        events = []
        while day <= today:
            url = self._repository(f"_events/{day.isoformat()}.xml")
            fetched = await self.http.get(url)
            if _absent(fetched, url):
                log.info("no event file for %s", day, extra={"source": self.config.key})
            else:
                events += parse_event_file(fetched.require_body())
            day += timedelta(days=1)
        return latest_actions(events)

    async def _sru_records(self, query: str) -> AsyncIterator[SruRecord]:
        position: int | None = 1
        pages = 0
        while position is not None and pages < MAX_SRU_PAGES:
            parameters = {
                "x-connection": "BWB",
                "operation": "searchRetrieve",
                "version": "1.2",
                "query": query,
                "maximumRecords": str(SRU_PAGE_SIZE),
                "startRecord": str(position),
            }
            fetched = await self.http.get(
                f"{self.config.endpoint('sru')}?{urlencode(parameters)}", conditional=False
            )
            page = parse_sru_page(fetched.require_body())
            for record in page.records:
                yield record
            pages += 1
            following = page.next_position
            position = following if following is not None and following > position else None

    # --- manifests -------------------------------------------------------------------- #

    async def _manifest(self, bwb_id: str) -> Manifest | None:
        """The regulation's manifest, or None (logged) when the repository has none for it.

        Any other failure (blocked, 5xx, 429, a manifest that does not parse) breaks the
        route: skipping the regulation would let the run publish without it.
        """
        url = self._repository(f"{bwb_id}/manifest.xml")
        fetched = await self.http.get(url)
        if _absent(fetched, url):
            log.warning(
                "skipping %s: the repository has no manifest for it (%s); the next run tries again",
                bwb_id,
                fetched.result.reason or fetched.result.status,
                extra={"source": self.config.key, "native_id": bwb_id, "url": url},
            )
            return None
        return parse_manifest(fetched.require_body())

    async def _from_manifest(
        self, bwb_id: str, named: Named, since: datetime, route: str
    ) -> AsyncIterator[DocRef]:
        """The references for one named regulation, in label order."""
        manifest = await self._manifest(bwb_id)
        listed = {e.label: e for e in manifest.expressions} if manifest is not None else {}
        removed = sorted(
            (label for label, action in named.items() if action == REMOVED and label not in listed),
            key=label_order,
        )
        unknown = [label for label, a in named.items() if a != REMOVED and label not in listed]
        if manifest is not None and unknown:
            log.warning(
                "%s: the manifest does not list %s, which a signal named; skipped",
                bwb_id,
                ", ".join(sorted(unknown, key=label_order)),
                extra={"source": self.config.key, "native_id": bwb_id},
            )
        chosen: list[ManifestExpression | str] = [*removed]
        for expression in listed.values():
            changed = expression.modified is not None and expression.modified >= since
            if expression.label in named or changed:
                chosen.append(expression)
        chosen.sort(key=lambda item: label_order(item if isinstance(item, str) else item.label))
        for item in chosen:
            if isinstance(item, str):
                yield self._withdrawal(
                    bwb_id,
                    item,
                    route,
                    "event file: Verwijderd, and the manifest no longer lists it",
                )
            else:
                yield self._reference(bwb_id, item, route)

    async def _sweep(
        self,
        route: str,
        *,
        window: tuple[date, date] | None = None,
        since: datetime | None = None,
    ) -> AsyncIterator[DocRef]:
        """Every SRU record, kept by validity `window` or by manifest change `since`."""
        cache: OrderedDict[str, Manifest | None] = OrderedDict()
        async for record in self._sru_records(ALL_RECORDS):
            if window is not None and not _overlaps(record, window):
                continue
            if record.bwb_id in cache:
                cache.move_to_end(record.bwb_id)
            else:
                cache[record.bwb_id] = await self._manifest(record.bwb_id)
                if len(cache) > MANIFEST_CACHE:
                    cache.popitem(last=False)
            manifest = cache[record.bwb_id]
            expression = manifest.get(record.label) if manifest is not None else None
            if expression is None:
                if manifest is not None:
                    log.warning(
                        "%s: the manifest does not list %s, which SRU lists; skipped",
                        record.bwb_id,
                        record.label,
                        extra={"source": self.config.key, "native_id": record.bwb_id},
                    )
                continue
            if since is not None and (expression.modified is None or expression.modified < since):
                continue
            yield self._reference(record.bwb_id, expression, route)

    # --- references ------------------------------------------------------------------ #

    def _reference(self, bwb_id: str, expression: ManifestExpression, route: str) -> DocRef:
        if expression.deleted:
            return self._withdrawal(bwb_id, expression.label, route, 'manifest: _deleted="true"')
        label = expression.label
        return DocRef(
            native_id=bwb_id,
            url=self._repository(f"{bwb_id}/{label}/xml/{bwb_id}_{label}.xml"),
            expression_native_id=f"{bwb_id}_{label}",
            language=LANGUAGE,
            route=route,
            sha512=expression.sha512,
            source_modified=expression.modified,
            hints=expression.hints(),
        )

    @staticmethod
    def _withdrawal(bwb_id: str, label: str, route: str, note: str) -> DocRef:
        return DocRef(
            native_id=bwb_id,
            kind=DocRefKind.WITHDRAWN,
            expression_native_id=f"{bwb_id}_{label}",
            route=route,
            note=note,
        )

    # --- parsing ------------------------------------------------------------------------ #

    def declared_schema_version(self, raw: RawSnapshot) -> str | None:
        return declared_schema(raw.body)

    def parse(self, raw: RawSnapshot) -> NormalizedDocument:
        return parse_toestand(raw, schema_versions=self.config.schema_versions)


def _absent(fetched: Fetched, url: str) -> bool:
    """The repository has no such file: a 404 or 410, or a redirect to its root.

    A missing event file (a weekend, or today until it is written) answers 301 to the
    repository root, which answers 204 (recorded 2026-12-14).
    """
    result = fetched.result
    if result.outcome in (FetchOutcome.NOT_FOUND, FetchOutcome.GONE):
        return True
    return result.final_url != url and urlsplit(result.final_url).path in ("", "/")


def _overlaps(record: SruRecord, window: tuple[date, date]) -> bool:
    """Whether the record's validity (inclusive einddatum) overlaps the inclusive window."""
    start, end = window
    if record.valid_from is not None and record.valid_from > end:
        return False
    if record.einddatum is None or record.einddatum == OPEN_END:
        return True
    try:
        return date.fromisoformat(record.einddatum) >= start
    except ValueError:
        return True  # unreadable: keep it, and let the manifest's dates decide in parse
