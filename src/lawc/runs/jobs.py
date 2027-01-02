"""The procrastinate app: the run task, one periodic job per enabled source, the locks.

- `lawc.run_source` runs a source on request (`lawc run --defer`, a fallback route the
  healer asks for, a backfill).
- `lawc.scheduled_run` is registered once per enabled source as a periodic job, with
  the source's cron and timezone from `source.toml` (`periodic_id` is the source key).
- Every run job of a source carries procrastinate's `lock` `lawc.run:<key>`, so no two
  run jobs of one source are ever `doing` at once: a second worker leaves the job
  waiting. The same string is the `queueing_lock`, so at most one more waits. Inside
  the job, `run_source` takes the source's advisory lock as well, which also keeps a
  job and an inline `lawc run` apart.
- Every job goes through the pipeline (`lawc.pipeline.run_pipeline`): the run is
  staged, judged by the app's `VerdictProvider` and published only if `publishable`.
- A run cut short by a stopping worker (SIGTERM, then
  `LAWC_WORKER_SHUTDOWN_GRACE_SECONDS`) is closed `cancelled`, and the job queues the
  same run again as a new job before it ends `aborted`: a deploy is not a stall.
- The webhook tasks (`lawc.webhooks.jobs`: deliveries on queue `webhooks`, the
  dispatcher on `webhook-dispatch`) are registered too; the dispatcher runs every minute
  when the app is given a webhook runtime (docs/webhooks.md).
- The healer's tasks (W12, docs/repair-agent.md §9.1) are registered too. Given a
  healer runtime, the app's `HealthEvaluator` gets an `on_triage` hook that only queues
  `lawc.healer.triage` (queue `healer-triage`) with the decision: the hook runs inside
  the publish transaction, and procrastinate's insert commits on its own connection, so
  the job acts only on the run's stored verdict. It waits while that is NULL, and skips
  a decision the stored verdict does not match (the publish failed closed). It then
  moves the incident, queues a bounded retry or fallback-route run, and, with the healer
  enabled, queues `lawc.healer.heal` (queue `healer`) for an `open` or `unhealed`
  incident. Neither healer task takes a run's lock.
- `lawc.run_again` (W77, queue `healer-triage`) queues a daily run that got too little once
  more, three hours later.
- The worker's housekeeping (W18), on the `healer-triage` queue, scheduled when the app
  is given a `Maintenance`: `lawc.recover_stalled_jobs` every five minutes retries once,
  then fails, a job whose worker died with it `doing` (`recover_stalled_jobs`), so a run
  job's lock is released; `lawc.prune_staged_items` every hour deletes a bounded number
  of the staged items of finished runs past the retention (`prune_staged_items`), and the
  texts of the repair agent's old sessions (`lawc.healer.record.delete_old_texts`). Not on
  `runs`: its one slot can hold a run for an hour, and recovery must not wait behind the
  run it is there to recover.
- After the stalled jobs, the same five-minute job finds the runs whose publish died
  (W26, `find_dead_publishes`: `succeeded`, no verdict, staged items, and nothing still
  at them) and queues `lawc.publish_run` for each, on `runs` under the source's `lock`,
  which publishes it again (`lawc.pipeline.service.republish_run`), a bounded number of
  times, then quarantines it.

procrastinate keeps its jobs in Postgres (ADR-0003); migration 0002 creates its tables.
"""

import asyncio
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from functools import partial
from typing import Any, NamedTuple, Protocol

from procrastinate import App, JobContext, PsycopgConnector
from procrastinate.exceptions import AlreadyEnqueued, ConnectorException
from procrastinate.job_context import AbortReason
from procrastinate.jobs import Status
from prometheus_client import Counter as PromCounter
from sqlalchemy import (
    BigInteger,
    ColumnElement,
    Text,
    cast,
    column,
    delete,
    exists,
    func,
    or_,
    select,
    table,
)
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import InstrumentedAttribute

from lawc.blobstore import BlobStore
from lawc.collectors.base import Route
from lawc.collectors.registry import RegisteredSource, Registry, UnknownSourceError
from lawc.config import Settings, get_settings
from lawc.db.models import Run, RunKind, RunStatus, RunVerdict, Source
from lawc.db.models.fetch import FetchHost
from lawc.db.models.staging import StagedItem
from lawc.digest.jobs import DigestFactory
from lawc.digest.jobs import register as register_digest
from lawc.healer.incidents import (
    IncidentRecord,
    IncidentState,
    IncidentTracker,
    SqlIncidentStore,
    StaleIncidentError,
)
from lawc.healer.record import delete_old_texts
from lawc.health import HealthEvaluator
from lawc.health.checks import Check
from lawc.health.triage import Action, TriageDecision
from lawc.pipeline import VerdictProvider, default_verdict_provider, run_pipeline
from lawc.pipeline.service import republish_run
from lawc.pipeline.staging import staging_cutoff, staging_retention
from lawc.runs.cancel import RunCancelledError
from lawc.runs.collect_only import TURN, NextTurn, again_in, collect, next_turn
from lawc.runs.copies import COPIES
from lawc.runs.locking import RUN_LOCK_CLASS, SourceBusyError
from lawc.runs.service import AGAIN_AFTER, SHORT, RunEnvironment, discovery_start
from lawc.topics.jobs import TopicsRuntime
from lawc.topics.jobs import register as register_topics
from lawc.webhooks.jobs import RuntimeFactory
from lawc.webhooks.jobs import register as register_webhooks

log = logging.getLogger("lawc.runs.jobs")

QUEUE = "runs"
RUN_TASK = "lawc.run_source"
SCHEDULED_TASK = "lawc.scheduled_run"
PUBLISH_TASK = "lawc.publish_run"
"""Publishes again a run whose publish died (W26), on `runs` under the source's lock."""

DEAD_PUBLISHES = PromCounter(
    "lawc_runs_dead_publishes",
    "Runs whose publish died, queued by the maintenance job to be published again.",
    ["source"],
)

AGAIN_TASK = "lawc.run_again"
"""Queues a run that got too little once more, when its wait is over. The wait is not the run
job's: a waiting job holds the source's lock, and would hold up a publish of the source."""

