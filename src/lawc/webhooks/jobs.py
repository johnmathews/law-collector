"""The webhook jobs in procrastinate: the dispatcher every minute on a queue of its own,
then one job per attempt, first attempts ahead of retries.

`lawc.runs.jobs.create_app` calls `register` (docs/webhooks.md §3):

- `lawc.webhooks.dispatch`, on the `webhook-dispatch` queue (`DISPATCH_QUEUE`): matches
  new change events to watches, then queues one job per watch with a due delivery.
  Registered as a periodic job (every minute) only when the app is given a webhook
  runtime: the worker's. Its queue is its own, so it never waits behind delivery jobs
  or a run. Its `queueing_lock` keeps at most one waiting. It has no procrastinate
  `lock`: procrastinate leaves the job of a killed worker `doing` for good, and a lock
  held by such a job would stop every later dispatcher. The cursor row's `FOR UPDATE`
  keeps two dispatchers from matching at once.
- `lawc.webhooks.deliver`, on the `webhooks` queue: one attempt of one delivery, then the
  watch handed on to its next. Its queueing lock `lawc.webhook:<id>` keeps at most one
  job waiting per delivery; the claim (the watch's advisory lock and lease) keeps two
  from sending to one watch at once. A first attempt is queued with priority
  `FIRST_ATTEMPT_PRIORITY`, a retry with `RETRY_PRIORITY`: procrastinate starts the
  highest priority first, so a new event never waits behind other watches' retries.

The `runs` queue and its tasks are unchanged. `lawc.runs.worker.run_worker` runs one
procrastinate worker per queue: `webhooks` `LAWC_WEBHOOK_CONCURRENCY` jobs at a time,
`webhook-dispatch` one.
"""

from collections.abc import Callable
from datetime import datetime
from typing import Any

from procrastinate import App
from procrastinate.exceptions import AlreadyEnqueued

from lawc.webhooks.delivery import deliver
from lawc.webhooks.dispatch import dispatch
from lawc.webhooks.runtime import WebhookRuntime

WEBHOOK_QUEUE = "webhooks"
DISPATCH_QUEUE = "webhook-dispatch"
FIRST_ATTEMPT_PRIORITY = 10
RETRY_PRIORITY = 0
DISPATCH_TASK = "lawc.webhooks.dispatch"
DELIVER_TASK = "lawc.webhooks.deliver"
DISPATCH_CRON = "* * * * *"
# The dispatcher's queueing lock: at most one dispatcher job waits.
DISPATCH_LOCK = "lawc.webhooks.dispatch"
PERIODIC_ID = "webhooks"

RuntimeFactory = Callable[[], WebhookRuntime]


def delivery_lock(delivery_id: int) -> str:
    """The queueing lock of a delivery's jobs: at most one waits per delivery."""
    return f"lawc.webhook:{delivery_id}"


async def defer_delivery(
    app: App, delivery_id: int, *, at: datetime | None = None, first: bool = True
) -> bool:
    """Queue an attempt of a delivery, due at `at` (None: now), a first attempt ahead of
    retries. False when one is already waiting; that job will make the attempt."""
    try:
        await (
            app.tasks[DELIVER_TASK]
            .configure(
                queueing_lock=delivery_lock(delivery_id),
                schedule_at=at,
                priority=FIRST_ATTEMPT_PRIORITY if first else RETRY_PRIORITY,
                task_kwargs={"delivery_id": delivery_id},
            )
            .defer_async()
        )
    except AlreadyEnqueued:
        return False
    return True


def register(app: App, runtime: RuntimeFactory | None) -> None:
    """Add the webhook tasks to `app`, and the periodic dispatcher when `runtime` is given."""

    def needed() -> WebhookRuntime:
        if runtime is None:
            msg = "this app was built without a webhook runtime; it can only defer jobs"
            raise RuntimeError(msg)
        return runtime()

    async def queue(delivery_id: int, at: datetime | None, *, first: bool) -> None:
        await defer_delivery(app, delivery_id, at=at, first=first)

    @app.task(name=DELIVER_TASK, queue=WEBHOOK_QUEUE)
    async def deliver_task(delivery_id: int) -> dict[str, Any]:
        result = await deliver(needed(), delivery_id, defer=queue)
        if result is None:
            return {"delivery_id": delivery_id, "sent": False}
        return {
            "delivery_id": delivery_id,
            "sent": True,
            "attempt": result.number,
            "outcome": result.outcome,
            "status": result.delivery_status.value,
        }

    @app.task(name=DISPATCH_TASK, queue=DISPATCH_QUEUE)
    async def dispatch_task(timestamp: int) -> dict[str, int]:
        return (await dispatch(needed(), queue)).as_dict()

    if runtime is not None:
        app.periodic(cron=DISPATCH_CRON, periodic_id=PERIODIC_ID, queueing_lock=DISPATCH_LOCK)(
            dispatch_task
        )
