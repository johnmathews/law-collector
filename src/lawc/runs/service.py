"""`run_source`: one run of one source, from discovery to parsed documents, recorded in `run`.

A run, in order:

1. checks its arguments, upserts the `source` row and takes the source's run lock
   (`lawc.runs.locking`): a second concurrent run of the source fails with
   SourceBusyError. A caller that already holds it (`holding_source`: the pipeline,
   which keeps it until the run is published) passes it as `held`;
2. closes any `running` row the source still has (a process that died mid-run);
3. inserts its `run` row (`status = running`) and commits it, so it is visible at once;
4. discovers (`discover(since)`, or `backfill(start, end)`) through the fetch layer,
   with conditional GETs from `fetch_state`;
5. for each new reference: a withdrawal goes to the sink; a document is fetched (raw
   bytes into the blob store and `raw_snapshot`), its declared schema version noted,
   parsed, and handed to the sink. A failing document is counted and the run goes on.
   A document the fetch layer kept as `unverified` (its declared size and hash both
   disagree: a stale declaration) is not a failure: it is counted in
   `run.stats["unverified"]` and `lawc_fetch_unverified_total`, and its integrity goes
   into `expression.metadata["integrity"]` (`with_integrity`) for the sink;
6. finishes the row in one UPDATE: status, `finished_at`, counts, `schema_versions`,
   `stats` and `error`. `verdict` stays NULL: W10 judges the run. Nothing here writes
   expressions, provisions or change events: W6 does, as a `DocumentSink`.

Every `parse` or `invalid_document` failure keeps `(expression_native_id, raw_sha256)`
in `stats["failed_snapshots"]`, up to `MAX_FAILED_SNAPSHOTS`, so `lawc reparse`
(`lawc.runs.reparse`) can pair it with its stored file by hash later.

`status` says whether the run itself completed: `succeeded` when discovery finished
(even if documents failed), `failed` when discovery broke off or no request may go out any
more (`FetchStoppedError`: the host is closed, asked for too long a pause, or gave no answer
for too long), `cancelled` when the process was stopped. Health is W10's verdict, from the
counts and `stats`.

Schema drift (F15): every file's declared schema version is counted in
`run.schema_versions`. A version that `source.toml` lists in neither `schema_versions` nor
`refused_schema_versions` is recorded in `run.stats["schema_drift"]`, logged as a warning,
counted in the `lawc_run_schema_drift_total` metric, and returned in
`RunOutcome.schema_drift`. It does not stop the run. The health checks (W10) and the healer
(W12) read it from there. A refused version is known, not drift: its file fails `parse`
and counts as a parse failure (`failures`, `failed_snapshots`) and in `schema_versions`.
"""

import asyncio
import logging
import re
from collections import Counter, defaultdict
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Sequence
from contextlib import (
    AbstractAsyncContextManager,
    asynccontextmanager,
    contextmanager,
    nullcontext,
)
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from functools import partial
from typing import Any, Protocol, Self
from urllib.parse import urlsplit

import httpx2
from prometheus_client import Counter as PromCounter
from pydantic import ValidationError
from sqlalchemy import ColumnElement, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import DataError, DBAPIError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from lawc.blobstore import BlobStore, S3BlobStore
from lawc.collectors.base import (
    BaseCollector,
    CollectorError,
    CollectsNamedWorks,
    DocRef,
    DocRefKind,
    FetchFailedError,
    FetchStateStore,
    NormalizedDocument,
    RawSnapshot,
    SourceHttp,
    WebPageError,
    blank_counts,
    with_integrity,
)
from lawc.collectors.marks import UnknownMarkError, read_decided
from lawc.collectors.registry import RegisteredSource
from lawc.collectors.source_config import check_declared
from lawc.config import Settings, get_settings
from lawc.db.missing import MAX_ID_BYTES, Missing
from lawc.db.models import Run, RunKind, RunStatus, RunVerdict, Source
from lawc.db.models.missing import MissingReason
from lawc.db.session import create_engine, create_session_factory
from lawc.fetch import (
    Clock,
    Fetcher,
    FetchOutcome,
    HashMismatchError,
    HostNotAllowedError,
    SystemClock,
)
from lawc.fetch.classify import is_web_page
from lawc.fetch.errors import (
    CallerReplacedError,
    FetchStoppedError,
    HostClosedError,
    NoAnswerError,
    PaceUnavailableError,
    PauseTooLongError,
    PortalKeyError,
)
from lawc.fetch.keys import without_keys
from lawc.fetch.metrics import FetchMetrics
from lawc.fetch.pace import RUN_PATIENCE, SHORT_PATIENCE, MemoryPace, Pace, Patience
from lawc.fetch.result import Integrity
from lawc.fetch.shared import SharedPace
from lawc.fetch.silence import NO_ANSWER, RUN_SILENCE
from lawc.runs.cancel import RunCancelledError
from lawc.runs.copies import COPIES, READ_COPIES, Copying, GaveWayError, start_after_copies
from lawc.runs.failures import (
    BLANK_FIELD,
    PARSE_STAGES,
    READ_STAGES,
    REFUSALS,
    TOO_LARGE,
    UNKNOWN_MARK,
    UNKNOWN_SCHEMA,
    WEB_PAGE,
    made_from,
    storable,
    too_large,
)
from lawc.runs.fetch_state import DbFetchState
from lawc.runs.locking import SourceBusyError, SourceLock, source_lock
from lawc.runs.look_back import LookedBack, first_day, look_back
from lawc.runs.text_check import STATS_KEY as SECOND_READING
from lawc.runs.text_check import TextChecks, second_reader

log = logging.getLogger("lawc.runs")

RUNS = PromCounter("lawc_runs", "Finished collection runs.", ["source", "kind", "status"])
SCHEMA_DRIFT = PromCounter(
    "lawc_run_schema_drift",
    "Documents declaring a schema version that the source's source.toml does not list.",
    ["source", "schema_version"],
)
UNVERIFIED = PromCounter(
    "lawc_fetch_unverified",
    "Documents kept as unverified: the source's declared size and hash both differ from the "
    "file it serves (a stale declaration).",
    ["source"],
)
SHORT = "short"
"""The `run.stats` key of a run that got too little (`lawc.health.known_again`): what it found
is published, and the next run reads its days again."""
STARTS_LATE = "starts_late"
"""The `run.stats` key of a run whose given `since` is later than its start would have been. The
first run of a source that publishes is never late: there is no run to go on from."""
AGAIN_AFTER = "again_after"
"""The `run.stats` key of a daily run made once more: the id of the run that got too little."""
MAX_NAME = 200
"""Characters of a failed document's own name that the run's row keeps."""
MAX_FAILED_DOCUMENTS = 50
MAX_FAILED_REFS = 5
"""As many files as the repair agent gets (`lawc.healer.bundle`)."""
MAX_LISTED = 5_000
"""Ids that a run's row keeps of what it listed, of each of the two kinds (`_Tally.listed`)."""
MAX_FAILED_SNAPSHOTS = 10_000
"""Parse failures whose `(expression_native_id, raw_sha256)` a run keeps for a re-parse."""
NO_SUCH_FILE = frozenset({404, 406, 410})
"""Answers of a portal that works and does not have the file (406: not in this format)."""
PROGRESS_EVERY = 1000
"""Discovered documents between two progress lines of a run."""
ABANDONED = "abandoned: the process running it ended before it finished"


