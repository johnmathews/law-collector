"""`lawc reparse <source> --run N`: re-parse a past run's parse failures from storage (W38).

A parser fix leaves the documents a run failed to parse unpublished, and a rerun would
ask the source again for every document of the window. A re-parse asks nothing: it
replays run N's discovery against the responses already stored, keeps run N's parse
failures, pairs each with its stored raw file and parses it with today's parser. It is a
new `backfill` run through `run_pipeline` with run N's route and window, so it is
staged, judged by the usual rules and published only if publishable.

- **No request leaves.** `StoredResponses` is the run's HTTP transport: a GET is answered
  with the body stored for that exact URL (`fetch_state` -> `raw_snapshot` -> the blob
  store); any other request, or a URL with no stored body, raises `NotStoredError` at
  once. It has no network code. A stored body newer than run N's finish is still used,
  and counted and named in `stats["reparse"]["discovery_newer_than_run"]`.
- **Nothing about the source changes.** The run writes no `fetch_state` (`NoFetchState`),
  stores no blob and no `raw_snapshot` row (`ReadOnlyBlobStore`), and counts its fetches
  in a private registry, so `lawc_fetch_*` on `/metrics` never shows them as requests to
  the source. Pacing runs on a `VirtualClock`: there is no source to be polite to, so
  the replay takes seconds, not the host's pace.
- **Only run N's parse failures** (`ReparsePlan.wanted`). When `stats.failed_snapshots`
  names every one, exactly those expressions (`selection` `recorded`). Otherwise (a run
  from before W38, or past the cap) by elimination (`key`): every reference except
  those run N staged, those published by run N (`expression.run_id` is N) or with a
  file first stored during run N (what run N staged, even once the retention has
  deleted its rows), and those its `failed_documents` names at another stage. An
  expression the source already has is taken only as a new version, when its file
  differs from the published one and is newer than it. Left: a reference run N staged
  with bytes first stored before it, whose rows are gone and whose expression a later
  run has since re-tagged, goes through the published check, where another
  unreferenced file with its key stored during run N would be taken as a new version
  and could publish that file's text.
- **Pairing.** By the hash run N recorded for the expression, else by the collector's
  pairing key (`PairsStoredSnapshots`) over the stored files no published expression,
  and no staged item of a publishable or running run, refers to, stored no later than
  run N's finish. No file, or more than one, or a reference naming several acts, is a
  `snapshot_missing` or `snapshot_ambiguous` failure, counted and named, never skipped.
  A storage error while reading the files for their keys fails the run
  (`ReparseStorageError`).
- **Nothing recorded is dropped.** A parse failure run N recorded a raw file for that the
  replay neither takes nor finds published (its stored discovery response changed
  since run N, or today's collector leaves it out) is a `not_rediscovered` failure,
  counted and named, and a fetch failure to the health rules (`ReparsePlan.lost`).

Refused before anything is written (`ReparseRefusedError`): an unknown run, a run of
another source, a run that has not finished or did not succeed, one without a window
(not a backfill), one without parse failures, a re-parse itself, and a run selected
by elimination that did not publish and has lost staged rows to the retention (its
good documents were never published, so the re-parse could not tell them from its
failures). The source's run
lock is taken as any run takes it: a re-parse fails with `SourceBusyError` while another
run of the source goes.
"""

import asyncio
import logging
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field, fields, replace
from datetime import UTC, date, datetime
from typing import Any, Protocol, runtime_checkable

import httpx2
from prometheus_client import CollectorRegistry
from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lawc.blobstore import BlobNotFoundError, BlobStore, BlobStoreError, StoredBlob, sha256_hex
from lawc.collectors.base import (
    BaseCollector,
    CollectorError,
    DocRef,
    DocRefKind,
    NoFetchState,
    NormalizedDocument,
    RawSnapshot,
    Route,
    SourceHttp,
    UnknownRouteError,
)
from lawc.collectors.registry import RegisteredSource
from lawc.db.models import Expression, FetchState, Run, RunKind, RunStatus, RunVerdict, Source, Work
from lawc.db.models import RawSnapshot as RawSnapshotRow
from lawc.db.models.staging import StagedItem, StagedItemKind
from lawc.fetch.metrics import FetchMetrics
from lawc.pipeline.publish import PublishOutcome
from lawc.pipeline.service import PipelineOutcome, run_pipeline
from lawc.pipeline.verdicts import VerdictProvider
from lawc.runs.service import (
    MAX_FAILED_SNAPSHOTS,
    PARSE_STAGES,
    DocumentUnavailableError,
    RunEnvironment,
    RunOutcome,
)

