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
- **Only run N's parse failures** (`ReparsePlan.wanted`), and with them the stored files that
  a reader took for a web page: they can be a new format. When `stats.failed_snapshots`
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

- **A collector whose `fetch` reads more than the document** (nl_op: the publication's
  `metadata.xml`, put in `hints["metadata"]`) re-fetches a failure through its own
  `fetch`, with the document's URL pinned to the file run N recorded
  (`StoredResponses.pinned`); every other URL it asks for (a companion) is answered from
  `fetch_state`, and one stored after run N is counted and named in
  `companion_newer_than_run`, apart from discovery's. `retrieved_at` is then set back to
  the recorded file's `raw_snapshot.created_at`, never the fetch's "now". A collector
  with the default `fetch`, or with a pairing key (eu_cellar), is read from the blob
  store directly, as before.

**`--all` (W41, `all_documents`).** Every document of a quarantined backfill, not only
its failures, into a new run, still with no request: the documents run N staged are
read back from their `staged_item` rows (by id, in batches, never all at once), each
from `blob(raw_sha256)` with its staged reference, as run N's fetch left it (hints
included), its staged `retrieved_at` and its integrity record (so a source that
declares digests keeps `expression.metadata["integrity"]`). These need no discovery and
no `fetch_state`. Its parse failures then go through the replay above, leaving out any
expression already read from staging; a run without parse failures does no replay.
Run N's failures at every other stage (fetch, integrity) are **carried**: each comes
back as a reference whose fetch fails at its original stage, so the new run counts it
in `failures` (and in the health rules' fetch and integrity rates, over the same
denominator as run N) and names it as run N did (`ReparsePlan.carried`). Refused for
`--all`, besides the refusals below: a run whose verdict is not `quarantined`
(publishable, held, blocked or not judged: each message names the command that fits),
a run with parse failures that `failed_snapshots` does not name completely, a run that
no longer holds one staged document row per parsed document, a run that staged a
withdrawal (re-staging its documents without it could publish withdrawn text), and a
run the source refused (`fetch_outcomes.blocked`).

Both modes refuse a run whose own withdrawals are not all tombstoned
(`_refuse_own_withdrawals`), and refuse while a later run of the source is unfinished
or could have withdrawn what the re-parse would publish (`refuse_later_runs`), checked
once before anything is written and again under the source's run lock when the
re-parse's backfill starts (a refusal there fails the new run before it reads
anything).

Refused before anything is written (`ReparseRefusedError`): an unknown run, a run of
another source, a run that has not finished or did not succeed, one without a window
(not a backfill), one without parse failures (without `--all`), a re-parse itself, and
a run selected by elimination that did not publish and has lost staged rows to the
retention (its good documents were never published, so the re-parse could not tell
them from its failures). The source's run
lock is taken as any run takes it: a re-parse fails with `SourceBusyError` while another
run of the source goes.
"""

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Iterator, Sequence
from contextlib import contextmanager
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
    KnownVersion,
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
from lawc.fetch import request_key
from lawc.fetch.classify import REFUSED_BY
from lawc.fetch.fetcher import verify_body
from lawc.fetch.metrics import FetchMetrics
from lawc.fetch.result import Integrity, IntegrityMismatch
from lawc.pipeline.publish import PublishOutcome
from lawc.pipeline.service import PipelineOutcome, run_pipeline
from lawc.pipeline.verdicts import CORRECTS, VerdictProvider
from lawc.runs.copies import READ_COPIES, kept_copies, what_to_do
from lawc.runs.failures import WEB_PAGE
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
STAGED_BATCH = 500
"""Staged rows `--all` reads per query: memory stays bounded however large run N."""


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
    all_documents: bool = False
    """`--all`: re-read every document run N staged, then its parse failures."""
    carried: dict[str, int] = field(default_factory=dict)
    """`--all`: run N's failure counts at every stage other than parsing."""
    carried_named: tuple[dict[str, Any], ...] = ()
    """`--all`: the `failed_documents` entries of those failures (run N's first 50)."""
    staged_rows: int = 0
    """`--all`: run N's staged document rows when it was loaded (its `parsed_count`)."""
    versions: tuple[list[Any], ...] = ()
    """The `failed_versions` entries of the failures this re-parse takes over: with `--all`
    every one, else those of the parse failures. A carried or lost reference has no
    description to date it from."""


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


def _refused_pages(stats: dict[str, Any], parse_failures: int) -> int:
    """How many files a reader took for a web page: `failed_snapshots` names them too. The web
    pages that the fetch layer knew were never stored."""
    snapshots = stats.get("failed_snapshots")
    named = len(snapshots) if isinstance(snapshots, list) else 0
    pages = int((stats.get("failures") or {}).get(WEB_PAGE, 0))
    return min(max(0, named - parse_failures), pages)


def _of_a_reader(item: dict[str, Any]) -> bool:
    """Whether a named failure is a stored file that a reader refused."""
    stage = item.get("stage")
    return stage in PARSE_STAGES or (stage == WEB_PAGE and item.get("raw_sha256") is not None)


def _other_failures(stats: dict[str, Any]) -> frozenset[str]:
    return frozenset(
        item["expression_native_id"]
        for item in stats.get("failed_documents") or ()
        if isinstance(item, dict)
        and not _of_a_reader(item)
        and isinstance(item.get("expression_native_id"), str)
    )


