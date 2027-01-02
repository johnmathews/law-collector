"""The worker process (`lawc worker`): procrastinate's workers plus a `/metrics` server.

It discovers the registered sources, builds the procrastinate app (one periodic job per
enabled source, `lawc.runs.jobs`, the webhook tasks and the healer's), and runs jobs
until SIGTERM or SIGINT. It runs one procrastinate worker per queue on that app
(`queue_workers`): `runs` one job at a time, `webhooks` (deliveries)
`LAWC_WEBHOOK_CONCURRENCY` at a time, `webhook-dispatch` (the dispatcher) one at a time,
`healer-triage` (W12's triage jobs) one at a time, and `healer` (heal sessions) one at a
time. The daily email (`digest`) and the topics of documents (`topics`) have one each as
well. So a slow webhook receiver never holds up law collection or the dispatcher, a long
run never holds up webhooks or triage, and a heal session of up to 30 minutes holds up
nothing but the next heal: the dispatcher and triage have workers of their own because
the runs worker's one slot can be taken by a run for an hour. A signal stops them all:
each takes no new job and waits `LAWC_WORKER_SHUTDOWN_GRACE_SECONDS` for the jobs in
hand, then cuts them short, and a run cut short is closed `cancelled` and queued again
as a new job (`lawc.runs.jobs`), so a deploy waits seconds, not an hour, and is never
taken for a stall. One worker that breaks, or stops on its own, stops the others and the
process, so Docker restarts it. The metrics server answers the Compose healthcheck and
Prometheus.

At start, once the queue's tables exist, it moves any incident whose repair session
was lost with the last worker (`investigating` past twice the session timeout: a deploy
killed it mid-session) to `unhealed` (`IncidentTracker.sweep_stale`), then sets the
incident gauges from the `incident` table (`IncidentTracker.refresh_metrics`), the
last-good gauge of each enabled source from its runs (`restore_last_good`) and its verdict
gauge from its latest judged run (`restore_verdicts`, W42), so they are right after a
restart: the stale alert can fire, and a firing quarantine, held or blocked alert keeps
firing instead of resolving. Before it takes jobs it retries, or
fails, the `doing` jobs whose worker has sent no heartbeat for
`LAWC_WORKER_STALLED_AFTER_SECONDS` (`recover_stalled_jobs`, W18), and the same pass
runs every five minutes. Right after a deploy the old worker's last heartbeat is seconds
old, so the pass at start rarely finds anything: a job a killed worker left `doing` is
recovered within 5-10 minutes (300 s with no heartbeat, then the next 5-minute tick).
The staged-item retention runs every hour (`lawc.runs.jobs`). Every 30 seconds it reads
which portals are closed (`lawc_fetch_host_closed`, W61), whichever process closed them,
and the last-good and verdict gauges again (`health_shown`, W65), whichever process
released a run. As often it reads the figures of Postgres and the job queue (`machine_shown`).
Once an hour, apart from all of that, it counts the documents of every
source (`documents_counted`, W67).

`make up` starts the worker before anyone runs `make migrate` on a fresh volume. The
worker then serves /metrics and waits for migration 0002 (procrastinate's tables),
logging what to do, instead of crash-looping.
"""

import asyncio
import contextlib
import logging
import time
from collections import defaultdict
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Iterable
from typing import Any

import psycopg
from procrastinate import signals
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lawc import __version__
from lawc.collectors.registry import RegisteredSource, Registry
from lawc.config import Settings
from lawc.digest.jobs import DIGEST_QUEUE, DigestFactory, restore_last_sent
from lawc.digest.service import DigestService
from lawc.fetch import HostPolicy
from lawc.healer.incidents import IncidentTracker
from lawc.healer.metrics import AGENT, show_agent
from lawc.health.metrics import restore_last_good, restore_verdicts
from lawc.metrics import start_metrics_server
from lawc.runs.jobs import (
    HEAL_QUEUE,
    QUEUE,
    TRIAGE_QUEUE,
    HealerRuntime,
    Maintenance,
    RunApp,
    conninfo_from_url,
    create_app,
    recover_stalled_jobs,
)
from lawc.runs.machine_metrics import MACHINE, show_machine
from lawc.runs.rates import policies_by_host
from lawc.runs.rates_metrics import PORTALS_READ, show_closed, show_key_ends, show_pace
from lawc.runs.service import RunEnvironment
from lawc.runs.source_metrics import (
    DOCUMENT_COUNTS,
    SOURCES,
    count_documents,
    show_facts,
    show_sources,
)
from lawc.topics.jobs import TOPICS_QUEUE, TopicsRuntime
from lawc.webhooks.jobs import DISPATCH_QUEUE, WEBHOOK_QUEUE
from lawc.webhooks.runtime import WebhookRuntime

