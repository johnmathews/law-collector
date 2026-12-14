"""The worker process (`lawc worker`): procrastinate's worker plus a `/metrics` server.

It discovers the registered sources, builds the procrastinate app (one periodic job per
enabled source, `lawc.runs.jobs`), and runs jobs until SIGTERM or SIGINT. procrastinate
installs the signal handlers and finishes the job in hand before it stops. The metrics
server answers the Compose healthcheck and Prometheus.

`make up` starts the worker before anyone runs `make migrate` on a fresh volume. The
worker then serves /metrics and waits for migration 0002 (procrastinate's tables),
logging what to do, instead of crash-looping.
"""

import asyncio
import logging
import time
from collections.abc import Callable

import psycopg

from lawc import __version__
from lawc.collectors.registry import Registry
from lawc.config import Settings
from lawc.metrics import start_metrics_server
from lawc.runs.jobs import conninfo_from_url, create_app
from lawc.runs.service import RunEnvironment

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
            },
        )
        if on_started is not None:
            on_started(server.port)
        await wait_for_queue_schema(conninfo_from_url(settings.database_url))
        async with app.open_async():
            await app.run_worker_async(wait=wait, install_signal_handlers=install_signal_handlers)
        log.info("worker stopped")
    finally:
        server.stop()
        await environment.aclose()