# --- what a run needs and what it returns ------------------------------------------ #


class DocumentUnavailableError(Exception):
    """A collector's `fetch` could not produce the document, for a reason that names its
    own failure stage (`lawc reparse`: `snapshot_missing`, `snapshot_ambiguous`)."""

    def __init__(self, stage: str, reason: str) -> None:
        self.stage = stage
        super().__init__(reason)


class DocumentRefusedError(Exception):
    """A sink cannot store this one document or withdrawal; the message says why. A document
    counts as one failure (`invalid_document`) and the run goes on. A withdrawal ends the
    run, as any other error of a sink does: a run published without it would leave a
    withdrawn text public."""


def refusal(error: BaseException) -> str | None:
    """Why the database refuses the data it was given, or None for any other fault.

    Postgres refuses bad data (SQLSTATE class 22, a `DataError`) and what is over one of
    its limits (class 54). The class of the exception cannot tell: SQLAlchemy raises an
    `OperationalError` for class 54 and also for a lost connection, a full disk (53100)
    and no memory (53200), which are no document's fault.
    """
    if isinstance(error, UnicodeEncodeError):  # half a surrogate pair, refused before Postgres
        return str(error)
    if not isinstance(error, DBAPIError):
        return None
    state = getattr(error.orig, "sqlstate", None) or ""
    if isinstance(error, DataError) or state.startswith("54"):
        return database_message(error)
    return None


_SAFE_DETAIL = re.compile(r"\\u0000 cannot be converted|Unicode (high|low) surrogate")


def database_message(error: DBAPIError) -> str:
    """What the database said, without the text it was given: a document may name private
    people, and this goes into the run's record and the log.

    So no statement and values (SQLAlchemy's own message), no CONTEXT (it quotes the JSON),
    no value quoted after a colon, and only the details known to hold no text.
    """
    diag = getattr(error.orig, "diag", None)
    primary = getattr(diag, "message_primary", None)
    if primary is None:  # the driver's own error: no answer from the server
        return str(error.orig)
    message = str(primary).partition(': "')[0]
    detail = getattr(diag, "message_detail", None) or ""
    return f"{message}: {detail}" if _SAFE_DETAIL.match(detail) else message


def reading_failed(error: Exception) -> str:
    """The reason that a run records for a file whose parse raised `error`. The host of the
    repair agent compares it with what the old code says of the same file."""
    named = "" if isinstance(error, ValidationError) else f"{type(error).__name__}: "
    return kept_reason(f"{named}{error}")


def kept_reason(reason: str) -> str:
    return storable(reason)[:500]


def _describe(error: Exception) -> str:
    text = database_message(error) if isinstance(error, DBAPIError) else str(error)
    return f"{type(error).__name__}: {text}"


@dataclass
class RunEnvironment:
    """The services a run uses. `transport` and `clock` exist for tests; production
    leaves them None, so the fetch layer uses the network and real time.

    A re-parse (`lawc.runs.reparse`) sets the other hooks, which are None by default:
    `fetch_state_store` replaces the `fetch_state` table (`DbFetchState`),
    `fetch_metrics` replaces the process's fetch metrics, and `extra_stats` returns keys
    added to the run's `stats` when it finishes. A rerun that reuses a dead run's files
    (`lawc.runs.reuse`) sets `extra_stats` and `progress`, whose counts (`reused`) go into
    the run's progress lines.

    `copies` makes the run one that only keeps daily copies (`lawc.runs.collect_only`). `reading`
    is what the row of a run that reads one later says of it (`lawc.runs.read_copies`), from its
    first moment on, and `seen_at` gives the time at which it saw a withdrawal.

    `settings` hold the portals' keys and the contact in our requests (None: the process's).
    `sends_nothing` says that `transport` answers from storage, as a re-parse's does, so the run
    needs no portal's key.
    """

    engine: AsyncEngine
    session_factory: async_sessionmaker[AsyncSession]
    blobstore: BlobStore
    transport: httpx2.AsyncBaseTransport | None = None
    clock: Clock | None = None
    fetch_state_store: FetchStateStore | None = None
    fetch_metrics: FetchMetrics | None = None
    extra_stats: Callable[[], dict[str, Any]] | None = None
    progress: Callable[[], dict[str, int]] | None = None
    copies: Copying | None = None
    reading: dict[str, Any] | None = None
    seen_at: Callable[[], datetime] | None = None
    settings: Settings | None = None
    sends_nothing: bool = False

    @classmethod
    def from_settings(cls, settings: Settings) -> Self:
        """Postgres and Garage as the settings configure them."""
        engine = create_engine(settings)
        return cls(
            engine=engine,
            session_factory=create_session_factory(engine),
            blobstore=S3BlobStore.from_settings(settings),
            settings=settings,
        )

    async def aclose(self) -> None:
        await self.engine.dispose()


class DocumentSink(Protocol):
    """Where a run hands what it found. W6's pipeline implements it.

    Raises DocumentRefusedError for a document or withdrawal it cannot store."""

    async def document(self, run_id: int, raw: RawSnapshot, document: NormalizedDocument) -> None:
        """One parsed document, with the raw snapshot it came from."""
        ...

    async def withdrawal(self, run_id: int, ref: DocRef) -> None:
        """One item the source withdrew (`DocRefKind.WITHDRAWN`): W6 tombstones it (F6)."""
        ...


@dataclass
class CollectingSink:
    """A sink that keeps everything in memory: for tests and small manual runs."""

    documents: list[tuple[RawSnapshot, NormalizedDocument]] = field(default_factory=list)
    withdrawals: list[DocRef] = field(default_factory=list)

    async def document(self, run_id: int, raw: RawSnapshot, document: NormalizedDocument) -> None:
        self.documents.append((raw, document))

    async def withdrawal(self, run_id: int, ref: DocRef) -> None:
        self.withdrawals.append(ref)