def _recorded(stats: dict[str, Any]) -> dict[str, frozenset[str]]:
    pairs: list[tuple[Any, Any]] = []
    for item in stats.get("failed_snapshots") or ():
        if isinstance(item, list) and len(item) == 2:
            pairs.append((item[0], item[1]))
    for item in stats.get("failed_documents") or ():
        if isinstance(item, dict) and _of_a_reader(item):
            pairs.append((item.get("expression_native_id"), item.get("raw_sha256")))
    recorded: dict[str, set[str]] = {}
    for expression, sha in pairs:
        if isinstance(expression, str) and isinstance(sha, str):
            recorded.setdefault(expression, set()).add(sha)
    return {expression: frozenset(shas) for expression, shas in recorded.items()}


def _named(stats: dict[str, Any]) -> dict[str, tuple[str, str | None]]:
    named: dict[str, tuple[str, str | None]] = {}
    for item in stats.get("failed_documents") or ():
        if not (isinstance(item, dict) and _of_a_reader(item)):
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


async def _staged_counts(env: RunEnvironment, run_id: int) -> dict[StagedItemKind, int]:
    """Run N's staged rows by kind (documents, withdrawals)."""
    async with env.session_factory() as session:
        rows = await session.execute(
            select(StagedItem.kind, func.count())
            .where(StagedItem.run_id == run_id)
            .group_by(StagedItem.kind)
        )
        return {kind: int(count) for kind, count in rows}


async def _staged_documents(env: RunEnvironment, run_id: int) -> int:
    return (await _staged_counts(env, run_id)).get(StagedItemKind.DOCUMENT, 0)


def _carried(stats: dict[str, Any], refused_pages: int) -> dict[str, int]:
    """Run N's failure counts at every stage other than parsing (fetch, integrity, ...),
    from `stats.failures`, as the health rules read them, without the pages read again."""
    failures = dict(stats.get("failures") or {})
    if refused_pages:
        failures[WEB_PAGE] -= refused_pages
    return {
        stage: int(count)
        for stage, count in sorted(failures.items())
        if stage not in PARSE_STAGES and isinstance(count, int) and count > 0
    }


def _carried_named(stats: dict[str, Any]) -> tuple[dict[str, Any], ...]:
    """The failures `stats.failed_documents` names at a stage other than parsing."""
    return tuple(
        item
        for item in stats.get("failed_documents") or ()
        if isinstance(item, dict) and isinstance(item.get("stage"), str) and not _of_a_reader(item)
    )


MAX_LISTED = 20
"""Later run ids a refusal names, at most."""


def _refuse_blocked_for_all(run_id: int, stats: dict[str, Any]) -> None:
    """`--all` never re-reads a run the source refused, whatever its stored verdict: its
    collection is incomplete, and only the owner opens a portal that refused, never by
    working around the block."""
    outcomes = stats.get("fetch_outcomes")
    blocked = outcomes.get("blocked", 0) if isinstance(outcomes, dict) else 0
    if isinstance(blocked, int) and blocked > 0:
        requests = "request" if blocked == 1 else "requests"
        msg = (
            f"run {run_id}: the source refused {blocked} {requests} ({REFUSED_BY}), "
            "so the run is incomplete and --all cannot re-read it. Never work "
            "around a block: `lawc rates` shows whether the portal is still closed, and only "
            "the owner opens it. Then collect the window again"
        )
        raise ReparseRefusedError(msg)


async def refuse_later_runs(
    env: RunEnvironment,
    key: str,
    past_id: int,
    source_id: int,
    window: tuple[str, str],
    *,
    own_run: bool = False,
    emits_withdrawals: bool = True,
) -> None:
    """Refuse a re-parse of run N (both modes) while a later run of the source could have
    withdrawn something it would publish. One coarse rule, closed on missing data.

    A later run is every run of the source with a higher id than run N: ids only
    increase, and run rows are written one at a time under the source's run lock
    (`run_source`), so id order is start order without trusting the database clock. A
    withdrawal of a work that was never published writes no tombstone
    (publish only counts it in `unknown_withdrawals`), and a quarantined or held run
    applies none of its withdrawals, so no row can be trusted to say what a later run
    withdrew. Each later run refuses unless it is finished and either withdrew nothing
    (`stats.withdrawn` is 0) or was published with every withdrawal tombstoned (verdict
    `publishable` and `stats.publish.unknown_withdrawals` exactly 0): a tombstoned
    work stays withdrawn, and publish refuses an older copy (`stale`). So it refuses:

    - a run still running, or one without a whole-number `stats.withdrawn` (unfinished,
      abandoned or failed before its stats were written): wait for it;
    - a run with `stats.withdrawn` above 0 that is not publishable, or whose
      `unknown_withdrawals` is missing or not 0: collect the window again.

    A source whose collector declares `emits_withdrawals = False` (eu_cellar) has nothing
    to withdraw, and a run that saw a withdrawal from it fails with the count recorded. So
    for `emits_withdrawals` false, a finished later run without a count (abandoned: its
    process died) withdrew nothing. One still running refuses as before.

    Run once before anything is written (`load_past_run`) and again under the source's
    run lock at the start of the re-parse's backfill (`own_run`), so no run can start
    between the check and the publish. There the re-parse's own run, which is running,
    is left out: it is the source's newest run, since every run row is written under
    that lock (`run_source`), so it is left out only while it is the newest and running.
    """
    withdrawn = Run.stats["withdrawn"]
    unknown = Run.stats["publish"]["unknown_withdrawals"]
    async with env.session_factory() as session:
        rows = (
            await session.execute(
                select(Run.id, Run.status, Run.finished_at, Run.verdict, withdrawn, unknown)
                .where(Run.source_id == source_id, Run.id > past_id)
                .order_by(Run.id)
            )
        ).all()
        newest = await session.scalar(select(func.max(Run.id)).where(Run.source_id == source_id))
    waiting: list[int] = []
    withdrew: list[int] = []
    for run_id, status, finished_at, verdict, count, unknown_count in rows:
        if own_run and run_id == newest and status is RunStatus.RUNNING:
            continue
        if status is RunStatus.RUNNING or finished_at is None:
            waiting.append(run_id)
        elif not _whole(count):
            if emits_withdrawals or count is not None:
                waiting.append(run_id)
        elif count > 0 and not (
            verdict is RunVerdict.PUBLISHABLE and _whole(unknown_count) and unknown_count == 0
        ):
            withdrew.append(run_id)
    if not waiting and not withdrew:
        return
    parts = []
    if waiting:
        parts.append(
            f"later run(s) {_ids(waiting)} of {key} are still running or recorded no "
            "withdrawal count: wait for them to finish"
        )
    if withdrew:
        parts.append(
            f"later run(s) {_ids(withdrew)} of {key} withdrew works and were not published "
            "with every withdrawal tombstoned (not publishable, or unknown withdrawals not "
            "0), so the re-parse could publish withdrawn text"
        )
    msg = (
        f"run {past_id}: {'; '.join(parts)}. Collect its window again: "
        f"`lawc backfill {key} --from {window[0]} --to {window[1]}`"
    )
    raise ReparseRefusedError(msg)


