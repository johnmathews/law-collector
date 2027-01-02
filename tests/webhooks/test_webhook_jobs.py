"""The webhook jobs in procrastinate: the dispatcher every minute on a queue of its own,
one job per attempt of a delivery, first attempts ahead of retries."""

import json
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING, Any

import httpx2
import psycopg
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from standardwebhooks import WebhookAsymmetric

from lawc.collectors.registry import RegisteredSource, Registry
from lawc.config import Settings
from lawc.db.models.webhooks import DeliveryStatus, WebhookAttempt, WebhookDelivery
from lawc.runs.jobs import QUEUE, RUN_TASK, SCHEDULED_TASK, RunApp, conninfo_from_url, create_app
from lawc.runs.service import RunEnvironment
from lawc.webhooks import jobs as webhook_jobs
from lawc.webhooks.dispatch import dispatch
from lawc.webhooks.jobs import (
    DELIVER_TASK,
    DISPATCH_CRON,
    DISPATCH_LOCK,
    DISPATCH_TASK,
    WEBHOOK_QUEUE,
    defer_delivery,
    delivery_lock,
)
from lawc.webhooks.runtime import WebhookRuntime
from lawc.webhooks.signing import SigningKey, SigningKeyRefusedError

if TYPE_CHECKING:
    from tests.webhooks.conftest import CreateWatch, QueueOn, Receiver, Rows, Seeder


def test_without_a_webhook_runtime_only_the_tasks_are_registered(
    sources: dict[str, RegisteredSource],
) -> None:
    app = create_app(
        conninfo="postgresql://unused/x", registry=Registry(sources.values()), environment=None
    )
    assert {RUN_TASK, SCHEDULED_TASK, DISPATCH_TASK, DELIVER_TASK} <= set(app.tasks)
    assert app.tasks[RUN_TASK].queue == QUEUE == "runs"
    assert app.tasks[DELIVER_TASK].queue == WEBHOOK_QUEUE == "webhooks"
    # The dispatcher has a queue of its own: it never waits behind deliveries.
    assert app.tasks[DISPATCH_TASK].queue not in (WEBHOOK_QUEUE, QUEUE)
    assert app.tasks[DISPATCH_TASK].queue == webhook_jobs.DISPATCH_QUEUE == "webhook-dispatch"
    assert all(name != DISPATCH_TASK for name, _ in app.periodic_registry.periodic_tasks)


def test_with_a_webhook_runtime_the_dispatcher_runs_every_minute(
    sources: dict[str, RegisteredSource], runtime: WebhookRuntime
) -> None:
    app = create_app(
        conninfo="postgresql://unused/x",
        registry=Registry(sources.values()),
        environment=None,
        webhooks=lambda: runtime,
    )
    periodic = app.periodic_registry.periodic_tasks
    task = periodic[(DISPATCH_TASK, "webhooks")]
    assert task.cron == DISPATCH_CRON == "* * * * *"
    # At most one waits; the cursor row's lock, not a job lock, keeps two apart.
    assert task.configure_kwargs["queueing_lock"] == DISPATCH_LOCK
    assert task.configure_kwargs.get("lock") is None


@pytest.fixture
async def app(
    fresh_database_url: str,
    run_env: RunEnvironment,
    sources: dict[str, RegisteredSource],
    runtime: WebhookRuntime,
) -> AsyncIterator[RunApp]:
    app = create_app(
        conninfo=conninfo_from_url(fresh_database_url),
        registry=Registry(sources.values()),
        environment=lambda: run_env,
        webhooks=lambda: runtime,
    )
    async with app.open_async():
        yield app


async def test_the_worker_dispatches_and_delivers(
    app: RunApp,
    seed: "Seeder",
    create_watch: "CreateWatch",
    receiver: "Receiver",
) -> None:
    await create_watch()
    await seed.toy({"native_id": "A"})
    await app.tasks[DISPATCH_TASK].configure(lock=DISPATCH_LOCK).defer_async(timestamp=0)

    await app.run_worker_async(wait=False, install_signal_handlers=False, listen_notify=False)

    assert [r.headers["webhook-id"].startswith("msg_") for r in receiver.requests] == [True]
    jobs = await app.job_manager.list_jobs_async()
    assert {job.task_name for job in jobs} >= {DISPATCH_TASK, DELIVER_TASK}
    assert all(job.status == "succeeded" for job in jobs)


