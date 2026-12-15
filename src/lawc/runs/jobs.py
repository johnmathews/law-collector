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

procrastinate keeps its jobs in Postgres (ADR-0003); migration 0002 creates its tables.
"""

import logging
from collections.abc import Callable
from datetime import date, datetime
from typing import Any

from procrastinate import App, PsycopgConnector
from sqlalchemy.engine import make_url

from lawc.collectors.registry import Registry
from lawc.db.models import RunKind
from lawc.pipeline import VerdictProvider, default_verdict_provider, run_pipeline
from lawc.runs.locking import SourceBusyError
from lawc.runs.service import RunEnvironment
from lawc.webhooks.jobs import RuntimeFactory
from lawc.webhooks.jobs import register as register_webhooks

log = logging.getLogger("lawc.runs.jobs")

QUEUE = "runs"
RUN_TASK = "lawc.run_source"
SCHEDULED_TASK = "lawc.scheduled_run"


def run_lock(source_key: str) -> str:
    """procrastinate's lock (and queueing lock) for the run jobs of one source."""
    return f"lawc.run:{source_key}"


def conninfo_from_url(database_url: str) -> str:
    """A libpq connection string for procrastinate from an SQLAlchemy URL."""
    url = make_url(database_url).set(drivername="postgresql")
    return url.render_as_string(hide_password=False)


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
) -> RunApp:
    """The app with its tasks and one periodic job per enabled source.

    `environment` gives the tasks their `RunEnvironment` when a job runs; the worker
    builds one at start. Code that only defers jobs may pass None. `verdicts` judges
    each run (default `lawc.pipeline.default_verdict_provider()`). `webhooks` gives the
    webhook tasks their runtime, and schedules the webhook dispatcher; without it the
    webhook tasks are registered but nothing schedules them.
    """
    app = RunApp(connector=PsycopgConnector(conninfo=conninfo), registry=registry)
    provider = verdicts if verdicts is not None else default_verdict_provider()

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
    return app


async def defer_run(
    app: RunApp,
    source_key: str,
    *,
    kind: RunKind = RunKind.MANUAL,
    route: str | None = None,
    since: datetime | None = None,
    window: tuple[date, date] | None = None,
) -> int:
    """Queue a run of a source for the worker; return the job id.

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
        lock=run_lock(source_key), queueing_lock=run_lock(source_key), task_kwargs=task_kwargs
    ).defer_async()
    return job_id