def _refuse_own_withdrawals(
    key: str,
    run_id: int,
    verdict: RunVerdict | None,
    stats: dict[str, Any],
    window: tuple[str, str],
) -> None:
    """Run N's own withdrawals, by `refuse_later_runs`'s rule (both modes): a re-parse
    re-stages none of them, so they must all be tombstoned already (run N publishable,
    `unknown_withdrawals` exactly 0) or there must be none. A quarantined, held or
    unjudged run applied none, and a failure the source withdrew within the window would
    publish withdrawn text. A missing `withdrawn` count refuses too."""
    count = stats.get("withdrawn")
    publish = stats.get("publish")
    unknown = publish.get("unknown_withdrawals") if isinstance(publish, dict) else None
    tombstoned = verdict is RunVerdict.PUBLISHABLE and _whole(unknown) and unknown == 0
    if _whole(count) and (count == 0 or tombstoned):
        return
    seen = f"withdrew {count} work(s)" if _whole(count) else "recorded no withdrawal count"
    msg = (
        f"run {run_id} {seen}, and they are not all tombstoned (it is not publishable, or "
        "its unknown withdrawals are not 0): a re-parse re-stages no withdrawal, so it "
        f"could publish withdrawn text. Collect its window again: `lawc backfill {key} "
        f"--from {window[0]} --to {window[1]}`"
    )
    raise ReparseRefusedError(msg)