TRIAGE_QUEUE = "healer-triage"
HEAL_QUEUE = "healer"
TRIAGE_TASK = "lawc.healer.triage"
HEAL_TASK = "lawc.healer.heal"
FIRST_CHECK_SECONDS = 5
"""The triage job's first look waits this long: the publish usually commits by then."""
VERDICT_WAIT_SECONDS = 30
"""How long the triage job waits before it looks again for a verdict still NULL."""
VERDICT_CHECKS = 20
"""How often it looks (about ten minutes) before it takes the publish as rolled back."""
ESCALATE_AT = 2
"""Quarantined runs in the window at which a retry becomes a fallback: the first run's
retry, on the same route, has failed too."""
SHORT_RETRY_SECONDS = 3 * 60 * 60
"""How long after a daily run that got too little the same run is made once more. On
2026-12-30 the EU's list was short for hours."""
HEALABLE = (IncidentState.OPEN, IncidentState.UNHEALED)

# The worker's housekeeping (W18). Both run on the triage queue: short jobs, and a worker
# that a run (up to an hour) or a heal session never holds up. Not `runs`: its one slot
# can hold a run for an hour, and recovery must not wait behind the run it recovers.
MAINTENANCE_QUEUE = TRIAGE_QUEUE
STALLED_TASK = "lawc.recover_stalled_jobs"
STALLED_CRON = "*/5 * * * *"
STALLED_RETRIES = 1
"""A stalled job goes back to `todo` this many times; one that stalls again is failed."""
RETENTION_TASK = "lawc.prune_staged_items"
RETENTION_CRON = "17 * * * *"
"""Every hour: a backlog (a backfill's) is worked off a bounded slice at a time."""
RETENTION_BATCH = 1000
"""Staged items deleted per transaction, so no delete holds its locks for long."""
RETENTION_MAX_BATCHES = 20
"""Batches per job: at most 20,000 items, so one job holds the triage queue for seconds."""


def run_lock(source_key: str) -> str:
    """procrastinate's lock (and queueing lock) for the run jobs of one source."""
    return f"lawc.run:{source_key}"


def publish_lock(run_id: int) -> str:
    """The queueing lock of a run's publish job: at most one waits per run."""
    return f"lawc.publish:{run_id}"


def triage_lock(run_id: int) -> str:
    """The queueing lock of a run's triage job: at most one waits per run."""
    return f"lawc.triage:{run_id}"


def again_lock(source_key: str) -> str:
    """The queueing lock of a source's `AGAIN_TASK`: at most one waits per source."""
    return f"lawc.run-again:{source_key}"


def heal_lock(source_key: str) -> str:
    """The queueing lock of a source's heal job: at most one waits per source.

    Never a procrastinate `lock`, and never the run lock: a heal session holds nothing a
    run of the source needs, and a worker killed mid-session cannot block later heals.
    """
    return f"lawc.heal:{source_key}"


def conninfo_from_url(database_url: str) -> str:
    """A libpq connection string for procrastinate from an SQLAlchemy URL."""
    url = make_url(database_url).set(drivername="postgresql")
    return url.render_as_string(hide_password=False)


def _utcnow() -> datetime:
    return datetime.now(UTC)


# --- the healer's runtime ------------------------------------------------------------ #


class Healer(Protocol):
    """What the heal job needs of `lawc.healer.driver.HealDriver`."""

    async def heal(self, incident: IncidentRecord) -> IncidentRecord: ...


@dataclass
class HealerRuntime:
    """What the triage and heal jobs use, built once by the worker.

    `driver` builds the heal driver on first use, so a worker with the healer off, or
    without `LAWC_HEALER_BUNDLE_DIR`, still collects and triages; a heal job then fails
    with the reason (docs/repair-agent.md §9.1).
    """

    settings: Settings
    sessions: async_sessionmaker[AsyncSession]
    tracker: IncidentTracker
    build_driver: Callable[[], Healer]
    clock: Callable[[], datetime] = _utcnow
    _driver: Healer | None = field(default=None, init=False, repr=False)

    def driver(self) -> Healer:
        if self._driver is None:
            self._driver = self.build_driver()
        return self._driver

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        sessions: async_sessionmaker[AsyncSession],
        blobs: BlobStore,
        registry: Registry,
    ) -> "HealerRuntime":
        """Incidents in Postgres, and the production heal driver, built when first needed.

        An incident `investigating` for longer than twice the session timeout has lost
        its session (`IncidentTracker.sweep_stale`).
        """
        tracker = IncidentTracker(
            SqlIncidentStore(sessions),
            stale_after=timedelta(seconds=2 * settings.healer_session_timeout_seconds),
        )

        def build() -> Healer:
            # Imported here: the driver pulls in the sandbox, which only a heal job needs.
            from lawc.healer.driver import HealDriver

            return HealDriver.from_settings(
                settings, tracker=tracker, sessions=sessions, blobs=blobs, sources=registry.get
            )

        return cls(settings=settings, sessions=sessions, tracker=tracker, build_driver=build)


HealerFactory = Callable[[], HealerRuntime]


def decision_to_json(decision: TriageDecision) -> dict[str, Any]:
    """A triage decision as the triage job's argument."""
    return {
        "run_id": decision.run_id,
        "source_key": decision.source_key,
        "verdict": decision.verdict.value,
        "reason": decision.reason,
        "actions": [action.value for action in decision.actions],
        "checks": [check.value for check in decision.checks],
        "route": decision.route,
        "transient": decision.transient,
        "failing_host": decision.failing_host,
        "short": decision.short,
    }


def decision_from_json(data: Mapping[str, Any]) -> TriageDecision:
    """The decision `decision_to_json` wrote."""
    return TriageDecision(
        run_id=int(data["run_id"]),
        source_key=str(data["source_key"]),
        verdict=RunVerdict(data["verdict"]),
        reason=str(data["reason"]),
        actions=tuple(Action(action) for action in data["actions"]),
        checks=tuple(Check(check) for check in data["checks"]),
        route=data["route"],
        transient=bool(data["transient"]),
        failing_host=data.get("failing_host"),  # absent from a job queued before W46
        short=bool(data.get("short")),  # absent from a job queued before W77
    )


def next_route(
    source: RegisteredSource,
    route: str | None,
    *,
    avoid: str | None = None,
    reach: timedelta | None = None,
) -> str | None:
    """The collector's next route after `route` in its `routes()` order that can
    discover; None when none is left. A backfill-only route (`discover=False`) is never
    a fallback: a fallback run reruns the run's day through `discover`.

    `avoid` is a failing host: a route that contacts it is skipped. `reach` is how far
    back the run's window starts: a route that keeps less history (`history_days`) is
    skipped, since it would leave the older days out without saying so.

    A run without a recorded route went through the primary (the first).
    """

    def fits(candidate: Route) -> bool:
        return (
            candidate.discover
            and avoid not in candidate.hosts
            and (
                reach is None
                or candidate.history_days is None
                or reach <= timedelta(days=candidate.history_days)
            )
        )

    routes = list(source.create().routes())
    names = [candidate.name for candidate in routes]
    index = names.index(route) if route in names else 0
    return next((later.name for later in routes[index + 1 :] if fits(later)), None)