log = logging.getLogger("lawc.worker")

SCHEMA_POLL_SECONDS = 5.0
PORTALS_SECONDS = 30.0
PORTALS_READ_SECONDS = 10.0
PORTALS_STUCK = 3
"""How many readings of a kind may hang at once. Each can hold a connection."""
READ_END_SECONDS = 1.0
"""How long a worker that stops waits for a reading it cut off to close its connection."""
COUNT_EVERY_SECONDS = 3600.0
COUNT_AGAIN_SECONDS = 300.0
COUNT_SECONDS = 60.0
"""A count of every document takes seconds, so it has its own hour and its own time limit."""


class QueueSchemaMissingError(RuntimeError):
    """The job queue's tables did not appear in time."""


async def _queue_schema_state(conninfo: str) -> str | None:
    """None when procrastinate's tables exist, else why the worker cannot start."""
    try:
        async with await psycopg.AsyncConnection.connect(conninfo, connect_timeout=5) as conn:
            cursor = await conn.execute("SELECT to_regclass('procrastinate_jobs') IS NOT NULL")
            row = await cursor.fetchone()
    except psycopg.OperationalError as error:
        return f"the database is unreachable ({str(error).strip().splitlines()[0]})"
    if row is None or not row[0]:
        return "the job queue's tables are missing; run `make migrate` (alembic upgrade head)"
    return None


async def wait_for_queue_schema(
    conninfo: str, *, interval: float = SCHEMA_POLL_SECONDS, timeout: float | None = None
) -> None:
    """Return once procrastinate's tables exist; log why every `interval` until then.

    Raises QueueSchemaMissingError after `timeout` seconds (None: wait indefinitely).
    """
    deadline = None if timeout is None else time.monotonic() + timeout
    while (problem := await _queue_schema_state(conninfo)) is not None:
        if deadline is not None and time.monotonic() >= deadline:
            raise QueueSchemaMissingError(problem)
        log.warning("worker waiting: %s", problem)
        await asyncio.sleep(interval)


def queue_workers(settings: Settings) -> list[dict[str, Any]]:
    """procrastinate's worker options, one worker per queue."""
    workers: list[dict[str, Any]] = [
        {"name": "runs", "queues": [QUEUE], "concurrency": 1},
        {
            "name": "webhooks",
            "queues": [WEBHOOK_QUEUE],
            "concurrency": settings.webhook_concurrency,
        },
        {"name": "webhook-dispatch", "queues": [DISPATCH_QUEUE], "concurrency": 1},
        {"name": "healer-triage", "queues": [TRIAGE_QUEUE], "concurrency": 1},
        {"name": "healer", "queues": [HEAL_QUEUE], "concurrency": 1},
        {"name": "digest", "queues": [DIGEST_QUEUE], "concurrency": 1},
        {"name": "topics", "queues": [TOPICS_QUEUE], "concurrency": 1},
    ]
    for options in workers:
        # After this, procrastinate cancels the jobs still in hand (reason: shutdown).
        options["shutdown_graceful_timeout"] = settings.worker_shutdown_grace_seconds
    return workers


def daily_email(
    settings: Settings, sessions: async_sessionmaker[AsyncSession], registry: Registry
) -> DigestFactory | None:
    """What sends the daily email, or None when its settings are not complete. Some without the
    others is a mistake, so the log names what is missing; the worker collects all the same."""
    if not settings.digest_configured:
        missing = settings.digest_missing
        some = bool(settings.digest_grafana_url) or len(missing) < 3
        level = logging.WARNING if some else logging.INFO  # none at all: it is switched off
        log.log(level, "no daily email is sent: %s not set", ", ".join(missing))
        return None
    service = DigestService(settings, sessions, registry)
    return lambda: service