@dataclass(frozen=True, slots=True)
class RunOutcome:
    """What a run did, as recorded in its `run` row."""

    run_id: int
    source_key: str
    kind: RunKind
    status: str
    since: datetime | None
    discovered: int
    fetched: int
    parsed: int
    failed: int
    withdrawn: int
    schema_versions: dict[str, int]
    schema_drift: dict[str, int]
    error: str | None
    window: tuple[date, date] | None = None
    unverified: int = 0

    def summary(self) -> dict[str, Any]:
        """The outcome as JSON-ready values (the CLI prints it; jobs return it)."""
        return {
            "run_id": self.run_id,
            "source": self.source_key,
            "kind": self.kind.value,
            "status": self.status,
            "since": self.since.isoformat() if self.since else None,
            "window": [day.isoformat() for day in self.window] if self.window else None,
            "discovered": self.discovered,
            "fetched": self.fetched,
            "parsed": self.parsed,
            "failed": self.failed,
            "withdrawn": self.withdrawn,
            "unverified": self.unverified,
            "schema_versions": self.schema_versions,
            "schema_drift": self.schema_drift,
            "error": self.error,
        }


# --- bookkeeping while a run goes ------------------------------------------------------ #


@dataclass
class _Tally:
    source: RegisteredSource
    run_id: int
    sink: DocumentSink | None
    seen: set[tuple[str, str, str | None, str | None, str | None]] = field(default_factory=set)
    recent: datetime | None = None
    """For a run that is no backfill: the next run reads what changed since then again."""
    again: list[str] = field(default_factory=list)
    other: list[str] = field(default_factory=list)
    """What the run listed: the documents that changed since `recent`, and the others."""
    discovered: int = 0
    duplicates: int = 0
    fetched: int = 0
    parsed: int = 0
    withdrawn: int = 0
    unverified: int = 0
    schema_versions: Counter[str] = field(default_factory=Counter)
    failures: Counter[str] = field(default_factory=Counter)
    unreadable_works: set[str] = field(default_factory=set)
    """The works with a document that was fetched and could not be read."""
    failed_documents: list[dict[str, Any]] = field(default_factory=list)
    failed_snapshots: list[list[str | None]] = field(default_factory=list)
    failed_refs: list[dict[str, Any]] = field(default_factory=list)
    failed_expressions: list[list[str]] = field(default_factory=list)
    failed_versions: list[list[str | None]] = field(default_factory=list)
    """The failed documents that the source dates, as `lawc.db.missing` reads them."""
    collector: BaseCollector | None = None
    """Of the document at hand: it says which version a reference is."""
    set_aside: Counter[str] = field(default_factory=Counter)
    """The failed requests that were not a document's last one, and the last one too when that was
    a web page: they say nothing about what the source lacks (`Signals.transient`)."""
    no_such_file: int = 0
    """The failed downloads that a working portal answered with `NO_SUCH_FILE`."""
    not_acceptable: int = 0
    """Of those, the 406s that the fetch layer counts as an `error`."""
    blanks: dict[str, list[int]] = field(default_factory=dict)
    progress_logged: int = 0
    still_ours: Callable[[], Awaitable[None]] | None = None
    """Raises when the run may have been replaced: it then hands nothing more to the sink."""
    blank_max: float | None = None
    """Only for a look-back: the highest share of blank values in a required field. A document
    over it, or with an unknown schema version, is left out: it would keep the run back."""
    texts: TextChecks | None = None
    """Compares each text with its file a second time, for a source that can."""
    copies: Copying | None = None
    """For a run that only keeps copies: it reads no file, and hands nothing to a sink."""
    without_file: int = 0
    """Of such a run, the documents that the portal has no file of (`NO_SUCH_FILE`)."""

    def _note_listed(self, ref: DocRef) -> None:
        if self.recent is not None:
            changed = ref.source_modified
            due = changed is not None and changed >= self.recent
            (self.again if due else self.other).append(ref.expression_native_id or ref.native_id)

    def listed(self) -> dict[str, Any]:
        """For the run's row: the health rules compare the next run's list with it."""
        return {
            "again": self.again[:MAX_LISTED],
            "other": self.other[:MAX_LISTED],
            "cut": max(len(self.again), len(self.other)) > MAX_LISTED,
        }

    @property
    def failed(self) -> int:
        return sum(self.failures.values())

    def fail(self, stage: str, ref: DocRef, reason: str, raw_sha256: str | None = None) -> None:
        """Count and name a failed document. After a download `ref` is the file's own, which
        says the format that was read."""
        self.failures[stage] += 1
        if stage in PARSE_STAGES:
            self.unreadable_works.add(ref.native_id)
        reason = storable(reason)
        log.info(
            "document failed at %s: %s",
            stage,
            reason,
            extra={"source": self.source.key, "native_id": ref.native_id, "stage": stage},
        )
        if len(self.failed_documents) < MAX_FAILED_DOCUMENTS:
            self.failed_documents.append(
                {
                    "native_id": ref.native_id,
                    "expression_native_id": ref.expression_native_id,
                    "url": ref.url,
                    "stage": stage,
                    "reason": kept_reason(reason),
                    "raw_sha256": raw_sha256,
                }
                | ({"name": ref.name[:MAX_NAME]} if ref.name else {})
            )
        if (
            stage in READ_STAGES
            and raw_sha256 is not None
            and len(self.failed_snapshots) < MAX_FAILED_SNAPSHOTS
        ):
            self.failed_snapshots.append([ref.expression_native_id, raw_sha256])
        if (
            ref.expression_native_id is not None
            and len(self.failed_expressions) < MAX_FAILED_SNAPSHOTS
        ):
            kind = TOO_LARGE if stage == "fetch" and too_large(reason) else stage
            checks = self.source.collector_class.checks if stage == UNKNOWN_MARK else None
            self.failed_expressions.append([ref.expression_native_id, kind, made_from(ref, checks)])
        if (
            len(self.failed_versions) < MAX_FAILED_SNAPSHOTS
            and (missing := self._missing(stage, ref, reason)) is not None
        ):
            self.failed_versions.append(missing.as_json())

    async def _unread(self, stage: str, raw: RawSnapshot, reason: str) -> None:
        """A failed file of `PARSE_STAGES`. The first ones keep what a golden fixture of them
        needs (`FixtureMeta`), so that a reader sees there what it saw in the run."""
        self.fail(stage, raw.ref, reason, raw.sha256)
        if self.texts is not None:
            await self.texts.refused(raw)
        if len(self.failed_refs) < MAX_FAILED_REFS:
            self.failed_refs.append(
                {
                    "raw_sha256": raw.sha256,
                    "ref": raw.ref.model_dump(mode="json", exclude_none=True),
                    "source_url": raw.source_url,
                    "retrieved_at": raw.retrieved_at.isoformat(),
                    "media_type": raw.media_type,
                }
            )

    def _set_aside(
        self, collector: BaseCollector, before: Counter[str], *, but: FetchOutcome | None = None
    ) -> None:
        """Set aside the document's failed requests since `before`, all `but` its last one."""
        answers = collector.http.outcomes - before
        if but is not None:
            answers[but.value] -= 1
        for name, count in (+answers).items():
            if not FetchOutcome(name).is_success:
                self.set_aside[name] += count

    @property
    def not_downloaded(self) -> int:
        return self.failures["fetch"] + self.failures[WEB_PAGE]

    def _missing(self, stage: str, ref: DocRef, reason: str) -> Missing | None:
        """The version we now know of and do not have; None when the source does not date it,
        or an id is empty or too long to be stored."""
        document, language = ref.expression_native_id, ref.language
        if self.collector is None or not document or not language:
            return None
        try:
            version = self.collector.version_of(ref)
        except Exception:  # best effort, as the failure itself is recorded already
            log.warning("version_of failed", exc_info=True)
            return None
        ids = (document, ref.native_id)
        if version is None or any(len(value.encode()) > MAX_ID_BYTES for value in ids):
            return None
        refused = stage in REFUSALS or too_large(reason)
        return Missing(
            native_id=document,
            work_native_id=ref.native_id,
            language=language,
            valid_from=version.valid_from,
            name=version.name,
            reason=MissingReason.NOT_READABLE if refused else MissingReason.NOT_DELIVERED,
        )

    def note_version(self, version: str | None) -> None:
        if version is not None:
            self.schema_versions[version] += 1

    def note_required_fields(self, document: NormalizedDocument) -> None:
        for path in self.source.config.health.required_fields:
            blank, total = blank_counts(document, path)
            counts = self.blanks.setdefault(path, [0, 0])
            counts[0] += blank
            counts[1] += total

    def drift(self) -> dict[str, int]:
        """The counted versions `source.toml` neither declares nor refuses."""
        config = self.source.config
        known = set(config.schema_versions) | set(config.refused_schema_versions)
        return {v: n for v, n in sorted(self.schema_versions.items()) if v not in known}

    def looking_back(self) -> "_Tally":
        """A tally for the look-back: it knows what this one saw, and counts apart. So the
        health rules judge the day's documents alone, and each of these is judged by itself."""
        return _Tally(
            self.source,
            self.run_id,
            self.sink,
            self.seen,
            still_ours=self.still_ours,
            blank_max=get_settings().health_null_rate_max,
            texts=self.texts,
        )

    def _is_new_to_the_look_back(self, version: str | None) -> bool:
        """Whether a look-back leaves out a file for its undeclared schema version."""
        config = self.source.config
        known = {*config.schema_versions, *config.refused_schema_versions}
        return self.blank_max is not None and version is not None and version not in known

    def _too_blank(self, document: NormalizedDocument) -> str | None:
        """Why a look-back leaves out a document for its blank fields, if it does."""
        if self.blank_max is None:
            return None
        for path in self.source.config.health.required_fields:
            blank, total = blank_counts(document, path)
            if total and blank / total > self.blank_max:
                return f"{path} is blank in {blank} of {total} values"
        return None

    def log_progress(self, extra_counts: Callable[[], dict[str, int]] | None) -> None:
        """One INFO line each `PROGRESS_EVERY` discovered documents: a run of days shows
        how far it is, and a rising failure count, long before its stats are written."""
        if self.discovered < self.progress_logged + PROGRESS_EVERY:
            return
        self.progress_logged = self.discovered
        more = extra_counts() if extra_counts is not None else {}
        added = f" ({', '.join(f'{n} {name}' for name, n in more.items())})" if more else ""
        stages = ", ".join(f"{stage} {n}" for stage, n in sorted(self.failures.items()))
        log.info(
            "progress: %d discovered, %d files%s, %d parsed, %d failed%s",
            self.discovered,
            self.fetched,
            added,
            self.parsed,
            self.failed,
            f" ({stages})" if stages else "",
            extra={"source": self.source.key, "run_id": self.run_id},
        )

    async def _check_that_it_is_ours(self) -> None:
        if self.still_ours is not None:
            await self.still_ours()

    async def handle(self, collector: BaseCollector, ref: DocRef) -> None:
        self.collector = collector
        new = ref.dedup_key not in self.seen if self.copies is None else self.copies.is_new(ref)
        if not new:
            self.duplicates += 1
            return
        self.seen.add(ref.dedup_key)
        self.discovered += 1
        self._note_listed(ref)
        if ref.kind is DocRefKind.WITHDRAWN:
            self.withdrawn += 1
            if not self.source.collector_class.emits_withdrawals:
                msg = (
                    f"{self.source.key} declares that it never withdraws a document "
                    f"(emits_withdrawals), and discovery yielded the withdrawal of {ref.native_id}"
                )
                raise CollectorError(msg)
            if self.sink is not None:
                await self._check_that_it_is_ours()
                await self.sink.withdrawal(self.run_id, ref)
            return

        before = Counter(collector.http.outcomes)
        try:
            if self.copies is None:
                raw = await collector.fetch(ref)
            else:
                raw = await self.copies.fetch(collector, ref)
        except DocumentUnavailableError as error:
            self.fail(error.stage, ref, str(error))
            return
        except HashMismatchError as error:
            self.fail("hash_mismatch", ref, str(error))
            return
        except HostNotAllowedError as error:
            self.fail("host_not_allowed", ref, str(error))
            return
        except FetchStoppedError:
            raise  # no request may go out, so every later document would fail the same way
        except FetchFailedError as error:
            result = error.result
            if is_web_page(result.reason):
                self._set_aside(collector, before)
                self.fail(WEB_PAGE, error.ref or ref, str(error))
                return
            self._set_aside(collector, before, but=result.outcome)
            refused = result.outcome is FetchOutcome.BLOCKED
            if self.copies is not None and result.status in NO_SUCH_FILE and not refused:
                self.without_file += 1  # an answer, which the copy has
                return
            self.fail("fetch", error.ref or ref, str(error))
            self.no_such_file += result.status in NO_SUCH_FILE
            self.not_acceptable += result.status == 406 and result.outcome is FetchOutcome.ERROR
            if refused:  # the host is closed: stop at once
                host = urlsplit(result.final_url).hostname or ""
                raise HostClosedError(host, str(error)) from error
            return
        except Exception as error:  # a bug in a collector's fetch must not end the run
            if isinstance(error, SQLAlchemyError) and refusal(error) is None:
                raise  # the database (`fetch_state`): every later document would fail too
            self.fail("fetch", ref, _describe(error))
            return
        self._set_aside(collector, before)
        self.fetched += 1
        if raw.integrity is Integrity.UNVERIFIED:
            self.unverified += 1
            UNVERIFIED.labels(self.source.key).inc()
        if self.copies is not None:
            return

        try:
            declared = collector.declared_schema_version(raw)
        except Exception:  # the sniff is best effort; parse decides
            log.warning("declared_schema_version failed", exc_info=True)
            declared = None
        if self._is_new_to_the_look_back(declared):  # before the reader, which may refuse it
            self.note_version(declared)
            self.fail(UNKNOWN_SCHEMA, raw.ref, f"undeclared version {declared}", raw.sha256)
            return
        try:
            document = read_decided(
                self.source.collector_class.checks, raw.body, partial(collector.parse, raw)
            )
            check_declared(self.source.config, document)
        except UnknownMarkError as error:
            self.note_version(declared)
            await self._unread(UNKNOWN_MARK, raw, reading_failed(error))
            return
        except ValidationError as error:
            self.note_version(declared)
            await self._unread("invalid_document", raw, reading_failed(error))
            return
        except WebPageError as error:
            self.fetched -= 1  # no document came
            collector.http.web_pages += 1
            self.fail(WEB_PAGE, raw.ref, str(error), raw.sha256)
            return
        except Exception as error:
            self.note_version(declared)
            await self._unread("parse", raw, reading_failed(error))
            return
        version = declared or document.expression.schema_version
        self.note_version(version)
        if self._is_new_to_the_look_back(version):
            self.fail(UNKNOWN_SCHEMA, raw.ref, f"undeclared version {version}", raw.sha256)
            return
        if why := self._too_blank(document):
            self.fail(BLANK_FIELD, raw.ref, why, raw.sha256)
            return
        if self.sink is not None:
            await self._check_that_it_is_ours()
            try:
                await self.sink.document(self.run_id, raw, with_integrity(document, raw))
            except DocumentRefusedError as error:
                await self._unread("invalid_document", raw, str(error))
                return
        self.parsed += 1
        self.note_required_fields(document)
        if self.texts is not None:
            await self.texts.document(raw, document)