log = logging.getLogger("lawc.runs.reparse")

REPARSE_OF = "reparse_of"
"""The `run.stats` key naming the run a re-parse re-parsed."""
MAX_NAMED = 1000
"""URLs and documents a re-parse names in its stats, at most, per list."""
SNAPSHOT_MISSING, SNAPSHOT_AMBIGUOUS = "snapshot_missing", "snapshot_ambiguous"
NOT_REDISCOVERED = "not_rediscovered"
"""The failure stage of a parse failure run N recorded that the replay did not list."""


class ReparseRefusedError(ValueError):
    """The run cannot be re-parsed; the message says why. Nothing was written."""


class NotStoredError(Exception):
    """A request the stored responses cannot answer: refused, never sent."""


class ReparseStorageError(Exception):
    """The blob store failed while the re-parse read the stored files for their pairing
    keys (not a missing file: an error). The run fails, rather than every document
    coming out `snapshot_missing`."""


@runtime_checkable
class PairsStoredSnapshots(Protocol):
    """Optional: a collector that can pair a stored raw file with its reference by a key
    both carry, for a re-parse of failures its run did not record by hash (eu_cellar:
    the Official Journal reference). All pure.

    `stored_snapshot_media_type` is the media type (without parameters) of the files
    worth reading for a key; `ref_snapshot_ambiguity` says why a reference has no key
    when it names several acts (the re-parse then counts it `snapshot_ambiguous`, not
    missing); `stored_snapshot_ref` returns the reference as a fetch of that file would
    have left it (its format hint, say).
    """

    stored_snapshot_media_type: str

    def stored_snapshot_key(self, body: bytes) -> str | None: ...

    def ref_snapshot_key(self, ref: DocRef) -> str | None: ...

    def ref_snapshot_ambiguity(self, ref: DocRef) -> str | None:
        """Why the reference has no single key (it names several acts), or None."""
        ...

    def stored_snapshot_ref(self, ref: DocRef, body: bytes) -> DocRef: ...


class VirtualClock:
    """Time that moves only when something sleeps on it, and keeps nothing else: the
    fetch layer's pacing and backoff then cost no real time. For a re-parse only, whose
    requests never leave the process; real runs keep the real clock."""

    __slots__ = ("now",)

    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += max(0.0, seconds)
        await asyncio.sleep(0)  # still yield, as a real sleep would


# --- run N ----------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class PastRun:
    """What a re-parse reads from run N's row."""

    id: int
    source_id: int
    started_at: datetime
    finished_at: datetime
    route: str | None
    window: tuple[date, date]
    parse_failures: int
    recorded: dict[str, frozenset[str]]
    """expression_native_id -> the raw_sha256 run N recorded for its parse failure."""
    complete: bool
    """`stats.failed_snapshots` names every parse failure of run N, so the re-parse takes
    exactly those expressions; otherwise it selects by elimination and pairs by key."""
    other_failures: frozenset[str]
    """Expression ids `stats.failed_documents` names at a stage other than parsing."""
    named: dict[str, tuple[str, str | None]]
    """expression_native_id -> (native_id, url), for the parse failures
    `stats.failed_documents` names (the first 50)."""


def _complete(stats: dict[str, Any], parse_failures: int) -> bool:
    """Whether `failed_snapshots` names every parse failure: one well-formed entry each,
    under the cap (at the cap, some may have been left out)."""
    snapshots = stats.get("failed_snapshots")
    return (
        isinstance(snapshots, list)
        and len(snapshots) == parse_failures
        and len(snapshots) < MAX_FAILED_SNAPSHOTS
        and all(
            isinstance(item, list)
            and len(item) == 2
            and isinstance(item[0], str)
            and isinstance(item[1], str)
            for item in snapshots
        )
    )


def _other_failures(stats: dict[str, Any]) -> frozenset[str]:
    return frozenset(
        item["expression_native_id"]
        for item in stats.get("failed_documents") or ()
        if isinstance(item, dict)
        and item.get("stage") not in PARSE_STAGES
        and isinstance(item.get("expression_native_id"), str)
    )


def _recorded(stats: dict[str, Any]) -> dict[str, frozenset[str]]:
    pairs: list[tuple[Any, Any]] = []
    for item in stats.get("failed_snapshots") or ():
        if isinstance(item, list) and len(item) == 2:
            pairs.append((item[0], item[1]))
    for item in stats.get("failed_documents") or ():
        if isinstance(item, dict) and item.get("stage") in PARSE_STAGES:
            pairs.append((item.get("expression_native_id"), item.get("raw_sha256")))
    recorded: dict[str, set[str]] = {}
    for expression, sha in pairs:
        if isinstance(expression, str) and isinstance(sha, str):
            recorded.setdefault(expression, set()).add(sha)
    return {expression: frozenset(shas) for expression, shas in recorded.items()}