async def sweep_lost_sessions(tracker: IncidentTracker) -> None:
    """Move incidents whose session was lost to `unhealed`; a failure is logged, not raised."""
    try:
        lost = await tracker.sweep_stale()
    except Exception as error:  # the worker still collects; the triage job sweeps again
        log.warning("lost sessions not swept: %s", error)
        return
    for incident in lost:
        log.warning(
            "repair session lost: incident unhealed",
            extra={"source": incident.source_key, "incident": incident.key},
        )


async def refresh_incident_metrics(tracker: IncidentTracker) -> None:
    """Set `lawc_healer_incidents` from the store; a failure is logged, not raised."""
    try:
        await tracker.refresh_metrics()
    except Exception as error:  # the worker still collects without the gauge
        log.warning("incident gauge not refreshed: %s", error)


async def restore_last_good_gauges(
    sessions: async_sessionmaker[AsyncSession], sources: Iterable[str]
) -> None:
    """Set `lawc_health_last_good_run_timestamp_seconds` from the database for `sources`,
    so the stale alert works after a restart; a failure is logged, not raised."""
    try:
        restored = await restore_last_good(sessions, sources)
    except Exception as error:  # the worker still collects; each judgement sets it again
        log.warning("last-good gauge not restored: %s", error)
        return
    log.info("last-good gauge restored", extra={"sources": sorted(restored)})


async def restore_verdict_gauges(
    sessions: async_sessionmaker[AsyncSession], sources: Iterable[str]
) -> None:
    """Set `lawc_health_run_verdict` from each of `sources`' latest judged run, so a firing
    quarantine, held or blocked alert survives a restart; a failure is logged, not raised."""
    try:
        restored = await restore_verdicts(sessions, sources)
    except Exception as error:  # the worker still collects; each judgement sets it again
        log.warning("verdict gauge not restored: %s", error)
        return
    log.info(
        "verdict gauge restored",
        extra={"verdicts": {key: verdict.value for key, (_, verdict) in sorted(restored.items())}},
    )


async def _read(
    what: str,
    reading: Coroutine[object, object, object],
    hanging: set[asyncio.Task[object]],
    seconds: float | None = None,
) -> BaseException | None:
    """Wait for `reading`, but not for long; return what went wrong, if anything.

    A reading that takes too long is cancelled and left behind, not waited for: when the
    database falls silent while a session closes, a cancel does not end it for a while.
    `hanging` remembers those from one pass to the next. When the worker stops, a reading
    gets `READ_END_SECONDS` to close its connection."""
    if len(hanging) >= PORTALS_STUCK:
        reading.close()
        return TimeoutError(f"{len(hanging)} readings hang")
    task: asyncio.Task[object] = asyncio.create_task(reading, name=f"lawc read {what}")
    hanging.add(task)
    task.add_done_callback(hanging.discard)
    try:
        ended, _ = await asyncio.wait({task}, timeout=seconds or PORTALS_READ_SECONDS)
    except asyncio.CancelledError:
        task.cancel()
        await asyncio.wait({task}, timeout=READ_END_SECONDS)
        raise
    if not ended:
        task.cancel()
        return TimeoutError("no answer from the database")
    return task.exception()


async def show_health(
    sessions: async_sessionmaker[AsyncSession],
    sources: Iterable[str],
    hanging: defaultdict[str, set[asyncio.Task[object]]] | None = None,
    failing: set[str] | None = None,
) -> None:
    """Set the last-good and verdict gauges of `sources` from the database again. When that
    fails they keep their values. `failing` remembers what failed in the pass before, so an
    outage is logged when it starts and when it ends, not every 30 seconds."""
    hanging = defaultdict(set) if hanging is None else hanging
    failing = set() if failing is None else failing
    sources = list(sources)
    for what, restore in (("last good runs", restore_last_good), ("verdicts", restore_verdicts)):
        await _read_or_log(what, restore(sessions, sources), hanging[what], failing)


async def _read_or_log(
    what: str,
    reading: Coroutine[object, object, object],
    hanging: set[asyncio.Task[object]],
    failing: set[str],
    seconds: float | None = None,
) -> bool:
    """Wait for `reading` (`_read`), and log when an outage starts and when it ends. Return
    whether it was read."""
    error = await _read(what, reading, hanging, seconds)
    if error is None:
        if what in failing:
            log.info("the %s are read again", what)
        failing.discard(what)
    elif what not in failing:
        log.warning("the %s not read: %s: %s", what, type(error).__name__, error)
        failing.add(what)
    return error is None


