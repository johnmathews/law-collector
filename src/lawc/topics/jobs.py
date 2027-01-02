"""The topics' job: every five minutes, on a queue of its own with one slot.

So it never waits for a run or holds one up. A pass takes at most `WORKS_A_PASS` documents and ends
by itself; what is left waits for the next one. Off while the key or the sources are not set.
docs/specs/270102-law-topics.md, section 4.
"""

import logging
from collections.abc import Callable, Collection
from dataclasses import dataclass
from typing import Any

from procrastinate import App
from prometheus_client import Counter, Gauge
from pydantic import SecretStr
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lawc.config import Settings
from lawc.db.models import Source, Work
from lawc.db.models.topics import AskedFor, TopicTodo
from lawc.topics.jev import JevClient
from lawc.topics.store import spent_dollars
from lawc.topics.work import GIVEN_UP_AFTER, Ended, Tally, month_start, one_pass

log = logging.getLogger("lawc.topics")

TOPICS_QUEUE = "topics"
TASK = "lawc.topics.ask"
CRON = "*/5 * * * *"
LOCK = "lawc.topics.ask"
PERIODIC_ID = "topics"

DOCUMENTS = Counter(
    "lawc_topics_documents", "Documents that the topics' job dealt with, by result.", ["result"]
)
for _result in ("answered", "settled", "failed"):
    DOCUMENTS.labels(_result)
LAST_PASS = Gauge(
    "lawc_topics_last_pass_timestamp_seconds",
    "When the topics' job last ended a pass, or when the worker started. 0 while topics are off.",
)
ENDED = Gauge(
    "lawc_topics_last_pass_ended",
    "1 for why the last pass ended: done, cap (the month's money is spent), made_way (the daily "
    "runs or a publication come first), busy (the service gives no answer) or stopped (the key is "
    "refused, the credit is gone or another model answers).",
    ["reason"],
)
WAITING = Gauge("lawc_topics_waiting", "Documents that wait for their topics.")
OLDEST = Gauge(
    "lawc_topics_oldest_waiting_timestamp_seconds",
    "Since when the document that waits longest for its topics waits. 0 when none does.",
)
FAILING = Gauge(
    "lawc_topics_failing",
    f"Documents that got no answer {GIVEN_UP_AFTER} times. They are tried once a day.",
)
SPENT = Gauge("lawc_topics_spent_dollars", "What the topics' job spent this month.")
CAP = Gauge("lawc_topics_cap_dollars", "What the topics' job may spend in a month.")


@dataclass(frozen=True, slots=True)
class TopicsRuntime:
    """What the job uses."""

    sessions: async_sessionmaker[AsyncSession]
    key: SecretStr
    sources: frozenset[str]
    cap: float
    client: Callable[[SecretStr], JevClient] = JevClient

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        sessions: async_sessionmaker[AsyncSession],
        known: Collection[str],
    ) -> "TopicsRuntime | None":
        """None while topics are off. A source that is not in `known` is a slip of the pen: the log
        says so, and the others get their topics."""
        if not settings.topics_configured:
            return None
        sources = settings.topics_source_set
        if unknown := sorted(sources - set(known)):
            log.error("LAWC_TOPICS_SOURCES names no source of ours: %s", ", ".join(unknown))
        if not (sources := sources.intersection(known)):
            return None
        return cls(
            sessions=sessions,
            key=settings.topics_jev_api_key,
            sources=sources,
            cap=settings.topics_month_cap_dollars,
        )


async def show(runtime: TopicsRuntime, tally: Tally) -> None:
    """Set the metrics after a pass."""
    async with runtime.sessions() as session:
        now = (await session.execute(select(func.now()))).scalar_one()
        waits = TopicTodo.tries < GIVEN_UP_AFTER
        row = (
            await session.execute(
                select(
                    func.count().filter(waits).label("waiting"),
                    func.min(TopicTodo.added_at).filter(waits).label("oldest"),
                    func.count().filter(~waits).label("failing"),
                )
                .select_from(TopicTodo)
                .join(Work, Work.id == TopicTodo.work_id)
                .join(Source, Source.id == Work.source_id)
                .where(Source.key.in_(runtime.sources))  # one switched off since waits for nothing
            )
        ).one()
        spent = await spent_dollars(session, AskedFor.JOB, month_start(now))
    DOCUMENTS.labels("answered").inc(tally.answered)
    DOCUMENTS.labels("settled").inc(tally.settled)
    DOCUMENTS.labels("failed").inc(tally.failed)
    for reason in Ended:
        ENDED.labels(reason.value).set(reason is tally.ended)
    WAITING.set(row.waiting)
    OLDEST.set(row.oldest.timestamp() if row.oldest is not None else 0)
    FAILING.set(row.failing)
    SPENT.set(spent)
    CAP.set(runtime.cap)
    LAST_PASS.set(now.timestamp())


def register(app: App, runtime: TopicsRuntime | None) -> None:
    """Add the task to `app`, and schedule it when `runtime` is given."""

    @app.task(name=TASK, queue=TOPICS_QUEUE)
    async def ask_task(timestamp: int) -> dict[str, Any]:
        if runtime is None:
            msg = "topics are off: LAWC_TOPICS_JEV_API_KEY or LAWC_TOPICS_SOURCES is not set"
            raise RuntimeError(msg)
        async with runtime.client(runtime.key) as jev:
            tally = await one_pass(runtime.sessions, jev, sources=runtime.sources, cap=runtime.cap)
        await show(runtime, tally)
        if tally.errors:
            log.warning(
                "some documents got no topics",
                extra={"ended": tally.ended.value, "errors": tally.errors[:5]},
            )
        return {
            "ended": tally.ended.value,
            "answered": tally.answered,
            "settled": tally.settled,
            "failed": tally.failed,
            "dollars": round(tally.dollars, 4),
        }

    if runtime is not None:
        LAST_PASS.set_to_current_time()  # so the alert also sees a job that never ends a pass
        app.periodic(cron=CRON, periodic_id=PERIODIC_ID, queueing_lock=LOCK)(ask_task)