async def test_a_dispatcher_killed_mid_run_does_not_stop_the_next(
    app: RunApp,
    seed: "Seeder",
    create_watch: "CreateWatch",
    receiver: "Receiver",
) -> None:
    """procrastinate leaves the job of a killed worker `doing` for good. Were the dispatcher's
    jobs to share a procrastinate `lock`, that dead job would hold it, no dispatcher would
    run again, and no watch would get anything again."""
    await create_watch()
    await seed.toy({"native_id": "A"})
    periodic = app.periodic_registry.periodic_tasks[(DISPATCH_TASK, "webhooks")]

    async def defer_as_the_schedule_does() -> None:
        await periodic.task.configure(**periodic.configure_kwargs).defer_async(timestamp=0)

    await defer_as_the_schedule_does()
    dead_worker = await app.job_manager.register_worker()
    taken = await app.job_manager.fetch_job(queues=None, worker_id=dead_worker)
    assert taken is not None and taken.task_name == DISPATCH_TASK  # now `doing`, for good
    await defer_as_the_schedule_does()  # the next minute's

    await app.run_worker_async(wait=False, install_signal_handlers=False, listen_notify=False)
    assert len(receiver.requests) == 1


async def test_at_most_one_job_waits_per_delivery(app: RunApp) -> None:
    assert await defer_delivery(app, 41) is True
    assert await defer_delivery(app, 41) is False  # already waiting
    assert await defer_delivery(app, 42) is True
    jobs = await app.job_manager.list_jobs_async()
    assert sorted(job.queueing_lock or "" for job in jobs) == [
        delivery_lock(41),
        delivery_lock(42),
    ]


async def _let_time_pass(database_url: str) -> None:
    """As if the retry's wait were over: every waiting job and pending delivery is due. One second
    ago, as the clock of the database can run ahead of this machine's, which the sender reads."""
    async with await psycopg.AsyncConnection.connect(conninfo_from_url(database_url)) as conn:
        await conn.execute(
            "UPDATE procrastinate_jobs SET scheduled_at = now() - interval '1 second' "
            "WHERE status = 'todo'"
        )
        await conn.execute(
            "UPDATE webhook_delivery SET next_attempt_at = now() - interval '1 second' "
            "WHERE status = 'pending'"
        )


async def test_a_receiver_that_fails_three_times_then_succeeds_through_the_worker(
    app: RunApp,
    fresh_database_url: str,
    seed: "Seeder",
    create_watch: "CreateWatch",
    receiver: "Receiver",
    runtime: WebhookRuntime,
    db_rows: "Rows",
) -> None:
    """Acceptance (W15), through the real worker: the dispatcher's job, then each attempt's
    job, each failure deferring the next as a procrastinate job for its time. One
    delivery, one `webhook-id`, four requests, each verified by the official library."""
    watch = await create_watch()
    receiver.script = [500, 503, httpx2.ConnectError("connection refused")]
    await seed.toy({"native_id": "A"})
    await app.tasks[DISPATCH_TASK].configure(lock=DISPATCH_LOCK).defer_async(timestamp=0)

    for _ in range(6):
        await app.run_worker_async(wait=False, install_signal_handlers=False, listen_notify=False)
        [delivery] = await db_rows(WebhookDelivery)
        if delivery.status is not DeliveryStatus.PENDING:
            break
        waiting = [job for job in await app.job_manager.list_jobs_async() if job.status == "todo"]
        # Each failure queued the next attempt, as a retry, for the delivery's next time.
        assert [job.task_name for job in waiting] == [DELIVER_TASK]
        assert waiting[0].task_kwargs == {"delivery_id": delivery.id}
        assert waiting[0].scheduled_at is not None and delivery.next_attempt_at is not None
        assert abs((waiting[0].scheduled_at - delivery.next_attempt_at).total_seconds()) < 1
        await _let_time_pass(fresh_database_url)

    assert delivery.status is DeliveryStatus.SUCCEEDED and delivery.attempts == 4
    assert len(receiver.requests) == 4
    assert {request.headers["webhook-id"] for request in receiver.requests} == {delivery.message_id}
    verifier = WebhookAsymmetric(watch["endpoint_id"], [watch["public_key"]])
    for request in receiver.requests:
        verifier.verify(request.content, dict(request.headers))
    attempts = await db_rows(WebhookAttempt)
    assert [(a.number, a.status_code, a.succeeded) for a in attempts] == [
        (1, 500, False),
        (2, 503, False),
        (3, None, False),
        (4, 200, True),
    ]
    jobs = await app.job_manager.list_jobs_async()
    assert all(job.status == "succeeded" for job in jobs)
    assert sum(job.task_name == DELIVER_TASK for job in jobs) == 4


