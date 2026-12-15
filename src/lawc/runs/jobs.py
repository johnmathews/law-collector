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

procrastinate keeps its jobs in Postgres (ADR-0003); migration 0002 creates its tables.
"""

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any, NamedTuple, Protocol

from procrastinate import App, PsycopgConnector
from procrastinate.exceptions import AlreadyEnqueued
from sqlalchemy import func, select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lawc.blobstore import BlobStore
from lawc.collectors.registry import RegisteredSource, Registry, UnknownSourceError
from lawc.config import Settings
from lawc.db.models import Run, RunKind, RunVerdict, Source
from lawc.healer.incidents import (
    IncidentRecord,
    IncidentState,
    IncidentTracker,
    SqlIncidentStore,
    StaleIncidentError,
)
from lawc.health import HealthEvaluator
from lawc.health.checks import Check
from lawc.health.triage import Action, TriageDecision
from lawc.pipeline import VerdictProvider, default_verdict_provider, run_pipeline
from lawc.runs.locking import SourceBusyError
from lawc.runs.service import RunEnvironment
from lawc.webhooks.jobs import RuntimeFactory
from lawc.webhooks.jobs import register as register_webhooks

log = logging.getLogger("lawc.runs.jobs")

QUEUE = "runs"
RUN_TASK = "lawc.run_source"
SCHEDULED_TASK = "lawc.scheduled_run"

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
HEALABLE = (IncidentState.OPEN, IncidentState.UNHEALED)


def run_lock(source_key: str) -> str:
    """procrastinate's lock (and queueing lock) for the run jobs of one source."""
    return f"lawc.run:{source_key}"


def triage_lock(run_id: int) -> str:
    """The queueing lock of a run's triage job: at most one waits per run."""
    return f"lawc.triage:{run_id}"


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
    )


def next_route(source: RegisteredSource, route: str | None) -> str | None:
    """The collector's route after `route` in its `routes()` order; None when none is left.

    A run without a recorded route went through the primary (the first).
    """
    names = [candidate.name for candidate in source.create().routes()]
    index = names.index(route) if route in names else 0
    return names[index + 1] if index + 1 < len(names) else None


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


async def _stored_run(sessions: async_sessionmaker[AsyncSession], run_id: int) -> _StoredRun | None:
    async with sessions() as session:
        row = (
            await session.execute(
                select(Run.verdict, Run.verdict_reason, Run.kind).where(Run.id == run_id)
            )
        ).first()
    return None if row is None else _StoredRun(row.verdict, row.verdict_reason, row.kind)