# --- the run ------------------------------------------------------------------------- #


def _distinct(works: Sequence[str]) -> list[str]:
    """The named works in their order, a duplicate once."""
    return list(dict.fromkeys(works))


def check_arguments(
    source: RegisteredSource,
    kind: RunKind,
    since: datetime | None,
    window: tuple[date, date] | None,
    route: str | None,
    works: Sequence[str] | None = None,
) -> str:
    """Refuse mistakes (ValueError) before anything is written; return the route's name."""
    collector = source.create()
    if works is not None:
        if kind is not RunKind.BACKFILL or window is not None:
            msg = "named works are for a backfill run, in place of its window"
            raise ValueError(msg)
        if not isinstance(collector, CollectsNamedWorks):
            msg = f"{source.key} cannot collect named works"
            raise ValueError(msg)
        name = collector.route(route).name
        collector.check_works(_distinct(works), name)
        return name
    if kind is RunKind.BACKFILL:
        if window is None:
            msg = "a backfill needs a window: (start, end)"
            raise ValueError(msg)
        start, end = window
        if start > end:
            msg = f"the window start {start} is after its end {end}"
            raise ValueError(msg)
        if type(collector).backfill is BaseCollector.backfill:
            msg = f"{source.key} has no backfill route"
            raise ValueError(msg)
    elif window is not None:
        msg = "a window is only for a backfill run"
        raise ValueError(msg)
    if since is not None and since.tzinfo is None:
        msg = "since needs a timezone"
        raise ValueError(msg)
    chosen = collector.route(route)
    if kind is RunKind.BACKFILL and route is not None and not chosen.backfill:
        msg = f"route {chosen.name} of {source.key} cannot backfill"
        raise ValueError(msg)
    if kind is not RunKind.BACKFILL and not chosen.discover:
        msg = (
            f"route {chosen.name} of {source.key} is for backfill only; "
            f"use `lawc backfill {source.key} --route {chosen.name}`"
        )
        raise ValueError(msg)
    return chosen.name