@contextlib.asynccontextmanager
async def health_shown(
    sessions: async_sessionmaker[AsyncSession],
    sources: Iterable[str],
    every: float = PORTALS_SECONDS,
) -> AsyncIterator[None]:
    """Keep the last-good and verdict gauges right while the worker runs. `lawc release` and
    `lawc run` are processes of their own, so only the database tells the worker (W65)."""
    sources = list(sources)
    hanging: defaultdict[str, set[asyncio.Task[object]]] = defaultdict(set)
    failing: set[str] = set()

    async def show() -> None:
        await show_health(sessions, sources, hanging, failing)

    async with _repeated(show, every, "lawc health"):
        yield


@contextlib.asynccontextmanager
async def _repeated(
    show: Callable[[], Awaitable[None]], every: float, name: str
) -> AsyncIterator[None]:
    """Call `show` every `every` seconds, first after one such wait."""

    async def watch() -> None:
        while True:
            await asyncio.sleep(every)
            await show()

    watching = asyncio.create_task(watch(), name=name)
    try:
        yield
    finally:
        watching.cancel()
        await asyncio.gather(watching, return_exceptions=True)


async def show_portals(
    sessions: async_sessionmaker[AsyncSession],
    policies: dict[str, HostPolicy],
    hanging: defaultdict[str, set[asyncio.Task[object]]] | None = None,
) -> None:
    """Set the metrics of each portal; a failure is logged, and they keep their values."""
    hanging = defaultdict(set) if hanging is None else hanging
    # The closed portals first, and by themselves.
    for what, show in (("closed", show_closed), ("pace", show_pace)):
        error = await _read(what, show(sessions, policies), hanging[what])
        if error is None:
            PORTALS_READ.labels(what).set_to_current_time()
        else:  # the worker still collects; the next pass tries again
            log.warning("the portals' metrics not read: %s: %s", type(error).__name__, error)


@contextlib.asynccontextmanager
async def portals_shown(
    sessions: async_sessionmaker[AsyncSession],
    policies: dict[str, HostPolicy],
    every: float = PORTALS_SECONDS,
) -> AsyncIterator[None]:
    """Keep the metrics of each portal right while the worker runs. A backfill container is
    not scraped, so the worker reads from the tables what every process wrote."""
    hanging: defaultdict[str, set[asyncio.Task[object]]] = defaultdict(set)
    await show_portals(sessions, policies, hanging)
    async with _repeated(lambda: show_portals(sessions, policies, hanging), every, "lawc portals"):
        yield


@contextlib.asynccontextmanager
async def sources_shown(
    sessions: async_sessionmaker[AsyncSession],
    sources: Iterable[RegisteredSource],
    hosts: Iterable[str],
    every: float = PORTALS_SECONDS,
) -> AsyncIterator[None]:
    """Keep the figures of every source right while the worker runs (`source_metrics`). When a
    reading fails they all keep their values, and the time of the last reading says how old
    they are."""
    sources, hosts = list(sources), list(hosts)
    hanging: set[asyncio.Task[object]] = set()
    failing: set[str] = set()

    async def show() -> None:
        reading = show_sources(sessions, sources, hosts)
        await _read_or_log("sources' figures", reading, hanging, failing)

    await show()
    async with _repeated(show, every, "lawc sources"):
        yield


@contextlib.asynccontextmanager
async def agent_shown(
    sessions: async_sessionmaker[AsyncSession],
    settings: Settings,
    every: float = PORTALS_SECONDS,
) -> AsyncIterator[None]:
    """Keep the repair agent's figures right while the worker runs (`lawc.healer.metrics`),
    also while the agent is off. The first reading is done before any job starts, so a new
    worker knows from its start that the money is spent. Until a first reading works, as while
    the database is away, "budget exhausted" is 0, so that alert can end and come again."""
    hanging: set[asyncio.Task[object]] = set()
    failing: set[str] = set()

    async def show() -> None:
        reading = show_agent(sessions, settings)
        await _read_or_log("repair agent's figures", reading, hanging, failing)

    await show()
    async with _repeated(show, every, "lawc agent"):
        yield