def rerun_delay(failures: int, settings: Settings) -> int | None:
    """Seconds before an automatic run, or None when the source's automatic runs are spent.

    `failures` counts the source's quarantined runs in the window, the one being triaged
    included: the delay doubles with each, up to the window.
    """
    if settings.healer_retry_limit == 0 or failures > settings.healer_retry_limit:
        return None
    doubled: int = settings.healer_retry_delay_seconds << (max(failures, 1) - 1)
    return min(doubled, settings.healer_retry_window_seconds)


class _StoredRun(NamedTuple):
    verdict: RunVerdict | None
    reason: str | None
    kind: RunKind
    again_after: int | None


async def _stored_run(sessions: async_sessionmaker[AsyncSession], run_id: int) -> _StoredRun | None:
    async with sessions() as session:
        row = (
            await session.execute(
                select(
                    Run.verdict,
                    Run.verdict_reason,
                    Run.kind,
                    Run.stats[AGAIN_AFTER].as_integer(),
                ).where(Run.id == run_id)
            )
        ).first()
    return None if row is None else _StoredRun(*row)


class RecentFailures(NamedTuple):
    """A source's failed runs: how many were quarantined, and whether one was refused."""

    quarantined: int
    blocked: bool


async def recent_failures(
    sessions: async_sessionmaker[AsyncSession], source_key: str, *, since: datetime
) -> RecentFailures:
    """The source's failed runs started after `since` and after its last publishable, a run
    that got too little (`SHORT`) aside: it does not show that the source works again.

    `blocked` is true when one was judged `blocked` or had a request refused."""
    refused = Run.stats["fetch_outcomes"]["blocked"].as_integer() > 0
    async with sessions() as session:
        last_good = await session.scalar(
            select(func.max(Run.started_at))
            .join(Source, Source.id == Run.source_id)
            .where(
                Source.key == source_key,
                Run.verdict == RunVerdict.PUBLISHABLE,
                Run.stats[SHORT].is_(None),
            )
        )
        cutoff = since if last_good is None else max(since, last_good)
        quarantined, blocked = (
            await session.execute(
                select(
                    func.count().filter(Run.verdict == RunVerdict.QUARANTINED),
                    func.count().filter(or_(Run.verdict == RunVerdict.BLOCKED, refused)),
                )
                .select_from(Run)
                .join(Source, Source.id == Run.source_id)
                .where(Source.key == source_key, Run.started_at > cutoff)
            )
        ).one()
    return RecentFailures(quarantined=quarantined, blocked=blocked > 0)


@dataclass(frozen=True)
class Maintenance:
    """What the housekeeping jobs use: the worker's settings and its database sessions."""

    settings: Settings
    sessions: async_sessionmaker[AsyncSession]


@dataclass(frozen=True)
class RecoveredJob:
    """A stalled job and where recovery left it: `todo` (retried) or `failed`."""

    id: int
    task: str
    queue: str
    lock: str | None
    attempts: int
    status: Status


async def recover_stalled_jobs(app: App, *, stalled_after: float) -> list[RecoveredJob]:
    """Retry once, then fail, each `doing` job whose worker has stopped; return them.

    procrastinate leaves a job `doing` when its worker dies without finishing it (SIGKILL
    after a deploy's grace period, an OOM kill, a host reboot), and a run job holds its
    source's lock `lawc.run:<key>` until then, so the source would never run again. A job
    is stalled when its worker has sent no heartbeat for `stalled_after` seconds
    (procrastinate's workers beat every 10 s), or its worker row is gone (a starting
    worker prunes those silent for 30 s).

    The first time, the job goes back to `todo` and runs again: a run reruns the source
    (it closes the dead run's `running` row as abandoned), a delivery makes its attempt,
    triage and heal jobs look at the state first. A job that stalls again is failed, so
    one that kills its worker cannot loop. procrastinate fails, instead of retrying, a
    job whose twin already waits under the same queueing lock. A job that moved on
    meanwhile (another worker recovered it, or it finished late) is skipped.
    """
    recovered: list[RecoveredJob] = []
    manager = app.job_manager
    for job in await manager.get_stalled_jobs(seconds_since_heartbeat=stalled_after):
        if job.id is None:  # pragma: no cover  (rows from the database always have one)
            continue
        extra = {"job_id": job.id, "task": job.task_name, "queue": job.queue, "lock": job.lock}
        try:
            if job.attempts < STALLED_RETRIES:
                await manager.retry_job(job)
            else:
                await manager.finish_job(job, status=Status.FAILED, delete_job=False)
        except ConnectorException as error:
            log.info("stalled job moved on before recovery: %s", error, extra=extra)
            continue
        status = await manager.get_job_status_async(job.id)
        log.warning(
            "stalled job %s: its worker stopped while it ran",
            "retried" if status is Status.TODO else "failed",
            extra={**extra, "attempts": job.attempts, "status": status.value},
        )
        recovered.append(
            RecoveredJob(
                id=job.id,
                task=job.task_name,
                queue=job.queue,
                lock=job.lock,
                attempts=job.attempts,
                status=status,
            )
        )
    return recovered


@dataclass(frozen=True)
class DeadPublish:
    """A run whose publish died: `succeeded`, no verdict, and nothing still at it."""

    run_id: int
    source_key: str


_PG_LOCKS = table(
    "pg_locks",
    column("locktype"),
    column("granted"),
    column("database"),
    column("classid"),
    column("objid"),
    column("objsubid"),
)
_PG_DATABASE = table("pg_database", column("oid"), column("datname"))
_JOBS = table("procrastinate_jobs", column("status"), column("lock"), column("worker_id"))
_WORKERS = table("procrastinate_workers", column("id"), column("last_heartbeat"))


def run_lock_held(source_id: InstrumentedAttribute[int]) -> ColumnElement[bool]:
    """Whether a session of this database holds the source's run lock, read from
    `pg_locks` without taking it (`pg_try_advisory_lock(RUN_LOCK_CLASS, source_id)`: a
    two-key advisory lock, so `objsubid` 2)."""
    this_database = (
        select(_PG_DATABASE.c.oid)
        .where(_PG_DATABASE.c.datname == func.current_database())
        .scalar_subquery()
    )
    return exists().where(
        _PG_LOCKS.c.locktype == "advisory",
        _PG_LOCKS.c.granted.is_(True),
        _PG_LOCKS.c.database == this_database,
        cast(_PG_LOCKS.c.classid, BigInteger) == RUN_LOCK_CLASS,
        cast(_PG_LOCKS.c.objid, BigInteger) == source_id,
        _PG_LOCKS.c.objsubid == 2,
    )