def _named(stats: dict[str, Any]) -> dict[str, tuple[str, str | None]]:
    named: dict[str, tuple[str, str | None]] = {}
    for item in stats.get("failed_documents") or ():
        if not (isinstance(item, dict) and item.get("stage") in PARSE_STAGES):
            continue
        expression, native_id, url = (
            item.get("expression_native_id"),
            item.get("native_id"),
            item.get("url"),
        )
        if isinstance(expression, str) and isinstance(native_id, str) and native_id:
            named.setdefault(expression, (native_id, url if isinstance(url, str) else None))
    return named


def _backfill_route(source: RegisteredSource, run_id: int, name: object) -> str | None:
    """The route run N's backfill went through, as `run_pipeline` takes it.

    A backfill started without `--route` records the source's primary route, which may
    not backfill: it went through the collector's own default backfill route, so None.
    (An explicit route that cannot backfill is refused before a run starts.)
    """
    if not isinstance(name, str):
        return None
    try:
        route = source.create().route(name)
    except UnknownRouteError as error:
        msg = f"run {run_id}'s route {name!r} is not a route of {source.key} any more"
        raise ReparseRefusedError(msg) from error
    return route.name if route.backfill else None


async def load_past_run(env: RunEnvironment, source: RegisteredSource, run_id: int) -> PastRun:
    """Run N as a re-parse needs it; ReparseRefusedError when it cannot be re-parsed."""
    async with env.session_factory() as session:
        row = (
            await session.execute(
                select(Run, Source.key)
                .join(Source, Source.id == Run.source_id)
                .where(Run.id == run_id)
            )
        ).one_or_none()
    if row is None:
        msg = f"there is no run {run_id}"
        raise ReparseRefusedError(msg)
    run, key = row
    stats: dict[str, Any] = run.stats or {}
    if key != source.key:
        msg = f"run {run_id} is a run of {key}, not of {source.key}"
        raise ReparseRefusedError(msg)
    if run.finished_at is None:
        msg = f"run {run_id} has not finished; re-parse it once it has"
        raise ReparseRefusedError(msg)
    if run.status is not RunStatus.SUCCEEDED:
        msg = (
            f"run {run_id} did not succeed ({run.status.value}): its discovery did not "
            "finish, so it cannot be replayed"
        )
        raise ReparseRefusedError(msg)
    if stats.get(REPARSE_OF) is not None:
        msg = (
            f"run {run_id} is itself a re-parse of run {stats[REPARSE_OF]}; "
            f"re-parse run {stats[REPARSE_OF]} instead"
        )
        raise ReparseRefusedError(msg)
    window = stats.get("window")
    if not (isinstance(window, list) and len(window) == 2):
        msg = (
            f"run {run_id} has no window: only a backfill's discovery can be replayed "
            "from storage (a daily run's depends on the day it ran)"
        )
        raise ReparseRefusedError(msg)
    failures = stats.get("failures") or {}
    parse_failures = sum(int(failures.get(stage, 0)) for stage in PARSE_STAGES)
    if parse_failures == 0:
        msg = f"run {run_id} has no parse failures: nothing to re-parse"
        raise ReparseRefusedError(msg)
    complete = _complete(stats, parse_failures)
    if not complete and run.verdict is not RunVerdict.PUBLISHABLE:
        # By elimination, run N's good documents are skipped by their staged rows only:
        # they were never published. Once the retention has deleted some, they would be
        # re-parsed and published as if they were failures.
        async with env.session_factory() as session:
            staged = await session.scalar(
                select(func.count())
                .select_from(StagedItem)
                .where(StagedItem.run_id == run.id, StagedItem.kind == StagedItemKind.DOCUMENT)
            )
        if (staged or 0) < run.parsed_count:
            verdict = run.verdict.value if run.verdict is not None else "no verdict"
            msg = (
                f"run {run_id} ({verdict}) kept {staged or 0} of its {run.parsed_count} "
                "staged documents: the staging retention has deleted the rest, and without "
                "them a re-parse by elimination cannot tell its good documents from its "
                "failures. Collect its window again instead"
            )
            raise ReparseRefusedError(msg)
    return PastRun(
        id=run.id,
        source_id=run.source_id,
        started_at=run.started_at,
        finished_at=run.finished_at,
        route=_backfill_route(source, run_id, stats.get("route")),
        window=(date.fromisoformat(window[0]), date.fromisoformat(window[1])),
        parse_failures=parse_failures,
        recorded=_recorded(stats),
        complete=complete,
        other_failures=_other_failures(stats),
        named=_named(stats),
    )