async def ensure_source(env: RunEnvironment, source: RegisteredSource) -> int:
    """Insert or refresh the source's `source` row from its source.toml; return its id."""
    config = source.config
    async with env.session_factory.begin() as session:
        source_id: int | None = await session.scalar(
            pg_insert(Source)
            .values(key=config.key, name=config.name, jurisdiction=config.jurisdiction)
            .on_conflict_do_update(
                index_elements=[Source.key],
                set_={"name": config.name, "jurisdiction": config.jurisdiction},
            )
            .returning(Source.id)
        )
    if source_id is None:  # pragma: no cover - RETURNING always yields the row
        msg = f"could not register source {config.key}"
        raise RuntimeError(msg)
    return source_id


@asynccontextmanager
async def holding_source(
    env: RunEnvironment, source: RegisteredSource
) -> AsyncIterator[SourceLock]:
    """Upsert the source's row and hold its run lock throughout; yield the lock.

    Raises SourceBusyError at once when another session holds the lock. The pipeline
    holds it from the start of a run to the end of its publish, so a publish in progress
    always shows as a held lock, which Postgres drops when the process's connection ends
    (docs/pipeline.md §8).
    """
    source_id = await ensure_source(env, source)
    async with source_lock(env.engine, source_id, source.key) as lock:
        yield lock


async def _still_ours(env: RunEnvironment, lock: SourceLock, run_id: int, host: str = "") -> None:
    """Make sure that this run still has its lock, and that no other run came meanwhile.

    A run waits for a Postgres that is away, and Postgres drops the lock with its connection.
    Another run that starts then closes this one's row as abandoned (`_close_abandoned`), and
    `lawc runs cancel` can cancel it."""
    why = ""
    try:
        if not await lock.keep():
            return
        async with env.session_factory() as session:
            status = await session.scalar(select(Run.status).where(Run.id == run_id))
        if status == RunStatus.RUNNING:
            lock.confirm()
            log.warning("run %d took its run lock again", run_id)
            return
        if status == RunStatus.CANCELLED:
            raise RunCancelledError(run_id, host)
        why = "another run of the source closed this one meanwhile"
    except SourceBusyError:
        why = "the lock is taken now: by another run, or still by the lost connection"
    msg = (
        f"run {run_id} lost its run lock with its database connection, and {why}. It stops, so "
        f"that two runs never collect side by side (a backfill continues with --reuse-run {run_id})"
    )
    raise CallerReplacedError(host, msg)


async def _close_abandoned(env: RunEnvironment, source_id: int) -> None:
    """Fail `running` rows left by a process that died: we hold the lock, so none is live."""
    async with env.session_factory.begin() as session:
        result = await session.execute(
            update(Run)
            .where(Run.source_id == source_id, Run.status == RunStatus.RUNNING)
            .values(status=RunStatus.FAILED, finished_at=func.now(), error=ABANDONED)
            .returning(Run.id)
        )
        closed = list(result.scalars())
    if closed:
        log.warning("closed abandoned runs", extra={"source_id": source_id, "run_ids": closed})


def on_primary_route(source: RegisteredSource) -> ColumnElement[bool]:
    """Whether a run went through the source's primary route, as one without a route did."""
    route = Run.stats["route"].astext
    return or_(route.is_(None), route == source.create().routes()[0].name)