async def sources_in_the_queue(session: AsyncSession) -> frozenset[str]:
    """The sources with a run that waits for the worker, or that it is making."""
    prefix = run_lock("")
    locks = await session.scalars(
        select(_JOBS.c.lock)
        .where(
            cast(_JOBS.c.status, Text).in_([Status.TODO.value, Status.DOING.value]),
            _JOBS.c.lock.startswith(prefix, autoescape=True),
        )
        .distinct()
    )
    return frozenset(lock.removeprefix(prefix) for lock in locks)


async def find_dead_publishes(
    sessions: async_sessionmaker[AsyncSession],
    *,
    stalled_after: float,
    retention: timedelta,
    now: datetime | None = None,
) -> list[DeadPublish]:
    """The runs whose publish died: `succeeded`, verdict NULL, with staged items,
    finished within the staging `retention`, and nothing still at them.

    "Nothing still at them" comes from Postgres and procrastinate, never from elapsed
    time: no session holds the source's run lock (the pipeline holds it from the start
    of a run to the end of its publish, a `lawc run` as a worker's job, and Postgres
    drops it when the holder's connection ends), and no run job of the source is
    `doing` with a worker that sent a heartbeat in the last `stalled_after` seconds.
    The lock is read from `pg_locks`, never taken, so the check cannot keep a run from
    starting. A live publish holds the lock, so it is never found, however long it takes.

    A run that finished before the staging cutoff (`staging_cutoff`, the retention job's
    own) is left alone: the retention job is deleting its staged items, so what is left
    of them is not the run (docs/pipeline.md §8).
    """
    live_job = exists().where(
        cast(_JOBS.c.status, Text) == Status.DOING.value,
        _JOBS.c.lock == func.concat("lawc.run:", Source.key),
        _WORKERS.c.id == _JOBS.c.worker_id,
        _WORKERS.c.last_heartbeat > func.now() - timedelta(seconds=stalled_after),
    )
    query = (
        select(Run.id, Source.key)
        .join(Source, Source.id == Run.source_id)
        .where(
            Run.status == RunStatus.SUCCEEDED,
            Run.verdict.is_(None),
            ~Run.stats.has_key(COPIES),  # it publishes nothing
            Run.finished_at >= staging_cutoff(retention, now),
            exists().where(StagedItem.run_id == Run.id),
            ~run_lock_held(Run.source_id),
            ~live_job,
        )
        .order_by(Run.id)
    )
    async with sessions() as session:
        rows = await session.execute(query)
        return [DeadPublish(run_id=run_id, source_key=key) for run_id, key in rows]


async def defer_publish(app: App, source_key: str, run_id: int) -> int:
    """Queue `lawc.publish_run` for a run whose publish died; return the job id.

    On `runs` under the source's `lock`, so it never runs beside a run job of the
    source. Raises AlreadyEnqueued when one already waits for the run.
    """
    job_id: int = (
        await app.tasks[PUBLISH_TASK]
        .configure(
            lock=run_lock(source_key),
            queueing_lock=publish_lock(run_id),
            task_kwargs={"source": source_key, "run_id": run_id},
        )
        .defer_async()
    )
    return job_id


async def recover_dead_publishes(
    app: "RunApp",
    sessions: async_sessionmaker[AsyncSession],
    *,
    stalled_after: float,
    retention: timedelta,
) -> list[dict[str, Any]]:
    """Queue a publish job for each run whose publish died (`find_dead_publishes`).

    Each one queued is logged and counted (`lawc_runs_dead_publishes_total`). A run of
    a source the registry no longer knows is logged and left; one whose job already
    waits is left to it.
    """
    queued: list[dict[str, Any]] = []
    found = await find_dead_publishes(sessions, stalled_after=stalled_after, retention=retention)
    for dead in found:
        extra = {"source": dead.source_key, "run_id": dead.run_id}
        try:
            app.registry.get(dead.source_key)
        except UnknownSourceError:
            log.error("a run's publish died, and its source is not registered", extra=extra)
            continue
        try:
            job_id = await defer_publish(app, dead.source_key, dead.run_id)
        except AlreadyEnqueued:
            continue
        DEAD_PUBLISHES.labels(dead.source_key).inc()
        log.warning(
            "run %s: its publish died; queued to publish it again",
            dead.run_id,
            extra={**extra, "job_id": job_id},
        )
        queued.append({"run_id": dead.run_id, "source": dead.source_key, "job_id": job_id})
    return queued


@dataclass(frozen=True)
class Pruned:
    """What one retention job did: items deleted, and items past the retention it left
    for the next job (counted only when it stopped at its cap, else 0)."""

    deleted: int
    remaining: int


async def prune_staged_items(
    sessions: async_sessionmaker[AsyncSession],
    *,
    older_than: timedelta,
    now: datetime | None = None,
    batch: int = RETENTION_BATCH,
    max_batches: int = RETENTION_MAX_BATCHES,
) -> Pruned:
    """Delete the staged items of runs that finished more than `older_than` ago, `batch`
    at a time, each batch in its own transaction, for at most `max_batches` batches.

    The cap keeps one job short: it shares the triage queue (one job at a time) with
    triage and stalled-job recovery. The job runs every hour, so a large backlog is
    worked off over several; what it left is counted and logged.

    Kept whatever their age: the items of a run still `running`, of a `held` run (it may
    yet be released from them) and of a `quarantined` run (they may be reprocessed after
    a fix), and of each source's latest published run (the healer's last-good evidence,
    `lawc.healer.bundle.find_evidence`). A run that stopped because its host was closed
    keeps its items while the host is closed and `older_than` after it opened, so that
    `--reuse-run` can continue it. Published, other blocked and never-judged runs need
    theirs no more: a published run's text is in the published tables, and the others
    are discovered again by later runs. The run rows themselves stay. Nothing of a
    source whose run lock is held (a run, or a publish or republish, may be reading its
    rows) is deleted until the lock is free. The cutoff is `staging_cutoff`, which the
    dead-publish sweep and `republish_run` share: a run they may still publish is never
    one this job deletes from.
    """
    cutoff = staging_cutoff(older_than, now)
    latest_published = (
        select(func.max(Run.id))
        .where(Run.verdict == RunVerdict.PUBLISHABLE)
        .group_by(Run.source_id)
    )
    expired_runs = select(Run.id).where(
        Run.status != RunStatus.RUNNING,
        Run.finished_at < cutoff,
        or_(Run.verdict.is_(None), Run.verdict.not_in([RunVerdict.HELD, RunVerdict.QUARANTINED])),
        Run.id.not_in(latest_published),
        ~exists().where(
            FetchHost.host == Run.stats["closed_host"].astext,
            or_(FetchHost.closed_at.is_not(None), FetchHost.opened_at >= cutoff),
        ),
        # Never under a run or (re)publish of the source, which may be reading them: a
        # republish streams its rows one at a time (docs/pipeline.md §8).
        ~run_lock_held(Run.source_id),
    )
    expired_items = StagedItem.run_id.in_(expired_runs)
    total, capped = 0, True
    for _ in range(max_batches):
        async with sessions.begin() as session:
            chosen = select(StagedItem.id).where(expired_items).limit(batch)
            deleted = len(
                (
                    await session.execute(
                        delete(StagedItem).where(StagedItem.id.in_(chosen)).returning(StagedItem.id)
                    )
                ).all()
            )
        total += deleted
        if deleted < batch:
            capped = False
            break
    remaining = 0
    if capped:
        async with sessions() as session:
            counted = select(func.count()).select_from(StagedItem).where(expired_items)
            remaining = await session.scalar(counted) or 0
    log.info(
        "staged items pruned: %s deleted, %s left for the next job",
        total,
        remaining,
        extra={
            "deleted": total,
            "remaining": remaining,
            "older_than_days": older_than / timedelta(days=1),
        },
    )
    return Pruned(deleted=total, remaining=remaining)