# --- storage as the network -------------------------------------------------------- #


class StoredResponses(httpx2.AsyncBaseTransport):
    """An HTTP transport that answers a GET with the body stored for its exact URL.

    The stored body is `fetch_state(source, url).raw_sha256`'s blob, with its
    `raw_snapshot` media type. Any other method, a URL without a stored body, or a blob
    missing from the store raises NotStoredError: nothing is ever sent anywhere. A body
    stored, or a URL fetched, after `not_after` (run N's finish) is still served, and
    counted in `newer` (the first `MAX_NAMED` URLs named in `newer_urls`).
    """

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        source_id: int,
        blobstore: BlobStore,
        not_after: datetime,
    ) -> None:
        self._sessions = session_factory
        self._source_id = source_id
        self._store = blobstore
        self._not_after = not_after
        self.served = 0
        self.newer = 0
        self.newer_urls: list[str] = []

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        url = str(request.url)
        if request.method != "GET":
            msg = f"a re-parse sends no requests; refusing {request.method} {url}"
            raise NotStoredError(msg)
        async with self._sessions() as session:
            row = (
                await session.execute(
                    select(
                        RawSnapshotRow.sha256,
                        FetchState.last_fetched_at,
                        RawSnapshotRow.media_type,
                        RawSnapshotRow.created_at,
                    )
                    .join(RawSnapshotRow, RawSnapshotRow.sha256 == FetchState.raw_sha256)
                    .where(FetchState.source_id == self._source_id, FetchState.url == url)
                )
            ).one_or_none()
        if row is None:
            msg = f"no stored response for {url}; a re-parse sends no requests"
            raise NotStoredError(msg)
        sha256, fetched_at, media_type, created_at = row
        try:
            body = await self._store.get(sha256)
        except BlobNotFoundError as error:
            msg = f"the stored response for {url} ({sha256}) is not in the blob store"
            raise NotStoredError(msg) from error
        if fetched_at > self._not_after or created_at > self._not_after:
            self.newer += 1
            if len(self.newer_urls) < MAX_NAMED:
                self.newer_urls.append(url)
        self.served += 1
        headers = {"Content-Type": media_type} if media_type else {}
        return httpx2.Response(200, content=body, headers=headers, request=request)


class ReadOnlyBlobStore:
    """A blob store that reads and never writes: `put` of bytes already stored returns
    them (`created` false, as a repeated write would); of new bytes it raises."""

    def __init__(self, inner: BlobStore) -> None:
        self._inner = inner

    def key_for(self, sha256: str) -> str:
        return self._inner.key_for(sha256)

    async def put(self, data: bytes, *, content_type: str | None = None) -> StoredBlob:
        stored = await self._inner.head(sha256_hex(data))
        if stored is None:
            msg = "a re-parse stores nothing: refusing bytes that are not stored already"
            raise BlobStoreError(msg)
        return stored

    async def head(self, sha256: str) -> StoredBlob | None:
        return await self._inner.head(sha256)

    async def get(self, sha256: str) -> bytes:
        return await self._inner.get(sha256)


# --- the failures, from storage ------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class _Stored:
    sha256: str
    blob_key: str
    media_type: str | None
    created_at: datetime