@contextlib.asynccontextmanager
async def machine_shown(
    sessions: async_sessionmaker[AsyncSession],
    settings: Settings,
    hosts: Iterable[str],
    every: float = PORTALS_SECONDS,
) -> AsyncIterator[None]:
    """Keep the figures of Postgres and the job queue right while the worker runs
    (`lawc.runs.machine_metrics`). When a reading fails they keep their values, and the time
    of the last reading says how old they are."""
    hosts = list(hosts)
    at_once = {
        queue: options["concurrency"]
        for options in queue_workers(settings)
        for queue in options["queues"]
    }
    hanging: set[asyncio.Task[object]] = set()
    failing: set[str] = set()

    async def show() -> None:
        reading = show_machine(sessions, hosts, at_once)
        await _read_or_log("figures of the database and its jobs", reading, hanging, failing)

    await show()
    async with _repeated(show, every, "lawc machine"):
        yield


@contextlib.asynccontextmanager
async def documents_counted(
    sessions: async_sessionmaker[AsyncSession],
    sources: Iterable[RegisteredSource],
    every: float = COUNT_EVERY_SECONDS,
    again: float = COUNT_AGAIN_SECONDS,
) -> AsyncIterator[None]:
    """Count the documents of every source while the worker runs: at once, then `every`
    seconds, or `again` after a count that failed. Nothing waits for it: not the worker's
    start, and not the readings above; a stop gives it a second to close (`_read`). A count
    that fails leaves the last one, with its time."""
    sources = list(sources)
    hanging: set[asyncio.Task[object]] = set()
    failing: set[str] = set()

    async def watch() -> None:
        while True:
            counting = count_documents(sessions, sources)
            counted = await _read_or_log(
                "documents by type", counting, hanging, failing, COUNT_SECONDS
            )
            await asyncio.sleep(every if counted else again)

    watching = asyncio.create_task(watch(), name="lawc documents")
    try:
        yield
    finally:
        watching.cancel()
        await asyncio.gather(watching, return_exceptions=True)


async def recover_stalled_jobs_at_start(app: RunApp, settings: Settings) -> None:
    """Retry or fail the jobs a dead worker left `doing`; a failure is logged, not raised
    (the periodic job tries again)."""
    try:
        await recover_stalled_jobs(app, stalled_after=settings.worker_stalled_after_seconds)
    except Exception as error:  # the worker still collects; the 5-minute pass tries again
        log.warning("stalled jobs not recovered: %s", error)


async def _run_queue_workers(
    app: RunApp, settings: Settings, *, wait: bool, install_signal_handlers: bool
) -> None:
    """Run one procrastinate worker per queue until each has stopped.

    The signal handlers are this process's, once for all workers: SIGTERM or SIGINT
    cancels each worker's task, which procrastinate takes as a graceful stop (the jobs in
    hand get `LAWC_WORKER_SHUTDOWN_GRACE_SECONDS` to finish, then are cut short); a second
    signal then gets the default action. A worker that breaks stops the others, and its
    error is raised. So does one that stops on its own while `wait` is set (procrastinate
    re-raises the cancellation of a stop, so a worker that returns was not asked to):
    its queue would go unserved while the process looked healthy, so the process exits
    and Docker restarts it. Without `wait`, each returns once its queue is empty.
    """
    tasks = [
        asyncio.create_task(
            app.run_worker_async(wait=wait, install_signal_handlers=False, **options),
            name=f"lawc worker {options['name']}",
        )
        for options in queue_workers(settings)
    ]
    stopping = False
    asked: set[asyncio.Task[None]] = set()

    def cancel_each_once() -> None:
        # procrastinate's graceful stop awaits its loop after the first cancellation; a
        # second one would cut that short, and the worker would not unregister.
        for task in tasks:
            if task not in asked:
                asked.add(task)
                task.cancel()

    def stop() -> None:
        nonlocal stopping
        stopping = True
        log.info(
            "worker stopping: finishing the jobs in hand for up to %s s",
            settings.worker_shutdown_grace_seconds,
        )
        cancel_each_once()

    handlers = signals.on_stop(stop) if install_signal_handlers else contextlib.nullcontext()
    until = asyncio.FIRST_COMPLETED if wait else asyncio.FIRST_EXCEPTION
    try:
        with handlers:
            await asyncio.wait(tasks, return_when=until)
    finally:
        # What still runs (a sibling broke or stopped, or this coroutine was cancelled)
        # stops too, and is waited for while it finishes its jobs.
        cancel_each_once()
        await asyncio.gather(*tasks, return_exceptions=True)
    for task in tasks:
        error = None if task.cancelled() else task.exception()
        if error is not None:
            raise error
    returned = [task.get_name() for task in tasks if not task.cancelled()]
    if wait and not stopping and returned:
        msg = f"{', '.join(returned)} stopped on its own; the worker exits to be restarted"
        raise RuntimeError(msg)