class RunApp(App):
    """procrastinate's App, knowing the registry its tasks and periodic jobs come from."""

    def __init__(self, *, connector: PsycopgConnector, registry: Registry) -> None:
        super().__init__(connector=connector)
        self.registry = registry


def create_app(
    *,
    conninfo: str,
    registry: Registry,
    environment: Callable[[], RunEnvironment] | None,
    verdicts: VerdictProvider | None = None,
    webhooks: RuntimeFactory | None = None,
    healer: HealerFactory | None = None,
    maintenance: Maintenance | None = None,
    digest: DigestFactory | None = None,
    topics: TopicsRuntime | None = None,
    schedule_sources: bool = True,
) -> RunApp:
    """The app with its tasks and one periodic job per enabled source.

    `environment` gives the tasks their `RunEnvironment` when a job runs; the worker
    builds one at start. Code that only defers jobs may pass None. `verdicts` judges
    each run (default `lawc.pipeline.default_verdict_provider()`). `webhooks` gives the
    webhook tasks their runtime, and schedules the webhook dispatcher; without it the
    webhook tasks are registered but nothing schedules them. `healer` gives the healer's
    tasks their runtime, and gives a `HealthEvaluator` without a hook the one that queues
    the triage job; without it the healer's tasks are registered but nothing queues them.
    `maintenance` gives the housekeeping tasks what they use and schedules them; without
    it they are registered but nothing schedules them. `digest` makes the daily email, and
    schedules it (`lawc.digest.jobs`). `topics` gives new and changed documents their topics,
    and schedules that (`lawc.topics.jobs`). Without `schedule_sources` (a local
    stack) no source gets its periodic job; a run that is asked for still works.
    """
    app = RunApp(connector=PsycopgConnector(conninfo=conninfo), registry=registry)
    provider = verdicts if verdicts is not None else default_verdict_provider()
    if healer is not None and isinstance(provider, HealthEvaluator) and provider.on_triage is None:

        async def queue_triage(decision: TriageDecision) -> None:
            # In the publish transaction: queue only. The job reads the stored verdict.
            await defer_triage(app, decision, delay=FIRST_CHECK_SECONDS)

        provider.on_triage = queue_triage

    async def _run(
        context: JobContext,
        source: str,
        kind: RunKind,
        route: str | None = None,
        since: str | None = None,
        start: str | None = None,
        end: str | None = None,
        again_after: int | None = None,
    ) -> dict[str, Any]:
        if environment is None:
            msg = "this app was built without a run environment; it can only defer jobs"
            raise RuntimeError(msg)
        env = environment()
        if again_after is not None:
            env = replace(env, extra_stats=lambda: {AGAIN_AFTER: again_after})
        window = (date.fromisoformat(start), date.fromisoformat(end)) if start and end else None
        since_at = datetime.fromisoformat(since) if since else None
        registered = registry.get(source)
        try:
            if registered.config.collect_only:
                settings = maintenance.settings if maintenance is not None else get_settings()
                return await _keep_copies(
                    app, env, registered, kind, route, since_at, settings, turn_after=again_after
                )
            outcome = await run_pipeline(
                env,
                registered,
                kind=kind,
                route=route,
                since=since_at,
                window=window,
                verdicts=provider,
            )
        except SourceBusyError as busy:
            # Another run of the source (an inline `lawc run`) holds the lock: this
            # request is covered by it, so the job ends without a second run.
            log.warning("%s", busy, extra={"source": source})
            return {"source": source, "status": "busy"}
        except RunCancelledError as by_hand:  # a person's decision: no new try
            return {"source": source, "run_id": by_hand.run_id, "status": "cancelled"}
        except asyncio.CancelledError:
            # The worker is stopping and its grace ran out (a deploy): the run is closed
            # `cancelled` (run_source), and the same run waits for the next worker as a
            # new job, so a deploy never counts as a stall. An abort someone asked for
            # stands.
            if context.abort_reason() is AbortReason.SHUTDOWN:
                await _queue_again(
                    app,
                    source,
                    kind,
                    route=route,
                    since=since_at,
                    window=window,
                    again_after=again_after,
                )
            raise
        return outcome.summary()

    @app.task(name=RUN_TASK, queue=QUEUE, pass_context=True)
    async def run_source_task(
        context: JobContext,
        source: str,
        kind: str = RunKind.MANUAL.value,
        route: str | None = None,
        since: str | None = None,
        start: str | None = None,
        end: str | None = None,
        again_after: int | None = None,
    ) -> dict[str, Any]:
        return await _run(context, source, RunKind(kind), route, since, start, end, again_after)

    @app.task(name=AGAIN_TASK, queue=MAINTENANCE_QUEUE)
    async def again_task(source: str, route: str | None, again_after: int) -> dict[str, Any]:
        if not app.registry.get(source).config.enabled:
            log.info("the source was switched off: no second run", extra={"source": source})
            return {"source": source, "status": "switched_off"}
        try:
            job_id = await defer_run(
                app, source, kind=RunKind.SCHEDULED, route=route, again_after=again_after
            )
        except AlreadyEnqueued:  # it reads the same days
            log.info("a run of the source is already waiting", extra={"source": source})
            return {"source": source, "status": "already_waiting"}
        return {"source": source, "status": "queued", "job_id": job_id}

    @app.task(name=PUBLISH_TASK, queue=QUEUE)
    async def publish_task(source: str, run_id: int) -> dict[str, Any]:
        if environment is None:
            msg = "this app was built without a run environment; it can only defer jobs"
            raise RuntimeError(msg)
        settings = maintenance.settings if maintenance is not None else get_settings()
        result = await republish_run(
            environment(),
            registry.get(source),
            run_id,
            provider=provider,
            retention=staging_retention(settings),
        )
        return result.summary()

    @app.task(name=SCHEDULED_TASK, queue=QUEUE, pass_context=True)
    async def scheduled_run(context: JobContext, timestamp: int, source: str) -> dict[str, Any]:
        log.info("scheduled run due", extra={"source": source, "timestamp": timestamp})
        return await _run(context, source, RunKind.SCHEDULED)

    for registered in registry.enabled() if schedule_sources else ():
        schedule = registered.config.schedule
        app.periodic(
            cron=schedule.cron,
            periodic_id=registered.key,
            tzinfo=schedule.timezone,
            lock=run_lock(registered.key),
            queueing_lock=run_lock(registered.key),
            task_kwargs={"source": registered.key},
        )(scheduled_run)
    register_webhooks(app, webhooks)
    _register_healer(app, healer)
    _register_maintenance(app, maintenance)
    register_digest(app, digest)
    register_topics(app, topics)
    return app