async def discovery_start(
    sessions: async_sessionmaker[AsyncSession], source: RegisteredSource, *, published: bool
) -> datetime:
    """Where a run without a `since` starts (`_after_earlier_runs`), or `initial_lookback_days`
    ago for a source without an earlier run. Reads only."""
    start = await _after_earlier_runs(sessions, source, published=published)
    return start or _first_start(source)


def _first_start(source: RegisteredSource) -> datetime:
    return datetime.now(UTC) - timedelta(days=source.config.schedule.initial_lookback_days)


async def _after_earlier_runs(
    sessions: async_sessionmaker[AsyncSession], source: RegisteredSource, *, published: bool
) -> datetime | None:
    """The time that the last primary run began, minus the overlap; None without an earlier run.

    Only a succeeded run through the collector's primary route counts (with `published`,
    only a publishable one), never a backfill. Another route can miss what only the
    primary lists, so its runs do not move the start: the next primary run reads those
    days again. A run without a recorded route went through the primary. Nor does a run move it
    that got too little, or that a person gave a later start (`lawc.health.known_again`).

    Without such a run, the days that the source's first run read, on any route, are read again.
    A source that only keeps copies then starts `initial_lookback_days` ago at the latest: a person
    who tried it with a later `--since` made no first copy.

    A complete daily copy counts as well (`start_after_copies`): for a source that publishes only
    one that was read. The later of the two is the start.
    """
    of_source = (
        Source.key == source.key,
        Run.status == RunStatus.SUCCEEDED,
        Run.kind != RunKind.BACKFILL,
        ~Run.stats.has_key(COPIES),
        *((Run.verdict == RunVerdict.PUBLISHABLE,) if published else ()),
    )
    runs = select(Run.started_at, Run.stats["since"].astext).join(Source).where(*of_source)
    whole = runs.where(on_primary_route(source), Run.stats[SHORT].is_(None))
    async with sessions() as session:
        last = (await session.execute(whole.order_by(Run.started_at.desc()).limit(1))).first()
        first = (await session.execute(runs.order_by(Run.started_at).limit(1))).first()
        copied, copied_from = await start_after_copies(session, source)
    anchors: list[datetime] = [last[0]] if last is not None else []
    if copied is not None:
        anchors.append(copied)
    if not anchors and first is not None:
        if first[1] is not None:
            return datetime.fromisoformat(first[1])
        anchors = [first[0]]
    if not anchors and source.config.collect_only:
        first_start = _first_start(source)
        return min(copied_from or first_start, first_start)
    if not anchors:
        return copied_from
    return max(anchors) - timedelta(hours=source.config.schedule.overlap_hours)


async def _start_run(
    env: RunEnvironment, source_id: int, kind: RunKind, route: str, since: datetime | None
) -> int:
    async with env.session_factory.begin() as session:
        run = Run(source_id=source_id, kind=kind)
        session.add(run)
        await session.flush()
        if env.copies is not None:
            run.stats = {"route": route, "since": since.isoformat() if since else None}
            await env.copies.starts(session, run)
        elif env.reading is not None:
            run.stats = {READ_COPIES: env.reading}
        return run.id


async def _finish_run(
    env: RunEnvironment,
    run_id: int,
    status: RunStatus,
    tally: _Tally,
    stats: dict[str, Any],
    error: str | None,
) -> None:
    """Close the run's row, whatever ended the run: the one place where that happens.

    A person can cancel a run whose lock went with its connection (`lawc runs cancel`). That
    stays its end, with the person's reason: only what the run did is added, and
    RunCancelledError says so to the caller, who then neither judges it nor runs it again."""
    async with env.session_factory.begin() as session:
        run = await session.get_one(Run, run_id, with_for_update=True)
        now = await session.scalar(select(func.now()))
        by_hand = run.status is RunStatus.CANCELLED
        run.discovered_count = tally.discovered
        run.fetched_count = tally.fetched
        run.parsed_count = tally.parsed
        run.failed_count = tally.failed
        run.schema_versions = storable(dict(tally.schema_versions))
        run.stats = {**storable(stats), **(run.stats if by_hand else {})}
        if not by_hand:
            run.status, run.error, run.finished_at = status, error, now
    if by_hand:
        raise RunCancelledError(run_id)


def _stats(
    env: RunEnvironment,
    tally: _Tally,
    http: SourceHttp | None,
    route: str,
    since: datetime | None,
    window: tuple[date, date] | None,
    works: Sequence[str] | None,
) -> dict[str, Any]:
    stats: dict[str, Any] = {
        "route": route,
        "since": since.isoformat() if since else None,
        "window": [day.isoformat() for day in window] if window else None,
        "fetch_outcomes": dict(http.outcomes) if http is not None else {},
        "fetch_outcomes_by_host": (
            {host: dict(counts) for host, counts in http.outcomes_by_host.items()}
            if http is not None
            else {}
        ),
        "withdrawn": tally.withdrawn,
        "duplicates": tally.duplicates,
        "unverified": tally.unverified,
        "failures": dict(tally.failures),
        "unreadable_works": len(tally.unreadable_works),
        "failed_documents": tally.failed_documents,
        "failed_snapshots": tally.failed_snapshots,
        "failed_refs": tally.failed_refs,
        "failed_expressions": tally.failed_expressions,
        "failed_versions": storable(tally.failed_versions),
        "required_fields": {
            path: {"blank": blank, "total": total} for path, (blank, total) in tally.blanks.items()
        },
    }
    if works is not None:
        stats["works"] = list(works)
    if tally.recent is not None:
        stats["listed"] = storable(tally.listed())
    if http is not None:  # whichever request was refused, a document's or a list's
        by_host = http.outcomes_by_host.items()
        closed = [host for host, counts in by_host if counts[FetchOutcome.BLOCKED.value]]
        if closed:
            stats["closed_host"] = closed[0]
        if http.refusal is not None:
            stats["refused"] = storable(http.refusal)
        if http.web_pages:
            stats["web_pages"] = http.web_pages
    if tally.set_aside:
        stats["outcomes_set_aside"] = dict(tally.set_aside)
    if tally.not_acceptable:
        stats["not_acceptable"] = tally.not_acceptable
    if tally.texts is not None:
        stats[SECOND_READING] = tally.texts.stats()
    drift = tally.drift()
    if drift:
        stats["schema_drift"] = {
            "undeclared": drift,
            "declared": list(tally.source.config.schema_versions),
        }
    if env.reading is not None:
        stats[READ_COPIES] = env.reading
    if env.extra_stats is not None:
        stats.update(env.extra_stats())
    return stats


def pace_for(
    env: RunEnvironment,
    *,
    who: str,
    run_id: int | None = None,
    patience: Patience = SHORT_PATIENCE,
    before_turn: Callable[[str], Awaitable[None]] | None = None,
) -> Pace:
    """The pace for requests to a source: the one every process shares, in the database.

    An environment with a clock of its own gets one in memory: a re-parse, which sends no
    request, and tests. Its time is not Postgres's time."""
    if env.clock is not None:
        return MemoryPace(env.clock, patience)
    return SharedPace(
        env.session_factory, who=who, run_id=run_id, patience=patience, before_turn=before_turn
    )