async def quarantined_runs(
    sessions: async_sessionmaker[AsyncSession], source_key: str, *, since: datetime
) -> int:
    """The source's quarantined runs started after `since` and after its last publishable."""
    async with sessions() as session:
        last_good = await session.scalar(
            select(func.max(Run.started_at))
            .join(Source, Source.id == Run.source_id)
            .where(Source.key == source_key, Run.verdict == RunVerdict.PUBLISHABLE)
        )
        cutoff = since if last_good is None else max(since, last_good)
        count = await session.scalar(
            select(func.count(Run.id))
            .join(Source, Source.id == Run.source_id)
            .where(
                Source.key == source_key,
                Run.verdict == RunVerdict.QUARANTINED,
                Run.started_at > cutoff,
            )
        )
    return int(count or 0)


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
) -> RunApp:
    """The app with its tasks and one periodic job per enabled source.

    `environment` gives the tasks their `RunEnvironment` when a job runs; the worker
    builds one at start. Code that only defers jobs may pass None. `verdicts` judges
    each run (default `lawc.pipeline.default_verdict_provider()`). `webhooks` gives the
    webhook tasks their runtime, and schedules the webhook dispatcher; without it the
    webhook tasks are registered but nothing schedules them. `healer` gives the healer's
    tasks their runtime, and gives a `HealthEvaluator` without a hook the one that queues
    the triage job; without it the healer's tasks are registered but nothing queues them.
    """
    app = RunApp(connector=PsycopgConnector(conninfo=conninfo), registry=registry)
    provider = verdicts if verdicts is not None else default_verdict_provider()
    if healer is not None and isinstance(provider, HealthEvaluator) and provider.on_triage is None:

        async def queue_triage(decision: TriageDecision) -> None:
            # In the publish transaction: queue only. The job reads the stored verdict.
            await defer_triage(app, decision, delay=FIRST_CHECK_SECONDS)

        provider.on_triage = queue_triage

    async def _run(
        source: str,
        kind: RunKind,
        route: str | None = None,
        since: str | None = None,
        start: str | None = None,
        end: str | None = None,
    ) -> dict[str, Any]:
        if environment is None:
            msg = "this app was built without a run environment; it can only defer jobs"
            raise RuntimeError(msg)
        window = (date.fromisoformat(start), date.fromisoformat(end)) if start and end else None
        try:
            outcome = await run_pipeline(
                environment(),
                registry.get(source),
                kind=kind,
                route=route,
                since=datetime.fromisoformat(since) if since else None,
                window=window,
                verdicts=provider,
            )
        except SourceBusyError as busy:
            # Another run of the source (an inline `lawc run`) holds the lock: this
            # request is covered by it, so the job ends without a second run.
            log.warning("%s", busy, extra={"source": source})
            return {"source": source, "status": "busy"}
        return outcome.summary()

    @app.task(name=RUN_TASK, queue=QUEUE)
    async def run_source_task(
        source: str,
        kind: str = RunKind.MANUAL.value,
        route: str | None = None,
        since: str | None = None,
        start: str | None = None,
        end: str | None = None,
    ) -> dict[str, Any]:
        return await _run(source, RunKind(kind), route, since, start, end)

    @app.task(name=SCHEDULED_TASK, queue=QUEUE)
    async def scheduled_run(timestamp: int, source: str) -> dict[str, Any]:
        log.info("scheduled run due", extra={"source": source, "timestamp": timestamp})
        return await _run(source, RunKind.SCHEDULED)

    for registered in registry.enabled():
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
    return app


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
) -> int:
    """Queue a run of a source for the worker, due in `delay` seconds; return the job id.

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
    task = app.tasks[RUN_TASK]
    job_id: int = await task.configure(
        lock=run_lock(source_key),
        queueing_lock=run_lock(source_key),
        schedule_in={"seconds": delay} if delay > 0 else None,
        task_kwargs=task_kwargs,
    ).defer_async()
    return job_id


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
    3. A retry, or a run on the next route, bounded by `rerun_delay`.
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
    rerun = await _automatic_run(app, runtime, decision, stored.kind)
    heal = await _queue_heal(app, runtime, incident)
    return {
        **summary,
        "status": "done",
        "incident": incident.key if incident else None,
        "state": incident.state.value if incident else None,
        "rerun": rerun,
        "heal": heal,
    }


async def _automatic_run(
    app: RunApp, runtime: HealerRuntime, decision: TriageDecision, kind: RunKind
) -> dict[str, Any] | None:
    """Queue the retry or fallback-route run a decision asks for, if any is left."""
    if Action.RETRY in decision.actions:
        action, route = Action.RETRY, decision.route
    elif Action.TRY_FALLBACK_ROUTE in decision.actions:
        action = Action.TRY_FALLBACK_ROUTE
        try:
            route = next_route(app.registry.get(decision.source_key), decision.route)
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
    if kind is RunKind.BACKFILL:
        log.info("a backfill is not run again automatically", extra=extra)
        return {**result, "status": "backfill"}
    settings = runtime.settings
    window = timedelta(seconds=settings.healer_retry_window_seconds)
    failures = await quarantined_runs(
        runtime.sessions, decision.source_key, since=runtime.clock() - window
    )
    delay = rerun_delay(failures, settings)
    if delay is None:
        log.warning(
            "automatic runs spent: %s quarantined runs in the window",
            failures,
            extra={**extra, "limit": settings.healer_retry_limit},
        )
        return {**result, "status": "spent", "failures": failures}
    try:
        job_id = await defer_run(app, decision.source_key, kind=kind, route=route, delay=delay)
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