def _register_maintenance(app: RunApp, maintenance: Maintenance | None) -> None:
    def needed() -> Maintenance:
        if maintenance is None:
            msg = "this app was built without maintenance settings; it can only defer jobs"
            raise RuntimeError(msg)
        return maintenance

    @app.task(name=STALLED_TASK, queue=MAINTENANCE_QUEUE)
    async def recover_task(timestamp: int) -> dict[str, Any]:
        runtime = needed()
        stalled_after = runtime.settings.worker_stalled_after_seconds
        recovered = await recover_stalled_jobs(app, stalled_after=stalled_after)
        # After the stalled jobs: a dead run job no longer hides its source's runs.
        republish = await recover_dead_publishes(
            app,
            runtime.sessions,
            stalled_after=stalled_after,
            retention=staging_retention(runtime.settings),
        )
        return {
            "recovered": [{"id": job.id, "status": job.status.value} for job in recovered],
            "dead_publishes": republish,
        }

    @app.task(name=RETENTION_TASK, queue=MAINTENANCE_QUEUE)
    async def retention_task(timestamp: int) -> dict[str, Any]:
        runtime = needed()
        days = runtime.settings.worker_staged_item_retention_days
        pruned = await prune_staged_items(
            runtime.sessions, older_than=staging_retention(runtime.settings)
        )
        # The texts of the repair agent's sessions, in the same hourly job (W69).
        await delete_old_texts(
            runtime.sessions, older_than=timedelta(days=runtime.settings.healer_text_days)
        )
        return {"deleted": pruned.deleted, "remaining": pruned.remaining, "older_than_days": days}

    if maintenance is not None:
        app.periodic(cron=STALLED_CRON, periodic_id="stalled-jobs", queueing_lock=STALLED_TASK)(
            recover_task
        )
        app.periodic(
            cron=RETENTION_CRON, periodic_id="staged-item-retention", queueing_lock=RETENTION_TASK
        )(retention_task)


def _register_healer(app: RunApp, healer: HealerFactory | None) -> None:
    def needed() -> HealerRuntime:
        if healer is None:
            msg = "this app was built without a healer runtime; it can only defer jobs"
            raise RuntimeError(msg)
        return healer()

    @app.task(name=TRIAGE_TASK, queue=TRIAGE_QUEUE)
    async def triage_task(decision: dict[str, Any], attempt: int = 0) -> dict[str, Any]:
        return await carry_out_triage(app, needed(), decision_from_json(decision), attempt=attempt)

    @app.task(name=HEAL_TASK, queue=HEAL_QUEUE)
    async def heal_task(incident: str) -> dict[str, Any]:
        return await heal_incident(needed(), incident)


async def defer_run(
    app: RunApp,
    source_key: str,
    *,
    kind: RunKind = RunKind.MANUAL,
    route: str | None = None,
    since: datetime | None = None,
    window: tuple[date, date] | None = None,
    delay: int = 0,
    again_after: int | None = None,
) -> int:
    """Queue a run of a source for the worker, due in `delay` seconds; return the job id.
    `again_after` is the run that got too little and that this one makes once more.

    Raises procrastinate's AlreadyEnqueued when a run of the source is already waiting,
    and KeyError (UnknownSourceError) for a source the registry does not know.
    """
    app.registry.get(source_key)
    task_kwargs: dict[str, Any] = {"source": source_key, "kind": kind.value}
    if route is not None:
        task_kwargs["route"] = route
    if since is not None:
        task_kwargs["since"] = since.isoformat()
    if window is not None:
        task_kwargs["start"], task_kwargs["end"] = (day.isoformat() for day in window)
    if again_after is not None:
        task_kwargs["again_after"] = again_after
    task = app.tasks[RUN_TASK]
    job_id: int = await task.configure(
        lock=run_lock(source_key),
        queueing_lock=run_lock(source_key),
        schedule_in={"seconds": delay} if delay > 0 else None,
        task_kwargs=task_kwargs,
    ).defer_async()
    return job_id


async def _queue_again(
    app: RunApp,
    source: str,
    kind: RunKind,
    *,
    route: str | None,
    since: datetime | None,
    window: tuple[date, date] | None,
    again_after: int | None,
) -> None:
    """Queue a run a stopping worker cut short again, as a new job (attempts 0)."""
    extra: dict[str, Any] = {"source": source, "kind": kind.value, "route": route}
    if window is not None:
        extra["window"] = [day.isoformat() for day in window]
    try:
        job_id = await defer_run(
            app,
            source,
            kind=kind,
            route=route,
            since=since,
            window=window,
            again_after=again_after,
        )
    except AlreadyEnqueued:
        # A waiting run of the source starts from the last published run too, so it
        # covers this one; a backfill's window is in the log, to ask for again.
        log.warning(
            "run cut short by the stopping worker; a run of the source already waits,"
            " so it is not queued again",
            extra=extra,
        )
        return
    except Exception as error:  # the database went away: the source's next run covers it
        log.error("run cut short by the stopping worker, not queued again: %s", error, extra=extra)
        return
    log.warning(
        "run cut short by the stopping worker: queued again", extra={**extra, "job_id": job_id}
    )