async def test_first_attempts_are_started_ahead_of_retries(
    app: RunApp,
    fresh_database_url: str,
    seed: "Seeder",
    create_watch: "CreateWatch",
    receiver: "Receiver",
    runtime: WebhookRuntime,
    queue_on: "QueueOn",
    db_rows: "Rows",
) -> None:
    """A retry waiting in the queue does not hold up a newer event's first attempt."""
    await create_watch()
    receiver.script = [500]
    await seed.toy({"native_id": "A"})
    await dispatch(runtime, queue_on(app))
    await app.run_worker_async(wait=False, install_signal_handlers=False, listen_notify=False)
    [retry] = await app.job_manager.list_jobs_async(status="todo")  # A's retry, queued first

    await seed.toy({"native_id": "B"})
    await dispatch(runtime, queue_on(app))
    await _let_time_pass(fresh_database_url)  # the retry is due as well now
    waiting = await app.job_manager.list_jobs_async(status="todo")
    first = next(job for job in waiting if job.id != retry.id)
    assert first.priority > retry.priority
    await app.run_worker_async(wait=False, install_signal_handlers=False, listen_notify=False)

    deliveries = {row.id: row for row in await db_rows(WebhookDelivery)}
    by_message = {row.message_id: row.id for row in deliveries.values()}
    sent = [by_message[request.headers["webhook-id"]] for request in receiver.requests]
    a, b = sorted(deliveries)
    assert sent == [a, b, a], "B's first attempt should go before A's retry"
    assert [json.loads(r.content)["type"] for r in receiver.requests] == ["change.added"] * 3


def test_the_runtime_from_production_settings_refuses_the_local_key(
    sessions: async_sessionmaker[AsyncSession], sources: dict[str, RegisteredSource]
) -> None:
    production: dict[str, Any] = {
        "env": "production",
        "database_url": "postgresql+psycopg://lawc:real@db:5432/lawc",
        "s3_access_key_id": "GKaaaaaaaaaaaaaaaaaaaaaaaa",
        "s3_secret_access_key": "x",
        "web_client_ip_header": "CF-Connecting-IP",
    }
    registry = Registry(sources.values())
    with pytest.raises(SigningKeyRefusedError):
        WebhookRuntime.from_settings(
            Settings(_env_file=None, **production), session_factory=sessions, registry=registry
        )
    key = SigningKey.generate()
    runtime = WebhookRuntime.from_settings(
        Settings(_env_file=None, webhook_signing_key=key.secret, **production),
        session_factory=sessions,
        registry=registry,
    )
    assert runtime.signing_key.public_key == key.public_key
    assert (runtime.allow_http, runtime.allow_private, runtime.timeout) == (False, False, 10.0)


def test_the_runtime_allows_http_and_private_targets_only_where_local_is_explicit(
    sessions: async_sessionmaker[AsyncSession], sources: dict[str, RegisteredSource]
) -> None:
    registry = Registry(sources.values())
    key = SigningKey.generate().secret

    def build(**values: object) -> WebhookRuntime:
        return WebhookRuntime.from_settings(
            Settings(_env_file=None, webhook_signing_key=key, **values),  # type: ignore[arg-type]
            session_factory=sessions,
            registry=registry,
        )

    implicit = build(webhook_allow_private_targets=True)
    assert (implicit.allow_http, implicit.allow_private) == (False, False)
    explicit = build(env="local", webhook_allow_private_targets=True)
    assert (explicit.allow_http, explicit.allow_private) == (True, True)
    assert build(env="local").allow_private is False
