"""The worker process (`lawc worker`): procrastinate's workers plus a `/metrics` server.

It discovers the registered sources, builds the procrastinate app (one periodic job per
enabled source, `lawc.runs.jobs`, the webhook tasks and the healer's), and runs jobs
until SIGTERM or SIGINT. It runs one procrastinate worker per queue on that app
(`queue_workers`): `runs` one job at a time, `webhooks` (deliveries)
`LAWC_WEBHOOK_CONCURRENCY` at a time, `webhook-dispatch` (the dispatcher) one at a time,
`healer-triage` (W12's triage jobs) one at a time, and `healer` (heal sessions) one at a
time. So a slow webhook receiver never holds up law collection or the dispatcher, a long
run never holds up webhooks or triage, and a heal session of up to 30 minutes holds up
nothing but the next heal: the dispatcher and triage have workers of their own because
the runs worker's one slot can be taken by a run for an hour. A signal stops them all,
each finishing the jobs in hand; one that breaks stops the others. The metrics server
answers the Compose healthcheck and Prometheus.

At start, once the queue's tables exist, it moves any incident whose repair session
was lost with the last worker (`investigating` past twice the session timeout: a deploy
killed it mid-session) to `unhealed` (`IncidentTracker.sweep_stale`), then sets the
incident gauges from the `incident` table (`IncidentTracker.refresh_metrics`), so they
are right after a restart.

`make up` starts the worker before anyone runs `make migrate` on a fresh volume. The
worker then serves /metrics and waits for migration 0002 (procrastinate's tables),
logging what to do, instead of crash-looping.
"""

import asyncio
import contextlib
import logging
import time
from collections.abc import Callable
from typing import Any

import psycopg
from procrastinate import signals

from lawc import __version__
from lawc.collectors.registry import Registry
from lawc.config import Settings
from lawc.healer.incidents import IncidentTracker
from lawc.metrics import start_metrics_server
from lawc.runs.jobs import (
    HEAL_QUEUE,
    QUEUE,
    TRIAGE_QUEUE,
    HealerRuntime,
    RunApp,
    conninfo_from_url,
    create_app,
)
from lawc.runs.service import RunEnvironment
from lawc.webhooks.jobs import DISPATCH_QUEUE, WEBHOOK_QUEUE
from lawc.webhooks.runtime import WebhookRuntime

log = logging.getLogger("lawc.worker")

SCHEMA_POLL_SECONDS = 5.0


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
    return [
        {"name": "runs", "queues": [QUEUE], "concurrency": 1},
        {
            "name": "webhooks",
            "queues": [WEBHOOK_QUEUE],
            "concurrency": settings.webhook_concurrency,
        },
        {"name": "webhook-dispatch", "queues": [DISPATCH_QUEUE], "concurrency": 1},
        {"name": "healer-triage", "queues": [TRIAGE_QUEUE], "concurrency": 1},
        {"name": "healer", "queues": [HEAL_QUEUE], "concurrency": 1},
    ]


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


async def _run_queue_workers(
    app: RunApp, settings: Settings, *, wait: bool, install_signal_handlers: bool
) -> None:
    """Run one procrastinate worker per queue until each has stopped.

    The signal handlers are this process's, once for all workers: SIGTERM or SIGINT
    cancels each worker's task, which procrastinate takes as a graceful stop (the jobs in
    hand finish first); a second signal then gets the default action. A worker that
    breaks stops the others, and its error is raised.
    """
    tasks = [
        asyncio.create_task(
            app.run_worker_async(wait=wait, install_signal_handlers=False, **options),
            name=f"lawc worker {options['name']}",
        )
        for options in queue_workers(settings)
    ]

    def stop() -> None:
        log.info("worker stopping: finishing the jobs in hand")
        for task in tasks:
            task.cancel()

    handlers = signals.on_stop(stop) if install_signal_handlers else contextlib.nullcontext()
    try:
        with handlers:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
    finally:
        # What still runs (a sibling broke, or this coroutine was cancelled) stops too,
        # and is waited for while it finishes its jobs.
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    for task in tasks:
        error = None if task.cancelled() else task.exception()
        if error is not None:
            raise error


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
    )
    server = start_metrics_server(settings.metrics_port)
    try:
        log.info(
            "worker started",
            extra={
                "version": __version__,
                "metrics_port": server.port,
                "sources": registry.keys(),
                "scheduled": [source.key for source in registry.enabled()],
                "queues": {
                    options["name"]: options["concurrency"] for options in queue_workers(settings)
                },
            },
        )
        if on_started is not None:
            on_started(server.port)
        await wait_for_queue_schema(conninfo_from_url(settings.database_url))
        await sweep_lost_sessions(healer.tracker)
        await refresh_incident_metrics(healer.tracker)
        async with app.open_async():
            await _run_queue_workers(
                app, settings, wait=wait, install_signal_handlers=install_signal_handlers
            )
        log.info("worker stopped")
    finally:
        server.stop()
        await environment.aclose()