_NOT_SENT = {
    HostClosedError: FetchOutcome.BLOCKED,
    PauseTooLongError: FetchOutcome.THROTTLED,
}


def _count_not_sent(http: SourceHttp, error: FetchStoppedError) -> None:
    """Count the request that a host's own answers kept from going out. The health rules read
    a run's fetch outcomes: a run stopped by a closed host must be `blocked`, also when another
    process met the bot check."""
    if isinstance(error.__cause__, FetchFailedError):
        return  # the refusal itself: counted when its answer came
    if isinstance(error, HostClosedError) and error.refusal is not None:
        http.refusal = error.refusal
    outcome = _NOT_SENT.get(type(error))
    if outcome is not None:
        http.outcomes[outcome.value] += 1
        http.outcomes_by_host[error.host][outcome.value] += 1


def _why_stopped(error: Exception) -> dict[str, Any]:
    """For the run's stats: what ended it through no fault of its collector. Triage reads it
    and runs the source again, where it would open an incident for a broken collector."""
    match error:
        case CallerReplacedError():
            return {"stopped": "lock"}
        case PaceUnavailableError():
            return {"stopped": "database"}
        case PauseTooLongError():
            return {"stopped": "pause", "stopped_host": error.host}
        case NoAnswerError():
            return {
                "stopped": NO_ANSWER,
                "stopped_host": error.host,
                "stopped_requests": error.requests,
            }
        case PortalKeyError():
            return {"stopped": "key"}
        case _:
            return {}


async def _look_back(
    env: RunEnvironment,
    source_id: int,
    collector: BaseCollector,
    tally: _Tally,
    stats: dict[str, Any],
) -> None:
    """Look back after the normal documents (`lawc.runs.look_back`), and say in `stats` what
    it did, also when it ends the run."""
    back, before = tally.looking_back(), Counter(collector.skipped)
    since = first_day(collector)
    looked = LookedBack(since.date())

    async def handle(ref: DocRef) -> bool | None:
        failed, missing = back.not_downloaded, back.no_such_file
        await back.handle(collector, ref)
        if back.no_such_file > missing:
            return None
        return back.not_downloaded == failed

    try:
        with _counted_apart(collector.http) as outcomes:
            await look_back(
                collector,
                env.session_factory,
                source_id,
                handle,
                since=since,
                tried={document for _, _, document, _, _ in tally.seen},
                clock=env.clock or SystemClock(),
                looked=looked,
            )
    except Exception as error:
        looked.error = _describe(error)
        raise
    finally:
        stats["look_back"] = {
            "since": looked.since.isoformat(),
            "works": looked.works,
            "skipped": dict(Counter(collector.skipped) - before),
            "found": looked.found,
            "texts_again": looked.texts_again,
            "collected": back.parsed,
            "failed": back.failed,
            "failures": dict(back.failures),
            "refused_before": looked.refused_before,
            "other_work": len(looked.other_work),
            "other_work_documents": looked.other_work[:MAX_FAILED_DOCUMENTS],
            "documents_waiting": looked.documents_waiting,
            "works_waiting": looked.works_waiting,
            "fetch_outcomes": dict(outcomes),
            "failed_documents": back.failed_documents,
            "failed_snapshots": back.failed_snapshots,
            "failed_expressions": back.failed_expressions,
            "failed_versions": storable(back.failed_versions),
        }
        if looked.not_whole is not None:
            stats["look_back"]["error"] = looked.not_whole[:500]
        if drift := back.drift():
            stats["look_back"]["schema_drift"] = drift
            log.warning(
                "the look-back left out documents with undeclared schema versions %s",
                drift,
                extra={"source": collector.config.key, "run_id": tally.run_id},
            )
        log.info(
            "looked back to %s: %d works read, %d documents without a row, %d collected, "
            "%d failed, %d refused before, %d under another work, %d documents and %d works "
            "wait for the next run",
            looked.since,
            looked.works,
            looked.found,
            back.parsed,
            back.failed,
            looked.refused_before,
            len(looked.other_work),
            looked.documents_waiting,
            looked.works_waiting,
            extra={"source": collector.config.key, "run_id": tally.run_id},
        )


@contextmanager
def _counted_apart(http: SourceHttp) -> Iterator[Counter[str]]:
    """Count the requests made here in a counter of their own. The triage reads the run's
    outcomes as those of its normal part. A refusal stays with the run: it ends it."""
    outcomes, by_host, apart = http.outcomes, http.outcomes_by_host, Counter[str]()
    http.outcomes, http.outcomes_by_host = apart, defaultdict(Counter)
    try:
        yield apart
    finally:
        blocked = FetchOutcome.BLOCKED.value
        if apart[blocked]:
            outcomes[blocked] += apart[blocked]
        for host, counts in http.outcomes_by_host.items():
            if counts[blocked]:
                by_host[host][blocked] += counts[blocked]
        http.outcomes, http.outcomes_by_host = outcomes, by_host


async def _references(
    collector: BaseCollector,
    kind: RunKind,
    since: datetime | None,
    window: tuple[date, date] | None,
    route: str | None,
    works: Sequence[str] | None,
) -> AsyncIterator[DocRef]:
    if works is not None and isinstance(collector, CollectsNamedWorks):
        async for ref in collector.named_works(works, route=collector.route(route).name):
            yield ref
        return
    if kind is RunKind.BACKFILL and window is not None:
        async for ref in collector.backfill(window[0], window[1], route=route):
            yield ref
        return
    if since is None:  # pragma: no cover - run_source always sets it for these kinds
        msg = "since is required"
        raise ValueError(msg)
    async for ref in collector.discover(since, route=route):
        yield ref