@dataclass
class ReparsePlan:
    """What a re-parse knows and counts, shared by every collector the run creates.

    `prepare` reads, once, what the selection needs; `wanted` decides for each
    discovered reference whether it is one of run N's parse failures; `lost` names, once
    discovery is done, the recorded failures it did not list; `snapshot` pairs a
    reference with its stored file.
    """

    env: RunEnvironment
    past: PastRun
    transport: StoredResponses
    by_recorded_hash: int = 0
    by_key: int = 0
    missing: int = 0
    ambiguous: int = 0
    new_versions: int = 0
    already_published: int = 0
    skipped_not_failed: int = 0
    skipped_staged_by_run: int = 0
    skipped_published_by_run: int = 0
    skipped_other_failures: int = 0
    withdrawals_skipped: int = 0
    candidates: int | None = None
    keyless_candidates: int = 0
    not_rediscovered: int = 0
    not_rediscovered_named: list[str] = field(default_factory=list)
    unpaired: list[dict[str, str | None]] = field(default_factory=list)
    _accounted: set[str] = field(default_factory=set)
    _lost: set[tuple[str, str, str | None, str | None, str | None]] = field(default_factory=set)
    _published: dict[str, set[str]] = field(default_factory=dict)
    _staged: set[str] = field(default_factory=set)
    _published_by_run: set[str] = field(default_factory=set)
    _published_at: dict[str, datetime] = field(default_factory=dict)
    _pairs: PairsStoredSnapshots | None = None
    _index: dict[str, list[_Stored]] | None = None

    @property
    def selection(self) -> str:
        """`recorded`: run N named every parse failure; `key`: by elimination."""
        return "recorded" if self.past.complete else "key"

    async def prepare(self, inner: BaseCollector) -> None:
        """Read the source's published expressions and, when selecting by elimination,
        the expressions run N staged, those published with a file stored during run N,
        and the key index (which may raise ReparseStorageError, failing the run)."""
        self._pairs = inner if isinstance(inner, PairsStoredSnapshots) else None
        by_elimination = not self.past.complete
        async with self.env.session_factory() as session:
            rows = await session.execute(
                select(
                    Expression.native_id,
                    Expression.raw_sha256,
                    Expression.run_id,
                    RawSnapshotRow.created_at,
                )
                .join(Work, Work.id == Expression.work_id)
                .join(RawSnapshotRow, RawSnapshotRow.sha256 == Expression.raw_sha256)
                .where(Work.source_id == self.past.source_id, Expression.native_id.is_not(None))
            )
            for native_id, sha256, run_id, stored_at in rows:
                if native_id is None:
                    continue
                self._published.setdefault(native_id, set()).add(sha256)
                if not by_elimination:
                    continue
                if run_id == self.past.id or (
                    self.past.started_at <= stored_at <= self.past.finished_at
                ):
                    self._published_by_run.add(native_id)
                latest = self._published_at.get(native_id)
                if latest is None or stored_at > latest:
                    self._published_at[native_id] = stored_at
            if not self.past.complete:
                staged = await session.scalars(
                    select(StagedItem.expression_native_id).where(
                        StagedItem.run_id == self.past.id,
                        StagedItem.kind == StagedItemKind.DOCUMENT,
                        StagedItem.expression_native_id.is_not(None),
                    )
                )
                self._staged = {value for value in staged if value is not None}
        if not self.past.complete and self._pairs is not None:
            await self._key_index(self._pairs)

    def wanted(self, ref: DocRef) -> bool:
        """Whether a discovered reference is one of run N's parse failures still to do.

        With a complete `failed_snapshots`, exactly its expressions. Otherwise every
        expression run N recorded a parse failure for, and every other reference except
        those run N staged (while their rows last), those published by run N or with a
        file first stored during run N, and those it names as failed at another stage.
        Either signal means run N had the document: it staged it (its rows may be gone,
        deleted by the retention), or a later run published the same bytes. Either way
        there is nothing to re-parse, and pairing such a reference by key could take
        another file with its key for a new version. A file paired by key is a new
        version only if it is newer than every published file of the expression.
        Either way, an expression the source has published already is taken only as a
        new version: when the file run N recorded for it, or else the one its key pairs
        with (stored during run N), is not the published one. A recorded expression
        taken, or found published, is accounted for; `lost` names the rest.
        """
        if ref.kind is DocRefKind.WITHDRAWN:
            self.withdrawals_skipped += 1
            return False
        expression = ref.expression_native_id
        recorded = self.past.recorded.get(expression or "")
        if self.past.complete:
            if not recorded:
                self.skipped_not_failed += 1
                return False
        elif not recorded and expression is not None and expression in self._staged:
            self.skipped_staged_by_run += 1
            return False
        elif not recorded and expression is not None and expression in self._published_by_run:
            self.skipped_published_by_run += 1
            return False
        elif not recorded and expression is not None and expression in self.past.other_failures:
            self.skipped_other_failures += 1
            return False
        if recorded and expression is not None:
            self._accounted.add(expression)
        published = self._published.get(expression) if expression is not None else None
        if published is None:
            return True
        if recorded:
            new = not recorded <= published
        else:
            stored = self._keyed(ref)
            latest = self._published_at.get(expression) if expression is not None else None
            new = (
                stored is not None
                and stored.sha256 not in published
                and stored.created_at >= self.past.started_at
                and (latest is None or stored.created_at > latest)
            )
        if new:
            self.new_versions += 1
            return True
        self.already_published += 1
        return False

    def lost(self) -> list[DocRef]:
        """The expressions run N recorded a parse failure (and a raw file) for that the
        replayed discovery did not take or find published: its stored discovery response
        changed since run N, or today's collector leaves them out. Each comes back as a
        reference whose fetch fails at `not_rediscovered`, so the run counts and names it
        as it does any failure, and its health counts it as a fetch failure.

        A reference carries the work id and URL run N named, if it named the failure in
        `failed_documents`; else the expression id and no URL (it never reaches the
        fetch layer)."""
        refs: list[DocRef] = []
        for expression in sorted(set(self.past.recorded) - self._accounted):
            native_id, url = self.past.named.get(expression, (expression, None))
            ref = DocRef.model_construct(
                native_id=native_id, url=url, expression_native_id=expression
            )
            self._lost.add(ref.dedup_key)
            self._accounted.add(expression)  # once: a second call names nothing again
            self.not_rediscovered += 1
            if len(self.not_rediscovered_named) < MAX_NAMED:
                self.not_rediscovered_named.append(expression)
            refs.append(ref)
        if refs:
            log.warning(
                "re-parse: %d recorded parse failures were not rediscovered",
                len(refs),
                extra={"run_id": self.past.id},
            )
        return refs

    def _keyed(self, ref: DocRef) -> _Stored | None:
        """The one stored file the reference's key pairs with, if the index has exactly one."""
        if self._pairs is None or self._index is None:
            return None
        key = self._pairs.ref_snapshot_key(ref)
        found = self._index.get(key, []) if key is not None else []
        return found[0] if len(found) == 1 else None

    async def _row(self, sha256: str) -> _Stored | None:
        async with self.env.session_factory() as session:
            row = await session.get(RawSnapshotRow, sha256)
        if row is None:
            return None
        return _Stored(row.sha256, row.blob_key, row.media_type, row.created_at)

    async def _key_index(self, pairs: PairsStoredSnapshots) -> dict[str, list[_Stored]]:
        """The stored files of the collector's media type, stored no later than run N's
        finish, by pairing key. Left out: files a published expression refers to, and
        files staged by a run that published, is still going, or succeeded and waits for
        its verdict (publish pending); a held or quarantined run's (an earlier
        re-parse's, say) stay in, so a retry still pairs them.

        Built once. A missing blob counts as a file without a key; any other storage
        error raises ReparseStorageError."""
        if self._index is not None:
            return self._index
        media = pairs.stored_snapshot_media_type.lower()
        staged_by_live_run = (
            select(StagedItem.id)
            .join(Run, Run.id == StagedItem.run_id)
            .where(
                StagedItem.raw_sha256 == RawSnapshotRow.sha256,
                or_(
                    Run.verdict == RunVerdict.PUBLISHABLE,
                    Run.status == RunStatus.RUNNING,
                    and_(Run.status == RunStatus.SUCCEEDED, Run.verdict.is_(None)),
                ),
            )
        )
        async with self.env.session_factory() as session:
            rows = (
                await session.scalars(
                    select(RawSnapshotRow)
                    .where(
                        RawSnapshotRow.created_at <= self.past.finished_at,
                        RawSnapshotRow.media_type.is_not(None),
                        RawSnapshotRow.media_type.ilike(f"{media}%"),
                        ~exists().where(Expression.raw_sha256 == RawSnapshotRow.sha256),
                        ~exists(staged_by_live_run),
                    )
                    .order_by(RawSnapshotRow.created_at, RawSnapshotRow.sha256)
                )
            ).all()
        index: dict[str, list[_Stored]] = {}
        keyless = 0
        for row in rows:
            if (row.media_type or "").split(";")[0].strip().lower() != media:
                continue
            try:
                body = await self.env.blobstore.get(row.sha256)
            except BlobNotFoundError:
                keyless += 1
                continue
            except Exception as error:
                msg = (
                    f"the key index could not be built: reading stored file {row.sha256} "
                    f"failed ({type(error).__name__}: {error})"
                )
                raise ReparseStorageError(msg) from error
            key = pairs.stored_snapshot_key(body)
            if key is None:
                keyless += 1
                continue
            index.setdefault(key, []).append(
                _Stored(row.sha256, row.blob_key, row.media_type, row.created_at)
            )
        self.candidates = sum(len(files) for files in index.values()) + keyless
        self.keyless_candidates = keyless
        self._index = index
        log.info(
            "re-parse: %d stored files by key, %d without one",
            self.candidates - keyless,
            keyless,
            extra={"run_id": self.past.id},
        )
        return index

    def _unavailable(self, ref: DocRef, stage: str, reason: str) -> DocumentUnavailableError:
        if stage == SNAPSHOT_MISSING:
            self.missing += 1
        else:
            self.ambiguous += 1
        if len(self.unpaired) < MAX_NAMED:
            self.unpaired.append(
                {
                    "native_id": ref.native_id,
                    "expression_native_id": ref.expression_native_id,
                    "stage": stage,
                }
            )
        return DocumentUnavailableError(stage, reason)

    async def snapshot(self, inner: BaseCollector, ref: DocRef) -> RawSnapshot:
        """The stored raw snapshot of `ref`, or DocumentUnavailableError naming why not."""
        if ref.dedup_key in self._lost:
            expression = ref.expression_native_id or ""
            shas = ", ".join(sorted(self.past.recorded.get(expression, ())))
            reason = (
                f"run {self.past.id} failed to parse it (raw file {shas}), but the replayed "
                f"discovery did not list it: the stored discovery response changed since run "
                f"{self.past.id}, or today's collector leaves it out"
            )
            raise DocumentUnavailableError(NOT_REDISCOVERED, reason)
        pairs = inner if isinstance(inner, PairsStoredSnapshots) else None
        recorded = self.past.recorded.get(ref.expression_native_id or "")
        stored: _Stored | None
        if recorded:
            if len(recorded) > 1:
                shas = ", ".join(sorted(recorded))
                reason = f"run {self.past.id} recorded {len(recorded)} raw files for it: {shas}"
                raise self._unavailable(ref, SNAPSHOT_AMBIGUOUS, reason)
            [sha256] = recorded
            stored = await self._row(sha256)
            how = "by_recorded_hash"
            if stored is None:
                reason = f"run {self.past.id} recorded raw file {sha256}, which is not stored"
                raise self._unavailable(ref, SNAPSHOT_MISSING, reason)
        elif pairs is not None:
            if (ambiguity := pairs.ref_snapshot_ambiguity(ref)) is not None:
                reason = f"no raw file recorded for it, and the reference is ambiguous: {ambiguity}"
                raise self._unavailable(ref, SNAPSHOT_AMBIGUOUS, reason)
            key = pairs.ref_snapshot_key(ref)
            if key is None:
                reason = "no raw file recorded for it, and the reference gives no pairing key"
                raise self._unavailable(ref, SNAPSHOT_MISSING, reason)
            found = (await self._key_index(pairs)).get(key, [])
            if not found:
                reason = f"no stored raw file has its key {key}"
                raise self._unavailable(ref, SNAPSHOT_MISSING, reason)
            if len(found) > 1:
                shas = ", ".join(item.sha256 for item in found)
                reason = f"{len(found)} stored raw files have its key {key}: {shas}"
                raise self._unavailable(ref, SNAPSHOT_AMBIGUOUS, reason)
            [stored] = found
            how = "by_key"
        else:
            reason = (
                f"run {self.past.id} recorded no raw file for it, and {inner.config.key} "
                "has no pairing key"
            )
            raise self._unavailable(ref, SNAPSHOT_MISSING, reason)
        try:
            body = await self.env.blobstore.get(stored.sha256)
        except BlobNotFoundError:
            reason = f"raw file {stored.sha256} is not in the blob store"
            raise self._unavailable(ref, SNAPSHOT_MISSING, reason) from None
        if how == "by_key":
            self.by_key += 1
        else:
            self.by_recorded_hash += 1
        retrieved_at = stored.created_at
        if retrieved_at.tzinfo is None:  # pragma: no cover - the column has a timezone
            retrieved_at = retrieved_at.replace(tzinfo=UTC)
        return RawSnapshot.from_bytes(
            pairs.stored_snapshot_ref(ref, body) if pairs is not None else ref,
            body,
            source_url=ref.url or "",
            retrieved_at=retrieved_at,
            media_type=stored.media_type,
            blob_key=stored.blob_key,
        )

    def stats(self) -> dict[str, Any]:
        """The keys a re-parse adds to its run's `stats`."""
        return {
            REPARSE_OF: self.past.id,
            "reparse": {
                "of_run": self.past.id,
                "selection": self.selection,
                "by_recorded_hash": self.by_recorded_hash,
                "by_key": self.by_key,
                "missing": self.missing,
                "ambiguous": self.ambiguous,
                "unpaired": self.unpaired,
                "new_versions": self.new_versions,
                "already_published": self.already_published,
                "skipped_not_failed": self.skipped_not_failed,
                "skipped_staged_by_run": self.skipped_staged_by_run,
                "skipped_published_by_run": self.skipped_published_by_run,
                "skipped_other_failures": self.skipped_other_failures,
                "withdrawals_skipped": self.withdrawals_skipped,
                "candidates": self.candidates,
                "keyless_candidates": self.keyless_candidates,
                "not_rediscovered": {
                    "count": self.not_rediscovered,
                    "expressions": self.not_rediscovered_named,
                },
                "discovery_served": self.transport.served,
                "discovery_newer_than_run": {
                    "count": self.transport.newer,
                    "urls": self.transport.newer_urls,
                },
            },
        }