def _whole(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _ids(run_ids: list[int]) -> str:
    named = ", ".join(str(run_id) for run_id in run_ids[:MAX_LISTED])
    more = len(run_ids) - MAX_LISTED
    return f"{named} and {more} more" if more > 0 else named


def _refuse_verdict_for_all(
    source: RegisteredSource, run_id: int, verdict: RunVerdict | None, window: list[str]
) -> None:
    """`--all` re-reads a quarantined run only; any other verdict has its own command."""
    if verdict is RunVerdict.QUARANTINED:
        return
    key = source.key
    if verdict is RunVerdict.PUBLISHABLE:
        msg = (
            f"run {run_id} is publishable: its good documents are published already, and "
            f"--all re-reads a quarantined run only. `lawc reparse {key} --run {run_id}` "
            "(without --all) re-parses its parse failures"
        )
    elif verdict is RunVerdict.HELD:
        msg = (
            f"run {run_id} is held for review, not quarantined: `lawc release {run_id}` "
            f"publishes it, and `lawc reparse {key} --run {run_id}` (without --all) then "
            "re-parses its parse failures"
        )
    elif verdict is RunVerdict.BLOCKED:
        msg = (
            f"run {run_id} is blocked: the source refused it, so its collection is "
            f"incomplete and --all cannot re-read it. Once the owner has opened the portal "
            "(`lawc rates` shows which are closed), collect its window again: "
            f"`lawc backfill {key} --from {window[0]} --to {window[1]}`"
        )
    else:
        msg = (
            f"run {run_id} has no verdict (its publish has not run, or died): "
            f"`lawc publish {run_id}` judges and publishes it; --all re-reads a "
            "quarantined run only"
        )
    raise ReparseRefusedError(msg)


async def load_past_run(
    env: RunEnvironment, source: RegisteredSource, run_id: int, *, all_documents: bool = False
) -> PastRun:
    """Run N as a re-parse needs it; ReparseRefusedError when it cannot be re-parsed.

    `all_documents` (`--all`) adds its own refusals: a run that is not quarantined, one
    whose parse failures `failed_snapshots` does not name completely, and one that holds
    fewer (or more) staged document rows than it parsed. It accepts a run without parse
    failures (its other failures are carried), and refuses one that staged a withdrawal."""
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
    if kept_copies(stats):
        msg = f"run {run_id} cannot be parsed again: {what_to_do(source.key)}"
        raise ReparseRefusedError(msg)
    if (reading := stats.get(READ_COPIES)) is not None:
        msg = (
            f"run {run_id} read the daily copy of {reading['day']}, not a window of the portal's. "
            f"`lawc read-copies {source.key} --day {reading['day']}` reads that copy again, as "
            "long as it is not published"
        )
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
    if stats.get("works") is not None:
        msg = (
            f"run {run_id} collected named works, not a window, so its discovery cannot be "
            f"replayed from storage. Collect the works again: `lawc backfill {source.key} "
            f"--route {stats.get('route')} --works ID`, with the ids in the run's stats"
        )
        raise ReparseRefusedError(msg)
    if CORRECTS in stats:
        msg = (
            f"run {run_id} is a correction of published documents: name them again with "
            f"`lawc reparse {source.key} --expressions FILE`"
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
    refused_pages = _refused_pages(stats, parse_failures)
    parse_failures += refused_pages
    complete = _complete(stats, parse_failures)
    if all_documents:
        _refuse_blocked_for_all(run_id, stats)
        _refuse_verdict_for_all(source, run_id, run.verdict, window)
        if parse_failures and not complete:
            named = stats.get("failed_snapshots")
            count = len(named) if isinstance(named, list) else 0
            # Past the cap nothing tells how many more of the web pages a reader refused.
            least = "at least " if count >= MAX_FAILED_SNAPSHOTS else ""
            msg = (
                f"run {run_id} has {least}{parse_failures} parse failures, and its "
                f"failed_snapshots names {count} of them (a run from before W38, or past "
                f"the {MAX_FAILED_SNAPSHOTS:,} cap): --all needs every failure named. "
                f"`lawc reparse {source.key} --run {run_id}` (without --all) re-parses its "
                "failures by elimination; or collect its window again"
            )
            raise ReparseRefusedError(msg)
        counts = await _staged_counts(env, run.id)
        withdrawals = counts.get(StagedItemKind.WITHDRAWAL, 0)
        if withdrawals:
            msg = (
                f"run {run_id} staged {withdrawals} withdrawal(s): --all re-stages its "
                "documents, and a document the source withdrew within the window would "
                "come back without its withdrawal, publishing withdrawn text. Collect its "
                f"window again: `lawc backfill {source.key} --from {window[0]} --to "
                f"{window[1]}`"
            )
            raise ReparseRefusedError(msg)
        staged = counts.get(StagedItemKind.DOCUMENT, 0)
        if staged != run.parsed_count:
            msg = (
                f"run {run_id} holds {staged} staged documents for the {run.parsed_count} it "
                "parsed (the staging retention, or a hand delete, removed some): --all "
                "re-reads every document from its staged rows, so it cannot re-read this "
                "run. Collect its window again instead"
            )
            raise ReparseRefusedError(msg)
    elif parse_failures == 0:
        msg = f"run {run_id} has no parse failures: nothing to re-parse"
        raise ReparseRefusedError(msg)
    elif not complete and run.verdict is not RunVerdict.PUBLISHABLE:
        # By elimination, run N's good documents are skipped by their staged rows only:
        # they were never published. Once the retention has deleted some, they would be
        # re-parsed and published as if they were failures.
        staged = await _staged_documents(env, run.id)
        if staged < run.parsed_count:
            verdict = run.verdict.value if run.verdict is not None else "no verdict"
            msg = (
                f"run {run_id} ({verdict}) kept {staged} of its {run.parsed_count} "
                "staged documents: the staging retention has deleted the rest, and without "
                "them a re-parse by elimination cannot tell its good documents from its "
                "failures. Collect its window again instead"
            )
            raise ReparseRefusedError(msg)
    _refuse_own_withdrawals(source.key, run.id, run.verdict, stats, (window[0], window[1]))
    await refuse_later_runs(
        env,
        source.key,
        run.id,
        run.source_id,
        (window[0], window[1]),
        emits_withdrawals=source.collector_class.emits_withdrawals,
    )
    recorded = _recorded(stats)
    return PastRun(
        id=run.id,
        source_id=run.source_id,
        started_at=run.started_at,
        finished_at=run.finished_at,
        route=_backfill_route(source, run_id, stats.get("route")),
        window=(date.fromisoformat(window[0]), date.fromisoformat(window[1])),
        parse_failures=parse_failures,
        recorded=recorded,
        complete=complete,
        other_failures=_other_failures(stats),
        named=_named(stats),
        all_documents=all_documents,
        carried=_carried(stats, refused_pages) if all_documents else {},
        carried_named=_carried_named(stats) if all_documents else (),
        staged_rows=run.parsed_count if all_documents else 0,
        versions=tuple(
            entry
            for entry in stats.get("failed_versions") or ()
            if all_documents or entry[0] in recorded
        ),
    )


# --- storage as the network -------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class _Stored:
    sha256: str
    blob_key: str
    media_type: str | None
    created_at: datetime


def _stored_under(request: httpx2.Request) -> str:
    """The key of the request's stored state, or NotStoredError for one that never has any."""
    url = str(request.url)
    if request.method == "GET":
        return request_key(url)
    if request.method != "POST":
        msg = f"a re-parse sends no requests; refusing {request.method} {url}"
        raise NotStoredError(msg)
    try:
        return request_key(url, json.loads(request.content))
    except ValueError as error:
        msg = f"no stored response for POST {url}: its body is no JSON"
        raise NotStoredError(msg) from error


class StoredResponses(httpx2.AsyncBaseTransport):
    """An HTTP transport that answers a GET with the body stored for its exact URL, and a
    POST with the one stored for its URL and its JSON body (`lawc.fetch.request_key`).

    The stored body is `fetch_state(source, url).raw_sha256`'s blob, with its
    `raw_snapshot` media type. Any other method, a request without a stored body, or a blob
    missing from the store raises NotStoredError: nothing is ever sent anywhere. A body
    stored, or a URL fetched, after `not_after` (run N's finish) is still served, and
    counted in `newer` (the first `MAX_NAMED` URLs named in `newer_urls`).

    While a document is fetched through its collector's own `fetch` (`pinned`), its URL
    is answered with the raw file run N recorded instead, and every other URL is a
    companion of the document (nl_op's `metadata.xml`): served from `fetch_state` as
    above, but counted in `companion_served` and `companion_newer`, apart from
    discovery's. Two different requests to the document's URL raise NotStoredError: run N
    did not record which of the two its file answers.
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
        # One pin for the whole transport, not one per request: safe only because a run
        # handles its documents one at a time (`_Tally.handle` awaits each fetch before
        # discovery yields the next reference), so no other fetch, and no discovery
        # request, runs while a pin is set. Concurrent fetches would need a pin per task.
        self._pin: tuple[str, _Stored] | None = None
        self._pin_asked: str | None = None
        self.served = 0
        self.newer = 0
        self.newer_urls: list[str] = []
        self.companion_served = 0
        self.companion_newer = 0
        self.companion_newer_urls: list[str] = []

    @contextmanager
    def pinned(self, url: str, stored: _Stored) -> Iterator[None]:
        """Answer `url` with `stored`'s bytes, and count every other URL as a companion,
        until the block ends."""
        self._pin, self._pin_asked = (str(httpx2.URL(url)), stored), None
        try:
            yield
        finally:
            self._pin = None

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        url, key = str(request.url), _stored_under(request)
        if self._pin is not None and url == self._pin[0]:
            stored = self._pin[1]
            if self._pin_asked not in (None, key):
                msg = (
                    f"two different requests went to {url} for one document, and the run did not "
                    "record which of them its file answers"
                )
                raise NotStoredError(msg)
            self._pin_asked = key
            try:
                body = await self._store.get(stored.sha256)
            except BlobNotFoundError as error:
                msg = f"the recorded raw file for {url} ({stored.sha256}) is not in the blob store"
                raise NotStoredError(msg) from error
            headers = {"Content-Type": stored.media_type} if stored.media_type else {}
            if (modified := await self.last_modified(key, stored.sha256)) is not None:
                headers["Last-Modified"] = modified
            return httpx2.Response(200, content=body, headers=headers, request=request)
        companion = self._pin is not None
        async with self._sessions() as session:
            row = (
                await session.execute(
                    select(
                        RawSnapshotRow.sha256,
                        FetchState.last_fetched_at,
                        RawSnapshotRow.media_type,
                        RawSnapshotRow.created_at,
                        FetchState.last_modified,
                    )
                    .join(RawSnapshotRow, RawSnapshotRow.sha256 == FetchState.raw_sha256)
                    .where(FetchState.source_id == self._source_id, FetchState.url == key)
                )
            ).one_or_none()
        if row is None:
            msg = f"no stored response for {key}; a re-parse sends no requests"
            raise NotStoredError(msg)
        sha256, fetched_at, media_type, created_at, last_modified = row
        try:
            body = await self._store.get(sha256)
        except BlobNotFoundError as error:
            msg = f"the stored response for {key} ({sha256}) is not in the blob store"
            raise NotStoredError(msg) from error
        if fetched_at > self._not_after or created_at > self._not_after:
            if companion:
                self.companion_newer += 1
                if len(self.companion_newer_urls) < MAX_NAMED:
                    self.companion_newer_urls.append(key)
            else:
                self.newer += 1
                if len(self.newer_urls) < MAX_NAMED:
                    self.newer_urls.append(key)
        if companion:
            self.companion_served += 1
        else:
            self.served += 1
        headers = {"Content-Type": media_type} if media_type else {}
        if last_modified is not None:  # the header the fetch that stored this body saw
            headers["Last-Modified"] = last_modified
        return httpx2.Response(200, content=body, headers=headers, request=request)

    async def last_modified(self, key: str, sha256: str) -> str | None:
        """The `Last-Modified` header the source sent with `sha256` for the request `key`, from
        `fetch_state`; None when that row now names another file (a later fetch) or the
        source sent none. The fetch layer takes `source_last_modified` from this header."""
        async with self._sessions() as session:
            modified: str | None = await session.scalar(
                select(FetchState.last_modified).where(
                    FetchState.source_id == self._source_id,
                    FetchState.url == key,
                    FetchState.raw_sha256 == sha256,
                )
            )
        return modified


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
class _StagedFile:
    """What `--all` needs to rebuild a staged document's raw snapshot as run N had it."""

    item_id: int
    sha256: str
    stored: bool
    """The `raw_snapshot` row exists (the foreign key says it must)."""
    blob_key: str | None
    media_type: str | None
    source_url: str
    retrieved_at: datetime
    integrity: Integrity
    mismatch: IntegrityMismatch | None
    source_last_modified: str | None


def _integrity(
    record: object,
) -> tuple[Integrity, IntegrityMismatch | None, str | None]:
    """The raw snapshot's integrity, back from the record `with_integrity` stored
    (`RawSnapshot.integrity_record`): `with_integrity` then writes the same record again."""
    if not isinstance(record, dict):
        return Integrity.NONE, None, None
    integrity = Integrity(str(record.get("status")))
    if record.get("algorithm") is None:
        return integrity, None, None
    mismatch = IntegrityMismatch(
        algorithm=str(record["algorithm"]),
        declared_hash=str(record["declared_hash"]),
        served_hash=str(record["served_hash"]),
        declared_size=int(record["declared_size"]),
        served_size=int(record["served_size"]),
    )
    modified = record.get("source_last_modified")
    return integrity, mismatch, modified if isinstance(modified, str) else None


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def fetches_companions(inner: BaseCollector) -> bool:
    """A collector whose own `fetch` may read more than the document's URL (nl_op), and
    that pairs by recorded hash only: its failures are re-fetched through that `fetch`."""
    return (
        not isinstance(inner, PairsStoredSnapshots) and type(inner).fetch is not BaseCollector.fetch
    )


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
    from_staged: int = 0
    staged_missing: int = 0
    carried_counts: dict[str, int] = field(default_factory=dict)
    carried_documents: list[str] = field(default_factory=list)
    _carried: dict[
        tuple[str, str, str | None, str | None, str | None], DocumentUnavailableError
    ] = field(default_factory=dict)
    failures_already_staged: int = 0
    _pending: dict[tuple[str, str, str | None, str | None, str | None], _StagedFile] = field(
        default_factory=dict
    )
    _staged_expressions: set[str] = field(default_factory=set)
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
        """`all`: every document (`--all`); `recorded`: run N named every parse failure;
        `key`: by elimination."""
        if self.past.all_documents:
            return "all"
        return "recorded" if self.past.complete else "key"

    async def staged(self) -> AsyncIterator[DocRef]:
        """`--all`: run N's staged documents, as run N's fetch left their references.

        Read by keyset on `(run_id, id)`, `STAGED_BATCH` rows a query, only the columns
        needed (the reference, the hash, and the staged document's `retrieved_at`,
        `source_url` and integrity record, not the whole document). Each reference's file
        waits in `_pending` until `staged_snapshot` takes it, so at most a batch is held.
        A run that staged a withdrawal is refused before it starts."""
        expression = StagedItem.document["expression"]
        last = 0
        while True:
            async with self.env.session_factory() as session:
                rows = (
                    await session.execute(
                        select(
                            StagedItem.id,
                            StagedItem.kind,
                            StagedItem.ref,
                            StagedItem.raw_sha256,
                            expression["retrieved_at"].astext.label("retrieved_at"),
                            expression["source_url"].astext.label("source_url"),
                            expression["metadata"]["integrity"].label("integrity"),
                            RawSnapshotRow.sha256.label("stored"),
                            RawSnapshotRow.blob_key,
                            RawSnapshotRow.media_type,
                        )
                        .outerjoin(RawSnapshotRow, RawSnapshotRow.sha256 == StagedItem.raw_sha256)
                        .where(StagedItem.run_id == self.past.id, StagedItem.id > last)
                        .order_by(StagedItem.id)
                        .limit(STAGED_BATCH)
                    )
                ).all()
            if not rows:
                return
            last = rows[-1].id
            for row in rows:
                if row.kind is StagedItemKind.WITHDRAWAL:  # refused before the run
                    msg = f"run {self.past.id} staged a withdrawal (item {row.id})"
                    raise CollectorError(msg)
                ref = DocRef.model_validate(row.ref)
                if not (isinstance(row.retrieved_at, str) and row.raw_sha256):
                    msg = f"staged item {row.id} of run {self.past.id} has no retrieved_at or file"
                    raise CollectorError(msg)
                integrity, mismatch, modified = _integrity(row.integrity)
                self._pending[ref.dedup_key] = _StagedFile(
                    item_id=row.id,
                    sha256=row.raw_sha256,
                    stored=row.stored is not None,
                    blob_key=row.blob_key,
                    media_type=row.media_type,
                    source_url=row.source_url or ref.url or "",
                    retrieved_at=_utc(datetime.fromisoformat(row.retrieved_at)),
                    integrity=integrity,
                    mismatch=mismatch,
                    source_last_modified=modified,
                )
                if ref.expression_native_id is not None:
                    self._staged_expressions.add(ref.expression_native_id)
                yield ref
            del rows

    def carried(self) -> list[DocRef]:
        """`--all`: run N's failures at every stage other than parsing, carried into the new
        run. Each comes back as a reference whose fetch fails at its original stage
        (`carried_failure`), so the run counts it in `failures` as run N did and the
        health rules judge the same fetch and integrity rates over the same denominator
        (documents fetched plus fetch failures). A failure run N named in
        `failed_documents` keeps its work and expression ids, URL, language (when named)
        and reason, so two failures of one expression at different URLs stay two, as
        their keys were unique in run N. The rest (past run N's first 50), and a named
        failure whose key `failed_documents` cannot tell from an earlier one (it records
        no language), get a unique placeholder id: no failure is ever dropped. A carried
        reference is told apart by `is_carried` before any other fetch."""
        named: dict[str, list[dict[str, Any]]] = {}
        for entry in self.past.carried_named:
            named.setdefault(entry["stage"], []).append(entry)
        refs: list[DocRef] = []
        for stage, count in self.past.carried.items():
            items = named.get(stage, [])
            for number in range(count):
                placeholder = f"run-{self.past.id}-{stage}-{number + 1}"
                item: dict[str, Any] | None = items[number] if number < len(items) else None
                ref: DocRef | None = None
                if item is not None and isinstance(item.get("native_id"), str):
                    expression, url, language = (
                        item.get(key) for key in ("expression_native_id", "url", "language")
                    )
                    ref = DocRef.model_construct(
                        native_id=item["native_id"],
                        url=url if isinstance(url, str) else None,
                        expression_native_id=expression if isinstance(expression, str) else None,
                        language=language if isinstance(language, str) else None,
                    )
                    reason = (
                        f"carried from run {self.past.id}, which failed it at {stage} "
                        f"({item.get('url')}): {item.get('reason')}"
                    )
                    if ref.dedup_key in self._carried:
                        ref = None  # not told apart by what run N named: a placeholder
                        reason = f"{reason} (carried as {placeholder})"
                else:
                    reason = (
                        f"carried from run {self.past.id}, which failed a document at {stage} "
                        "(not named: a run names only its first 50 failures)"
                    )
                if ref is None:
                    ref = DocRef.model_construct(native_id=placeholder, url=None)
                self._carried[ref.dedup_key] = DocumentUnavailableError(stage, reason)
                self.carried_counts[stage] = self.carried_counts.get(stage, 0) + 1
                if len(self.carried_documents) < MAX_NAMED:
                    self.carried_documents.append(ref.native_id)
                refs.append(ref)
        return refs

    def is_carried(self, ref: DocRef) -> bool:
        return ref.dedup_key in self._carried

    def carried_failure(self, ref: DocRef) -> DocumentUnavailableError:
        return self._carried[ref.dedup_key]

    def is_staged(self, ref: DocRef) -> bool:
        return ref.dedup_key in self._pending

    async def staged_snapshot(self, ref: DocRef) -> RawSnapshot:
        """A staged document's raw snapshot, exactly as run N parsed it: the stored bytes,
        its staged reference, `retrieved_at`, source URL and integrity. A file missing from
        storage is a `snapshot_missing` failure, counted in `staged_missing`."""
        staged = self._pending.pop(ref.dedup_key)
        try:
            if not staged.stored:
                raise BlobNotFoundError(staged.sha256)
            body = await self.env.blobstore.get(staged.sha256)
        except BlobNotFoundError:
            self.staged_missing += 1
            reason = (
                f"run {self.past.id} staged it (item {staged.item_id}) from raw file "
                f"{staged.sha256}, which is not stored"
            )
            raise DocumentUnavailableError(SNAPSHOT_MISSING, reason) from None
        self.from_staged += 1
        return RawSnapshot.from_bytes(
            ref,
            body,
            source_url=staged.source_url,
            retrieved_at=staged.retrieved_at,
            media_type=staged.media_type,
            blob_key=staged.blob_key,
            integrity=staged.integrity,
            mismatch=staged.mismatch,
            source_last_modified=staged.source_last_modified,
        )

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
        if recorded and expression is not None and expression in self._staged_expressions:
            # --all read this expression from run N's staging already
            self._accounted.add(expression)
            self.failures_already_staged += 1
            return False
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
        fetch layer). With `--all`, a recorded failure whose expression was read from
        run N's staging is not lost, whether or not the replay listed it: it counts in
        `failures_already_staged` instead."""
        already = (set(self.past.recorded) & self._staged_expressions) - self._accounted
        self.failures_already_staged += len(already)
        self._accounted |= already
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
            if fetches_companions(inner):
                return await self._fetch_pinned(inner, ref, stored)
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
        paired = pairs.stored_snapshot_ref(ref, body) if pairs is not None else ref
        # The fetch layer's own check, as a fresh fetch of the URL would run it: a hash
        # that differs with the size (or no size) declared raises HashMismatchError, which
        # the run counts as `hash_mismatch`; a stale declaration comes out `unverified`.
        checked = verify_body(ref.url or "", body, paired.expected_digests())
        if how == "by_key":
            self.by_key += 1
        else:
            self.by_recorded_hash += 1
        retrieved_at = stored.created_at
        if retrieved_at.tzinfo is None:  # pragma: no cover - the column has a timezone
            retrieved_at = retrieved_at.replace(tzinfo=UTC)
        return RawSnapshot.from_bytes(
            paired,
            body,
            source_url=ref.url or "",
            retrieved_at=retrieved_at,
            media_type=stored.media_type,
            blob_key=stored.blob_key,
            integrity=checked.integrity,
            mismatch=checked.mismatch,
            source_last_modified=(
                await self.transport.last_modified(str(httpx2.URL(ref.url)), stored.sha256)
                if ref.url
                else None
            ),
        )

    async def _fetch_pinned(
        self, inner: BaseCollector, ref: DocRef, stored: _Stored
    ) -> RawSnapshot:
        """The failure through the collector's own `fetch`, its URL answered with the file
        run N recorded and its companions from `fetch_state`; `retrieved_at` set back to
        the file's `raw_snapshot.created_at` (the fetch stamps "now", which would make
        this copy look newer than versions published since)."""
        if await self.env.blobstore.head(stored.sha256) is None:
            reason = f"raw file {stored.sha256} is not in the blob store"
            raise self._unavailable(ref, SNAPSHOT_MISSING, reason)
        with self.transport.pinned(ref.url or "", stored):
            raw = await inner.fetch(ref)
        if raw.sha256 != stored.sha256:
            reason = (
                f"{inner.config.key}'s fetch read {raw.sha256}, not the raw file run "
                f"{self.past.id} recorded ({stored.sha256}) at {ref.url}"
            )
            raise self._unavailable(ref, SNAPSHOT_MISSING, reason)
        self.by_recorded_hash += 1
        return replace(raw, retrieved_at=_utc(stored.created_at))

    def stats(self) -> dict[str, Any]:
        """The keys a re-parse adds to its run's `stats`. `--all` adds its own counts, and
        the companion counts appear with `--all` or once a companion URL was read."""
        reparse = self._w38_stats()
        if self.past.all_documents:
            reparse |= {
                "from_staged": self.from_staged,
                "staged_missing": self.staged_missing,
                "carried_failures": {
                    "count": sum(self.carried_counts.values()),
                    "stages": dict(self.carried_counts),
                    "documents": self.carried_documents,
                },
                "failures_already_staged": self.failures_already_staged,
            }
        if self.past.all_documents or self.transport.companion_served:
            reparse |= {
                "companion_served": self.transport.companion_served,
                "companion_newer_than_run": {
                    "count": self.transport.companion_newer,
                    "urls": self.transport.companion_newer_urls,
                },
            }
        if self.past.versions:
            reparse["failed_versions"] = list(self.past.versions)
        return {REPARSE_OF: self.past.id, "reparse": reparse}

    def _w38_stats(self) -> dict[str, Any]:
        return {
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
        """The pipeline's summary plus `reparse_of` and `reparse`, as JSON values. Of the
        versions taken over it gives the number: there may be thousands."""
        summary = {**self.pipeline.summary(), **self.reparse}
        reparse = summary.get("reparse") or {}
        if versions := reparse.get("failed_versions"):
            summary["reparse"] = {**reparse, "failed_versions": len(versions)}
        return summary


class StoredDocuments(BaseCollector):
    """The source's collector, re-parsing from storage: its backfill yields, with `--all`,
    run N's staged documents first (`ReparsePlan.staged`); then, when run N has parse
    failures, those still to do (`ReparsePlan.wanted`) and those it did not rediscover
    (`ReparsePlan.lost`); then, with `--all`, run N's other failures, carried
    (`ReparsePlan.carried`). Its fetch reads the stored file (or fails a carried one at
    its stage), its parse is the real one."""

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
        # under the source's run lock now: no run can start before the publish ends
        past = self.plan.past
        await refuse_later_runs(
            self.plan.env,
            self.config.key,
            past.id,
            past.source_id,
            (past.window[0].isoformat(), past.window[1].isoformat()),
            own_run=True,
            emits_withdrawals=self.inner.emits_withdrawals,
        )
        if self.plan.past.all_documents:
            rows = 0
            async for ref in self.plan.staged():
                rows += 1
                yield ref
            if rows != past.staged_rows:  # a delete while the re-parse ran: fail, not part
                msg = (
                    f"run {past.id} held {past.staged_rows} staged documents when the "
                    f"re-parse began and {rows} now: rows were deleted during the re-parse. "
                    "Collect its window again"
                )
                raise ReparseStorageError(msg)
        if self.plan.past.parse_failures or not self.plan.past.all_documents:
            await self.plan.prepare(self.inner)
            async for ref in self.inner.backfill(start, end, route=route):
                if self.plan.wanted(ref):
                    yield ref
            for ref in self.plan.lost():
                yield ref
        if self.plan.past.all_documents:
            for ref in self.plan.carried():
                yield ref

    def version_of(self, ref: DocRef) -> KnownVersion | None:
        return self.inner.version_of(ref)

    async def fetch(self, ref: DocRef) -> RawSnapshot:
        if self.plan.is_carried(ref):
            raise self.plan.carried_failure(ref)
        if self.plan.is_staged(ref):
            return await self.plan.staged_snapshot(ref)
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
    all_documents: bool = False,
) -> ReparseOutcome:
    """Re-parse run `run_id`'s parse failures from storage as a new run of `source`;
    with `all_documents` (`--all`), every document of the quarantined run.

    Raises ReparseRefusedError before anything is written when the run cannot be
    re-parsed, and what `run_pipeline` raises (SourceBusyError while another run of the
    source holds its lock). `verdicts` is `run_pipeline`'s (default: the health rules).
    """
    past = await load_past_run(env, source, run_id, all_documents=all_documents)
    transport = StoredResponses(
        env.session_factory, past.source_id, env.blobstore, past.finished_at
    )
    plan = ReparsePlan(env=env, past=past, transport=transport)
    replay = replace(
        env,
        blobstore=ReadOnlyBlobStore(env.blobstore),
        transport=transport,
        clock=VirtualClock(),  # no source to pace for
        sends_nothing=True,
        fetch_state_store=NoFetchState(),
        fetch_metrics=FetchMetrics(CollectorRegistry()),  # never on /metrics
        extra_stats=plan.stats,
    )
    wrapped = _ReparseSource(
        **{item.name: getattr(source, item.name) for item in fields(source)}, plan=plan
    )
    log.info(
        "re-parsing run %d of %s from storage (%s)",
        past.id,
        source.key,
        "every document" if all_documents else "its parse failures",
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
    "MAX_LISTED",
    "MAX_NAMED",
    "NOT_REDISCOVERED",
    "REPARSE_OF",
    "SNAPSHOT_AMBIGUOUS",
    "SNAPSHOT_MISSING",
    "STAGED_BATCH",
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
    "refuse_later_runs",
    "reparse_run",
]