async def _keep_copies(
    app: RunApp,
    env: RunEnvironment,
    source: RegisteredSource,
    kind: RunKind,
    route: str | None,
    since: datetime | None,
    settings: Settings,
    *,
    turn_after: int | None = None,
) -> dict[str, Any]:
    """A run of a source that publishes nothing. Nobody judges it, so nothing else tries it again:
    an incomplete one waits for the worker once more, within the limits of any automatic run.

    One that gave way waits behind the other runs for its next turn. `turn_after` is the run whose
    turn came before this one, and `next_turn` says what is left to do."""
    if turn_after is not None:
        todo = await next_turn(env, source, turn_after, kind=kind, route=route)
        extra = {"source": source.key, "run_id": turn_after}
        if todo is NextTurn.TODAYS_COPY:
            log.info("the day of run %d is over: this makes today's copy", turn_after, extra=extra)
            kind, route, since = RunKind.SCHEDULED, None, None
        elif todo is not NextTurn.GOES_ON:
            log.info("no further turn after run %d: %s", turn_after, todo.value, extra=extra)
            return {"source": source.key, "status": todo.value, "again_after": turn_after}
    outcome = await collect(env, source, kind=kind, route=route, since=since, turn=TURN)
    delay = await again_in(
        env,
        source,
        outcome,
        window=timedelta(seconds=settings.healer_retry_window_seconds),
        delay_after=partial(rerun_delay, settings=settings),
    )
    if delay is not None:
        try:
            await defer_run(
                app,
                source.key,
                kind=kind,
                route=route,
                since=since,
                delay=delay,
                again_after=outcome.run.run_id if outcome.gave_way else None,
            )
        except AlreadyEnqueued:  # it goes on from this one as well
            log.info("a run of the source is already waiting", extra={"source": source.key})
    return outcome.summary()


# --- the healer's jobs --------------------------------------------------------------- #


async def defer_triage(
    app: App, decision: TriageDecision, *, attempt: int = 0, delay: int = 0
) -> int | None:
    """Queue the triage job of a decision, due in `delay` seconds; return the job id.

    None when one is already waiting for the run: that job carries the same decision.
    """
    try:
        job_id: int = (
            await app.tasks[TRIAGE_TASK]
            .configure(
                queueing_lock=triage_lock(decision.run_id),
                schedule_in={"seconds": delay} if delay > 0 else None,
                task_kwargs={"decision": decision_to_json(decision), "attempt": attempt},
            )
            .defer_async()
        )
    except AlreadyEnqueued:
        log.info(
            "triage already queued",
            extra={"source": decision.source_key, "run_id": decision.run_id},
        )
        return None
    return job_id


async def defer_heal(app: App, incident: IncidentRecord) -> int | None:
    """Queue a heal job for an incident; None when one is already waiting for its source."""
    try:
        job_id: int = (
            await app.tasks[HEAL_TASK]
            .configure(
                queueing_lock=heal_lock(incident.source_key),
                task_kwargs={"incident": incident.key},
            )
            .defer_async()
        )
    except AlreadyEnqueued:
        log.info(
            "heal already queued",
            extra={"source": incident.source_key, "incident": incident.key},
        )
        return None
    log.info(
        "heal queued",
        extra={"source": incident.source_key, "incident": incident.key, "job_id": job_id},
    )
    return job_id


async def carry_out_triage(
    app: RunApp, runtime: HealerRuntime, decision: TriageDecision, *, attempt: int = 0
) -> dict[str, Any]:
    """Act on a triage decision once its run's verdict is stored (the triage job).

    0. First, any incident whose session was lost (`investigating` past twice the
       session timeout) moves to `unhealed` (`IncidentTracker.sweep_stale`).
    1. The run's stored verdict: while NULL (the publish has not committed), look again
       in `VERDICT_WAIT_SECONDS`, up to `VERDICT_CHECKS` times, then drop the decision
       (the publish rolled back). A stored verdict or reason that differs from the
       decision's (the pipeline failed closed) drops it too. Nothing else is done then.
    2. `IncidentTracker.on_triage`: open or join an incident, or heal one.
    3. A retry, or a run on the next route (also for a retry whose host keeps failing),
       bounded by `rerun_delay`.
    4. With the healer enabled, a heal job for an `open` or `unhealed` incident that has
       had fewer than `healer_max_attempts_per_incident` sessions.
    """
    summary: dict[str, Any] = {"run_id": decision.run_id, "source": decision.source_key}
    extra = {"source": decision.source_key, "run_id": decision.run_id}
    await runtime.tracker.sweep_stale()
    stored = await _stored_run(runtime.sessions, decision.run_id)
    if stored is None or stored.verdict is None:
        if attempt + 1 >= VERDICT_CHECKS:
            log.warning("triage dropped: the run's verdict was never stored", extra=extra)
            return {**summary, "status": "no_verdict"}
        await defer_triage(app, decision, attempt=attempt + 1, delay=VERDICT_WAIT_SECONDS)
        return {**summary, "status": "verdict_pending"}
    if stored.verdict != decision.verdict or stored.reason != decision.reason:
        log.warning(
            "triage dropped: the stored verdict is not the evaluator's",
            extra={**extra, "verdict": stored.verdict.value, "decided": decision.verdict.value},
        )
        return {**summary, "status": "verdict_differs"}
    incident = await runtime.tracker.on_triage(decision)
    rerun = await _automatic_run(app, runtime, decision, stored)
    heal = await _queue_heal(app, runtime, incident)
    return {
        **summary,
        "status": "done",
        "incident": incident.key if incident else None,
        "state": incident.state.value if incident else None,
        "rerun": rerun,
        "heal": heal,
    }


async def _fallback_route(
    app: RunApp, runtime: HealerRuntime, decision: TriageDecision
) -> str | None:
    """`next_route` for a decision: past its failing host, and reaching back to where the
    fallback run will start (it is queued without a `since`)."""
    source = app.registry.get(decision.source_key)
    start = await discovery_start(runtime.sessions, source, published=True)
    return next_route(
        source, decision.route, avoid=decision.failing_host, reach=runtime.clock() - start
    )