@dataclass(frozen=True, slots=True)
class ReparseOutcome:
    """The re-parse run as the pipeline left it, plus what `stats` adds about the re-parse."""

    pipeline: PipelineOutcome
    reparse: dict[str, Any]

    @property
    def run(self) -> RunOutcome:
        return self.pipeline.run

    @property
    def publish(self) -> PublishOutcome:
        return self.pipeline.publish

    def summary(self) -> dict[str, Any]:
        """The pipeline's summary plus `reparse_of` and `reparse`, as JSON values."""
        return {**self.pipeline.summary(), **self.reparse}


class StoredDocuments(BaseCollector):
    """The source's collector, re-parsing from storage: its backfill yields only run N's
    parse failures still to do (`ReparsePlan.wanted`), then those it did not rediscover
    (`ReparsePlan.lost`); its fetch reads the stored file, its parse is the real one."""

    def __init__(self, inner: BaseCollector, plan: ReparsePlan) -> None:
        super().__init__(inner.config, inner.http)
        self.inner = inner
        self.plan = plan

    def routes(self) -> Sequence[Route]:
        return self.inner.routes()

    def discover(self, since: datetime, *, route: str | None = None) -> AsyncIterator[DocRef]:
        msg = "a re-parse replays a backfill's discovery only"
        raise CollectorError(msg)

    async def backfill(
        self, start: date, end: date, *, route: str | None = None
    ) -> AsyncIterator[DocRef]:
        await self.plan.prepare(self.inner)
        async for ref in self.inner.backfill(start, end, route=route):
            if self.plan.wanted(ref):
                yield ref
        for ref in self.plan.lost():
            yield ref

    async def fetch(self, ref: DocRef) -> RawSnapshot:
        return await self.plan.snapshot(self.inner, ref)

    def parse(self, raw: RawSnapshot) -> NormalizedDocument:
        return self.inner.parse(raw)

    def declared_schema_version(self, raw: RawSnapshot) -> str | None:
        return self.inner.declared_schema_version(raw)