async def run_worker(
    settings: Settings,
    registry: Registry | None = None,
    *,
    wait: bool = True,
    install_signal_handlers: bool = True,
    on_started: Callable[[int], None] | None = None,
) -> None:
    """Run jobs until stopped (or, with `wait=False`, until the queue is empty)."""
    registry = registry if registry is not None else Registry.discover()
    environment = RunEnvironment.from_settings(settings)
    # The heal driver inside is built when a heal job first runs, so a worker with the
    # healer off, or without a bundle folder, still collects and triages; its heal jobs
    # fail with the reason (docs/repair-agent.md §9.1).
    healer = HealerRuntime.from_settings(
        settings,
        sessions=environment.session_factory,
        blobs=environment.blobstore,
        registry=registry,
    )
    # A local stack and the server can share an internet address, and each keeps its own
    # pace: a portal would get twice the requests, and may block the address.
    schedule_sources = settings.env != "local"
    app = create_app(
        conninfo=conninfo_from_url(settings.database_url),
        registry=registry,
        environment=lambda: environment,
        # Built when a webhook job first runs, so a production worker without a signing
        # key still collects; its webhook jobs fail with the reason (docs/webhooks.md).
        webhooks=lambda: WebhookRuntime.from_settings(
            settings, session_factory=environment.session_factory, registry=registry
        ),
        healer=lambda: healer,
        maintenance=Maintenance(settings=settings, sessions=environment.session_factory),
        digest=daily_email(settings, environment.session_factory, registry),
        topics=TopicsRuntime.from_settings(settings, environment.session_factory, registry.keys()),
        schedule_sources=schedule_sources,
    )
    for what in ("closed", "pace"):  # nothing read yet, also while it waits for Postgres
        PORTALS_READ.labels(what).set(0)
    SOURCES.show([], read_at=0)
    DOCUMENT_COUNTS.show([], read_at=0)
    AGENT.show([], read_at=0)
    MACHINE.show([], read_at=0)
    # Both from the settings, so also while the database is away.
    show_facts(registry)
    policies = policies_by_host(registry)
    show_key_ends(policies, settings)
    server = start_metrics_server(settings.metrics_port)
    try:
        log.info(
            "worker started",
            extra={
                "version": __version__,
                "metrics_port": server.port,
                "sources": registry.keys(),
                "scheduled": [s.key for s in registry.enabled() if schedule_sources],
                "queues": {
                    options["name"]: options["concurrency"] for options in queue_workers(settings)
                },
            },
        )
        if not schedule_sources:
            log.info("LAWC_ENV=local: no source is scheduled; `lawc run <key>` runs one by hand")
        if on_started is not None:
            on_started(server.port)
        await wait_for_queue_schema(conninfo_from_url(settings.database_url))
        await sweep_lost_sessions(healer.tracker)
        await refresh_incident_metrics(healer.tracker)
        # Those whose daily runs publish: of any other the age of a verdict says nothing.
        enabled = [s.key for s in registry.enabled() if not s.config.collect_only]
        await restore_last_good_gauges(environment.session_factory, enabled)
        await restore_verdict_gauges(environment.session_factory, enabled)
        if settings.digest_configured:
            await restore_last_sent(environment.session_factory)
        async with (
            health_shown(environment.session_factory, enabled),
            portals_shown(environment.session_factory, policies),
            sources_shown(environment.session_factory, registry, policies),
            agent_shown(environment.session_factory, settings),
            machine_shown(environment.session_factory, settings, policies),
            documents_counted(environment.session_factory, registry),
            app.open_async(),
        ):
            await recover_stalled_jobs_at_start(app, settings)
            await _run_queue_workers(
                app, settings, wait=wait, install_signal_handlers=install_signal_handlers
            )
        log.info("worker stopped")
    finally:
        server.stop()
        await environment.aclose()