async def _once_more(
    app: RunApp, runtime: HealerRuntime, decision: TriageDecision
) -> dict[str, Any] | None:
    """Queue a daily run that got too little again: on its own route, once (the triage asks for
    no second one), after `SHORT_RETRY_SECONDS`. Another route reads less, and minutes later the
    list is the same. Not after a block in the window, whichever run met it."""
    if Action.RETRY not in decision.actions:
        return None
    settings, route = runtime.settings, decision.route
    result: dict[str, Any] = {"action": Action.RETRY.value, "route": route}
    extra = {"source": decision.source_key, "run_id": decision.run_id, "route": route}
    since = runtime.clock() - timedelta(seconds=settings.healer_retry_window_seconds)
    if (await recent_failures(runtime.sessions, decision.source_key, since=since)).blocked:
        log.info("a run that got too little is not made again: a run was refused", extra=extra)
        return {**result, "status": "blocked"}
    if settings.healer_retry_limit == 0:
        log.info("a run that got too little waits for the next daily run", extra=extra)
        return {**result, "status": "spent"}
    try:
        job_id = (
            await app.tasks[AGAIN_TASK]
            .configure(
                queueing_lock=again_lock(decision.source_key),
                schedule_in={"seconds": SHORT_RETRY_SECONDS},
                task_kwargs={
                    "source": decision.source_key,
                    "route": route,
                    "again_after": decision.run_id,
                },
            )
            .defer_async()
        )
    except AlreadyEnqueued:
        log.info("a run of the source is already waiting", extra=extra)
        return {**result, "status": "already_waiting"}
    log.info(
        "a run that got too little is made again in %s s",
        SHORT_RETRY_SECONDS,
        extra={**extra, "job_id": job_id},
    )
    return {**result, "status": "queued", "delay": SHORT_RETRY_SECONDS, "job_id": job_id}


async def _automatic_run(
    app: RunApp, runtime: HealerRuntime, decision: TriageDecision, run: _StoredRun
) -> dict[str, Any] | None:
    """Queue the retry or fallback-route run a decision asks for, if any is left.

    A retry becomes a fallback once a retry has failed too (`ESCALATE_AT` quarantined
    runs in the window), if the decision names a failing host and a route avoids it. Not
    after a block in the window: the source then stays on its route, so a fallback never
    looks like a way around a refusal. A published run that got too little is made again by
    `_once_more` instead; when that second run is quarantined, its retry is still a second run.
    """
    if decision.verdict is RunVerdict.PUBLISHABLE:
        return await _once_more(app, runtime, decision)
    settings = runtime.settings
    window = timedelta(seconds=settings.healer_retry_window_seconds)
    failures, blocked = await recent_failures(
        runtime.sessions, decision.source_key, since=runtime.clock() - window
    )
    if Action.RETRY in decision.actions:
        action, route = Action.RETRY, decision.route
        if decision.failing_host is not None and failures >= ESCALATE_AT and not blocked:
            try:
                around = await _fallback_route(app, runtime, decision)
            except UnknownSourceError:
                return {"action": action.value, "status": "unknown_source"}
            if around is not None:
                action, route = Action.TRY_FALLBACK_ROUTE, around
    elif Action.TRY_FALLBACK_ROUTE in decision.actions:
        action = Action.TRY_FALLBACK_ROUTE
        try:
            route = await _fallback_route(app, runtime, decision)
        except UnknownSourceError:
            return {"action": action.value, "status": "unknown_source"}
        if route is None:
            log.info(
                "no fallback route left",
                extra={"source": decision.source_key, "route": decision.route},
            )
            return {"action": action.value, "status": "no_route_left"}
    else:
        return None
    result: dict[str, Any] = {"action": action.value, "route": route}
    extra = {"source": decision.source_key, "run_id": decision.run_id, "route": route}
    if run.kind is RunKind.BACKFILL:
        log.info("a backfill is not run again automatically", extra=extra)
        return {**result, "status": "backfill"}
    delay = rerun_delay(failures, settings)
    if delay is None:
        log.warning(
            "automatic runs spent: %s quarantined runs in the window",
            failures,
            extra={**extra, "limit": settings.healer_retry_limit},
        )
        return {**result, "status": "spent", "failures": failures}
    try:
        job_id = await defer_run(
            app,
            decision.source_key,
            kind=run.kind,
            route=route,
            delay=delay,
            again_after=run.again_after,
        )
    except AlreadyEnqueued:
        log.info("a run of the source is already waiting", extra=extra)
        return {**result, "status": "already_waiting"}
    log.info(
        "%s queued in %s s",
        action.value,
        delay,
        extra={**extra, "job_id": job_id, "failures": failures},
    )
    return {**result, "status": "queued", "delay": delay, "job_id": job_id}


async def _queue_heal(
    app: RunApp, runtime: HealerRuntime, incident: IncidentRecord | None
) -> str | None:
    if incident is None or incident.state not in HEALABLE:
        return None
    if not runtime.settings.healer_enabled:
        log.info(
            "healer switched off: no heal queued",
            extra={"source": incident.source_key, "incident": incident.key},
        )
        return "healer_off"
    limit = runtime.settings.healer_max_attempts_per_incident
    if incident.attempts >= limit:
        # The driver warned once when the last session ended; this is each later failure.
        log.info(
            "no heal queued: the incident's attempts are spent",
            extra={"source": incident.source_key, "incident": incident.key, "limit": limit},
        )
        return "attempts_spent"
    return "queued" if await defer_heal(app, incident) is not None else "already_waiting"


async def heal_incident(runtime: HealerRuntime, key: str) -> dict[str, Any]:
    """One heal attempt (the heal job): the driver's `heal` on an `open` or `unhealed` incident.

    It first moves any incident whose session was lost to `unhealed`
    (`IncidentTracker.sweep_stale`), so a heal queued for one heals it again. Raises the
    driver's setup error (such as `LAWC_HEALER_BUNDLE_DIR` unset), so the job fails with
    the reason.
    """
    summary: dict[str, Any] = {"incident": key}
    await runtime.tracker.sweep_stale()
    if not runtime.settings.healer_enabled:
        log.info("healer switched off: heal job skipped", extra={"incident": key})
        return {**summary, "status": "healer_off"}
    incident = await runtime.tracker.store.get(key)
    if incident is None or incident.state not in HEALABLE:
        state = incident.state.value if incident else None
        log.info("heal job skipped: incident is %s", state, extra={"incident": key})
        return {**summary, "status": "skipped", "state": state}
    driver = runtime.driver()
    try:
        healed = await driver.heal(incident)
    except StaleIncidentError as error:
        log.info("heal job skipped: %s", error, extra={"incident": key})
        return {**summary, "status": "skipped"}
    return {**summary, "status": "done", "source": healed.source_key, "state": healed.state.value}