@dataclass(frozen=True, slots=True)
class _ReparseSource(RegisteredSource):
    plan: ReparsePlan = field(compare=False)

    def create(self, http: SourceHttp | None = None) -> BaseCollector:
        return StoredDocuments(RegisteredSource.create(self, http), self.plan)


# --- the command -------------------------------------------------------------------- #


async def reparse_run(
    env: RunEnvironment,
    source: RegisteredSource,
    run_id: int,
    *,
    verdicts: VerdictProvider | None = None,
) -> ReparseOutcome:
    """Re-parse run `run_id`'s parse failures from storage as a new run of `source`.

    Raises ReparseRefusedError before anything is written when the run cannot be
    re-parsed, and what `run_pipeline` raises (SourceBusyError while another run of the
    source holds its lock). `verdicts` is `run_pipeline`'s (default: the health rules).
    """
    past = await load_past_run(env, source, run_id)
    transport = StoredResponses(
        env.session_factory, past.source_id, env.blobstore, past.finished_at
    )
    plan = ReparsePlan(env=env, past=past, transport=transport)
    replay = replace(
        env,
        blobstore=ReadOnlyBlobStore(env.blobstore),
        transport=transport,
        clock=VirtualClock(),  # no source to pace for
        fetch_state_store=NoFetchState(),
        fetch_metrics=FetchMetrics(CollectorRegistry()),  # never on /metrics
        extra_stats=plan.stats,
    )
    wrapped = _ReparseSource(
        **{item.name: getattr(source, item.name) for item in fields(source)}, plan=plan
    )
    log.info(
        "re-parsing run %d of %s from storage",
        past.id,
        source.key,
        extra={"source": source.key, "run_id": past.id, "route": past.route},
    )
    outcome = await run_pipeline(
        replay,
        wrapped,
        kind=RunKind.BACKFILL,
        window=past.window,
        route=past.route,
        verdicts=verdicts,
    )
    return ReparseOutcome(pipeline=outcome, reparse=plan.stats())


__all__ = [
    "MAX_NAMED",
    "NOT_REDISCOVERED",
    "REPARSE_OF",
    "SNAPSHOT_AMBIGUOUS",
    "SNAPSHOT_MISSING",
    "NotStoredError",
    "PairsStoredSnapshots",
    "PastRun",
    "ReadOnlyBlobStore",
    "ReparseOutcome",
    "ReparsePlan",
    "ReparseRefusedError",
    "ReparseStorageError",
    "StoredDocuments",
    "StoredResponses",
    "VirtualClock",
    "load_past_run",
    "reparse_run",
]
