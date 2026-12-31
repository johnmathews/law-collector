"""The daily email's two jobs, on a queue of their own (docs/daily-email.md section 5).

- `lawc.digest.due` looks every 15 minutes from 11:00 to 14:45 in Amsterdam whether the email of
  the day was sent, is being sent, or waits to be, and queues it when none of these is so.
- `lawc.digest.send` makes the email of one day and sends it, once. When that fails the job
  fails, and the next look queues another. So a mail service or a worker that is away at 11:00
  costs minutes, and nothing remembers a try except the job table.

The queue has one slot and no run is on it, so sending never waits for a run or holds one up.

This module is imported by `lawc.runs.jobs`, so what makes the email (`lawc.digest.service`,
which reads the runs) is handed to it.
"""

import logging
from collections.abc import Callable
from datetime import UTC, date, datetime, time
from typing import Any, Protocol

from procrastinate import App
from prometheus_client import Counter, Gauge
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lawc.digest.facts import AMSTERDAM

log = logging.getLogger("lawc.digest")

DIGEST_QUEUE = "digest"
DUE_TASK = "lawc.digest.due"
SEND_TASK = "lawc.digest.send"
CRON = "*/15 11-14 * * *"
"""In Amsterdam's time. The owner chose 11:00: the second read of a quiet day is done by then."""
SEND_AT = time(11, 0)
DUE_LOCK = "lawc.digest.due"
PERIODIC_ID = "digest"

SENDS = Counter(
    "lawc_digest_sends", "Tries to send the daily email, by what became of them.", ["result"]
)
for _result in ("sent", "failed"):
    SENDS.labels(_result)
LAST_SENT = Gauge(
    "lawc_digest_last_sent_timestamp_seconds",
    "When the last daily email was sent. 0 when none is known, and until the worker has looked.",
)


class Digest(Protocol):
    """What the jobs need of `lawc.digest.service.DigestService`."""

    sessions: async_sessionmaker[AsyncSession]

    async def deliver(self, day: date) -> None:
        """Make the email of `day` and send it. Raises when it was not sent."""
        ...


DigestFactory = Callable[[], Digest]


def send_lock(day: date) -> str:
    """The queueing lock of a day's email: at most one waits."""
    return f"lawc.digest:{day.isoformat()}"


def moment_of(day: date) -> datetime:
    """The moment that the email of `day` is about."""
    return datetime.combine(day, SEND_AT, AMSTERDAM)


_IN_HAND = text("""
    SELECT status::text FROM procrastinate_jobs
    WHERE task_name = :task AND args->>'day' = :day
      AND status IN ('todo', 'doing', 'succeeded')
    LIMIT 1
""")
_LAST = text("""
    SELECT max(event.at) FROM procrastinate_events AS event
    JOIN procrastinate_jobs AS job ON job.id = event.job_id
    WHERE job.task_name = :task AND event.type = 'succeeded'
""")


_LAST_DAY = text("""
    SELECT max(args->>'day') FROM procrastinate_jobs
    WHERE task_name = :task AND status = 'succeeded' AND args->>'day' < :day
""")


async def last_sent_day(sessions: async_sessionmaker[AsyncSession], day: date) -> date | None:
    """The last day before `day` whose email was sent, from the job table; None when unknown."""
    async with sessions() as session:
        last = await session.scalar(_LAST_DAY, {"task": SEND_TASK, "day": day.isoformat()})
    return None if last is None else date.fromisoformat(last)


async def restore_last_sent(sessions: async_sessionmaker[AsyncSession]) -> None:
    """Show when the last email was sent, from the job table, for a worker that just started.

    A failure is logged: the worker still collects. The time stays 0 then, and also when the
    table knows of no email. The alert reads 0 as "not sent"."""
    try:
        async with sessions() as session:
            last = await session.scalar(_LAST, {"task": SEND_TASK})
    except Exception as error:
        log.warning("the time of the last daily email is not known: %s", type(error).__name__)
        return
    if last is not None:
        LAST_SENT.set(last.timestamp())


def register(app: App, digest: DigestFactory | None) -> None:
    """Add the two tasks to `app`, and schedule the first when `digest` is given."""

    def needed() -> Digest:
        if digest is None:
            msg = "this app was built without the daily email; it can only defer jobs"
            raise RuntimeError(msg)
        return digest()

    @app.task(name=SEND_TASK, queue=DIGEST_QUEUE)
    async def send_task(day: str) -> dict[str, Any]:
        try:
            await needed().deliver(date.fromisoformat(day))
        except Exception:
            SENDS.labels("failed").inc()
            raise
        SENDS.labels("sent").inc()
        LAST_SENT.set(datetime.now(UTC).timestamp())
        return {"day": day, "sent": True}

    @app.task(name=DUE_TASK, queue=DIGEST_QUEUE)
    async def due_task(timestamp: int) -> dict[str, Any]:
        day = datetime.fromtimestamp(timestamp, AMSTERDAM).date()
        async with needed().sessions() as session:
            status = await session.scalar(_IN_HAND, {"task": SEND_TASK, "day": day.isoformat()})
        if status is not None:
            return {"day": day.isoformat(), "queued": False, "status": status}
        await app.configure_task(SEND_TASK, queueing_lock=send_lock(day)).defer_async(
            day=day.isoformat()
        )
        return {"day": day.isoformat(), "queued": True}

    if digest is not None:
        app.periodic(
            cron=CRON, periodic_id=PERIODIC_ID, tzinfo=AMSTERDAM.key, queueing_lock=DUE_LOCK
        )(due_task)