async def run_source(
    env: RunEnvironment,
    source: RegisteredSource,
    *,
    kind: RunKind = RunKind.MANUAL,
    since: datetime | None = None,
    window: tuple[date, date] | None = None,
    route: str | None = None,
    works: Sequence[str] | None = None,
    sink: DocumentSink | None = None,
    held: SourceLock | None = None,
) -> RunOutcome:
    """Run one source once and record it. Raises SourceBusyError if it is already running.

    - `kind`: what started it. `backfill` needs `window` (start and end dates,
      inclusive) and uses the collector's `backfill`; the others use `discover`.
    - `since`: where discovery starts. Default: the start of the last successful run on
      the primary route minus the source's `overlap_hours`, or `initial_lookback_days`
      ago for a first run (`discovery_start`).
    - `route`: a route name from the collector's `routes()`; default the primary one.
    - `works`: the source's ids of the works to collect, in place of a backfill's window,
      for a collector that can (`CollectsNamedWorks`).
    - `sink`: receives each parsed document and each withdrawal (W6's pipeline).
    - `held`: the source's run lock when the caller holds it already (`holding_source`), so
      the run does not take it.

    Argument mistakes raise ValueError before anything is written.
    """
    route_name = check_arguments(source, kind, since, window, route, works)
    works = None if works is None else _distinct(works)
    source_id = await ensure_source(env, source)
    locked: AbstractAsyncContextManager[SourceLock] = (
        source_lock(env.engine, source_id, source.key) if held is None else nullcontext(held)
    )
    async with locked as lock:
        await _close_abandoned(env, source_id)
        late = False
        if kind is not RunKind.BACKFILL:
            due = await _after_earlier_runs(
                env.session_factory, source, published=since is not None or env.copies is not None
            )
            since = since or due or _first_start(source)
            late = due is not None and since > due
        run_id = await _start_run(env, source_id, kind, route_name, since)
        named = {} if works is None else {"works": works}  # a killed run stores no stats
        log.info(
            "run started",
            extra={
                "source": source.key,
                "run_id": run_id,
                "kind": kind.value,
                "route": route_name,
                **named,
            },
        )
        still_ours = partial(_still_ours, env, lock, run_id)
        tally = _Tally(
            source=source, run_id=run_id, sink=sink, still_ours=still_ours, copies=env.copies
        )
        reads = env.copies is None
        if reads and (reader := second_reader(source)) is not None:
            timezone = source.config.schedule.timezone
            tally.texts = TextChecks(env.session_factory, reader, timezone, source_id, run_id)
        if reads and kind is not RunKind.BACKFILL:
            tally.recent = datetime.now(UTC) - timedelta(hours=source.config.schedule.overlap_hours)
        http: SourceHttp | None = None
        collector: BaseCollector | None = None
        looked: dict[str, Any] = {STARTS_LATE: True} if late else {}
        status, error = RunStatus.SUCCEEDED, None
        stopped: dict[str, Any] = {}
        ending: BaseException | None = None
        policies = source.config.host_policies()
        try:
            async with Fetcher(
                without_keys(policies) if env.sends_nothing else policies,
                env.blobstore,
                transport=env.transport,
                clock=env.clock,
                metrics=env.fetch_metrics,
                settings=env.settings,
                silence=None if env.sends_nothing or kind is RunKind.BACKFILL else RUN_SILENCE,
                pace=pace_for(
                    env,
                    who=f"run {run_id}",
                    run_id=run_id,
                    patience=RUN_PATIENCE,
                    before_turn=still_ours,
                ),
            ) as fetcher:
                state = (
                    env.copies
                    or env.fetch_state_store
                    or DbFetchState(env.session_factory, source_id)
                )
                http = SourceHttp(fetcher, env.blobstore, state)
                if env.copies is not None:
                    http.last_answers = env.copies.last_answers
                    http.to_ask_again = env.copies.to_ask_again
                    http.copy_began = env.copies.began
                collector = source.create(http)
                async for ref in _references(collector, kind, since, window, route, works):
                    await tally.handle(collector, ref)
                    tally.log_progress(env.progress)
                if collector.skipped is not None:
                    looked["skipped"] = dict(collector.skipped)
                if reads and kind is not RunKind.BACKFILL and source.config.schedule.look_back_days:
                    await _look_back(env, source_id, collector, tally, looked)
            await still_ours()  # before the row says that it can be published
        except (asyncio.CancelledError, KeyboardInterrupt, RunCancelledError) as stop:
            status, error, ending = RunStatus.CANCELLED, "cancelled", stop
        except GaveWayError as turn_over:  # only a run that keeps copies raises it
            status, error = RunStatus.CANCELLED, str(turn_over)
        except Exception as caught:
            status, error = RunStatus.FAILED, storable(_describe(caught))
            log.warning("run failed: %s", error, extra={"source": source.key, "run_id": run_id})
            stopped = _why_stopped(caught)
            if http is not None and isinstance(caught, FetchStoppedError):
                _count_not_sent(http, caught)

        if tally.texts is not None:
            await tally.texts.flush()
        if collector is not None and collector.skipped is not None:  # it ended in discovery
            looked.setdefault("skipped", dict(collector.skipped))
        if collector is not None and collector.counted is not None:
            looked["counted"] = collector.counted
        stats = _stats(env, tally, http, route_name, since, window, works) | looked | stopped
        try:
            if env.copies is not None:
                stats[COPIES] = await env.copies.ended(
                    succeeded=status is RunStatus.SUCCEEDED,
                    failures=tally.failures,
                    without_file=tally.without_file,
                    gaps=collector.gaps if collector is not None else (),
                    knows_until=collector.knows_until if collector is not None else None,
                    ask_again=collector.ask_again if collector is not None else {},
                    late=late,
                )
            await _finish_run(env, run_id, status, tally, stats, error)
        except RunCancelledError as by_hand:
            log.warning("%s", by_hand, extra={"source": source.key, "run_id": run_id})
            RUNS.labels(source.key, kind.value, RunStatus.CANCELLED.value).inc()
            raise
        except (Exception, asyncio.CancelledError) as why:
            log.error(
                "the end of run %d could not be confirmed (%s); when the database is there, "
                "`lawc runs cancel %d` closes it if it is still open",
                run_id,
                type(why).__name__,
                run_id,
                extra={"source": source.key, "run_id": run_id},
            )
            raise
        if ending is not None:
            RUNS.labels(source.key, kind.value, status.value).inc()
            raise ending

    drift = tally.drift()
    for version, count in drift.items():
        SCHEMA_DRIFT.labels(source.key, version).inc(count)
    if drift:
        log.warning(
            "schema drift: undeclared schema versions %s",
            drift,
            extra={"source": source.key, "run_id": run_id, "schema_drift": drift},
        )
    RUNS.labels(source.key, kind.value, status.value).inc()
    outcome = RunOutcome(
        run_id=run_id,
        source_key=source.key,
        kind=kind,
        status=status.value,
        since=since,
        window=window,
        discovered=tally.discovered,
        fetched=tally.fetched,
        parsed=tally.parsed,
        failed=tally.failed,
        withdrawn=tally.withdrawn,
        schema_versions=dict(tally.schema_versions),
        schema_drift=drift,
        error=error,
        unverified=tally.unverified,
    )
    log.info("run finished", extra={"source": source.key, **outcome.summary()})
    return outcome


__all__ = [
    "AGAIN_AFTER",
    "NO_ANSWER",
    "PARSE_STAGES",
    "SHORT",
    "STARTS_LATE",
    "CollectingSink",
    "DocumentRefusedError",
    "DocumentSink",
    "DocumentUnavailableError",
    "RunEnvironment",
    "RunOutcome",
    "check_arguments",
    "database_message",
    "ensure_source",
    "holding_source",
    "pace_for",
    "refusal",
    "run_source",
    "storable",
]
