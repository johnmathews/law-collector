"""The worker process (`lawc worker`): procrastinate's workers plus a `/metrics` server.

It discovers the registered sources, builds the procrastinate app (one periodic job per
enabled source, `lawc.runs.jobs`, and the webhook tasks), and runs jobs until SIGTERM or
SIGINT. It runs one procrastinate worker per queue on that app (`queue_workers`): `runs`
one job at a time, `webhooks` (deliveries) `LAWC_WEBHOOK_CONCURRENCY` at a time, and
`webhook-dispatch` (the dispatcher) one at a time. So a slow webhook receiver never holds
up law collection or the dispatcher, and a long run never holds up webhooks: the
dispatcher has a worker of its own because the runs worker's one slot can be taken by a
run for an hour. A signal stops all three, each finishing the jobs in hand; one that
breaks stops the others. The metrics server answers the Compose healthcheck and
Prometheus.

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
from lawc.metrics import start_metrics_server
from lawc.runs.jobs import QUEUE, RunApp, conninfo_from_url, create_app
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
    ]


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
    app = create_app(
        conninfo=conninfo_from_url(settings.database_url),
        registry=registry,
        environment=lambda: environment,
        # Built when a webhook job first runs, so a production worker without a signing
        # key still collects; its webhook jobs fail with the reason (docs/webhooks.md).
        webhooks=lambda: WebhookRuntime.from_settings(
            settings, session_factory=environment.session_factory, registry=registry
        ),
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
        async with app.open_async():
            await _run_queue_workers(
                app, settings, wait=wait, install_signal_handlers=install_signal_handlers
            )
        log.info("worker stopped")
    finally:
        server.stop()
        await environment.aclose()
