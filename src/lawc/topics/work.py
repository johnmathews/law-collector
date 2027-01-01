"""Ask about the documents that need it: one pass of the job, and the fill of all documents.

The job follows the change feed with a cursor of its own (`topic_cursor`), so a run knows nothing of
topics and never waits for them. The feed holds published changes only, corrections too, and the
database makes its ids visible in order. No transaction is open while a question is out.
"""

import asyncio
import logging
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from enum import StrEnum
from zoneinfo import ZoneInfo

from sqlalchemy import case, delete, func, literal, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lawc.db.models import ChangeEvent, Source, Work
from lawc.db.models.topics import AskedFor, TopicAnswer, TopicCursor, TopicTodo
from lawc.pipeline.publish import PUBLISH_LOCK_CLASS
from lawc.topics.jev import (
    DOLLARS_PER_TOKEN,
    QUESTIONS_VERSION,
    JevBusyError,
    JevClient,
    JevError,
    JevStoppedError,
)
from lawc.topics.rule import topics_of
from lawc.topics.store import (
    MOST_DOLLARS,
    answer_of,
    keep_answer,
    keep_lost,
    lock_work,
    set_topics,
    settle,
    spent_dollars,
)

log = logging.getLogger("lawc.topics")

Sessions = async_sessionmaker[AsyncSession]

AMSTERDAM = ZoneInfo("Europe/Amsterdam")
AT_ONCE = 4
FILL_AT_ONCE = 8
EVENTS_AT_ONCE = 5000
WORKS_A_PASS = 500
PAGE = 200
LONGEST_WAIT = timedelta(hours=24)
GIVEN_UP_AFTER = 5
"""Tries after which a document no longer counts as waiting. It is still tried once a day."""
QUIET_FROM, QUIET_UNTIL = time(6, 0), time(7, 45)
"""In Amsterdam's time: the daily runs. Nothing is asked then."""
PUBLISHING_WAIT = 30.0


class Ended(StrEnum):
    """Why asking ended."""

    DONE = "done"
    CAP = "cap"  # the money for it is spent
    BUSY = "busy"  # the service is over its limit or out of reach
    MADE_WAY = "made_way"  # the daily runs or a publication come first
    STOPPED = "stopped"  # the key is refused, the credit is gone or another model answers


@dataclass(slots=True)
class Tally:
    """What became of the documents."""

    ended: Ended = Ended.DONE
    answered: int = 0
    settled: int = 0  # without a question: the text was asked about before, or there is none
    failed: int = 0
    dollars: float = 0.0
    errors: list[str] = field(default_factory=list)


@dataclass(slots=True)
class _Budget:
    """Never more than `cap`, also with several questions out at once."""

    cap: float
    spent: float
    reserved: float = 0.0
    changed: asyncio.Condition = field(default_factory=asyncio.Condition)

    async def reserve(self) -> bool:
        """Set aside the most that a question can cost, which is far more than most do. So wait for
        the questions that are out before saying that the money is spent."""
        async with self.changed:
            while self.spent + self.reserved + MOST_DOLLARS > self.cap:
                if not self.reserved:
                    return False
                await self.changed.wait()
            self.reserved += MOST_DOLLARS
            return True

    async def settle(self, dollars: float) -> None:
        async with self.changed:
            self.spent += dollars
            self.reserved -= MOST_DOLLARS
            if self.reserved < MOST_DOLLARS / 2:  # nothing is out: no remains of the sums
                self.reserved = 0.0
            self.changed.notify_all()


_PUBLISHING = text("""
    SELECT EXISTS (
        SELECT 1 FROM pg_locks
        WHERE locktype = 'advisory' AND granted AND objsubid = 2
          AND database = (SELECT oid FROM pg_database WHERE datname = current_database())
          AND classid::bigint = :publish_lock
    )
""")


async def publishing(sessions: Sessions) -> bool:
    """Whether a run is being published or released: both hold their source's publish lock."""
    async with sessions() as session:
        return bool(await session.scalar(_PUBLISHING, {"publish_lock": PUBLISH_LOCK_CLASS}))


def seconds_of_quiet(now: datetime) -> float:
    """How long the daily runs still need the machine for themselves; 0 outside their time."""
    local = now.astimezone(AMSTERDAM)
    if not QUIET_FROM <= local.time() < QUIET_UNTIL:
        return 0.0
    return (datetime.combine(local.date(), QUIET_UNTIL, AMSTERDAM) - local).total_seconds()


async def must_make_way(sessions: Sessions) -> bool:
    """Whether the job stands still: in the time of the daily runs and during a publication."""
    return seconds_of_quiet(datetime.now(UTC)) > 0 or await publishing(sessions)


def _today() -> date:
    return datetime.now(AMSTERDAM).date()


async def _ask_one(
    sessions: Sessions,
    jev: JevClient,
    work_id: int,
    asked_for: AskedFor,
    budget: _Budget,
    tally: Tally,
) -> bool:
    """Settle one work, with a question when its text has no answer yet. Raises JevError.

    Returns False when there was no money left for the question."""
    async with sessions.begin() as session:
        opening = await settle(session, work_id, _today())
    if opening is None:
        tally.settled += 1
        return True
    if not await budget.reserve():
        return False
    tokens = 0
    try:
        said = await jev.ask(opening.title, opening.text)
        tokens = said.input_tokens + said.lost_tokens
        async with sessions.begin() as session:
            await keep_answer(session, work_id, opening, said, asked_for)
    except JevError as error:
        tokens = error.lost_tokens
        async with sessions.begin() as session:
            await keep_lost(session, asked_for, tokens)
        raise
    finally:
        tally.dollars += tokens * DOLLARS_PER_TOKEN
        await budget.settle(tokens * DOLLARS_PER_TOKEN)
    async with sessions.begin() as session:
        left = await settle(session, work_id, _today())
    if left is not None:
        msg = "the text changed while the question was out"
        raise JevError(msg)
    tally.answered += 1
    return True


async def _ask_all(
    sessions: Sessions,
    jev: JevClient,
    work_ids: Sequence[int],
    asked_for: AskedFor,
    budget: _Budget,
    tally: Tally,
    *,
    at_once: int,
) -> dict[int, str | None]:
    """Ask about `work_ids` in order, until done or until there is a reason to end.

    Returns the works that were dealt with: None for one that is settled, else why it failed."""
    dealt: dict[int, str | None] = {}
    waiting = iter(work_ids)

    async def one_after_another() -> None:
        for work_id in waiting:
            if tally.ended is not Ended.DONE:
                return
            if asked_for is AskedFor.JOB and await must_make_way(sessions):
                tally.ended = Ended.MADE_WAY
                return
            try:
                done = await _ask_one(sessions, jev, work_id, asked_for, budget, tally)
            except JevStoppedError as error:
                tally.ended = Ended.STOPPED
                tally.errors.append(str(error))
            except JevBusyError as error:
                if tally.ended is Ended.DONE:
                    tally.ended = Ended.BUSY
                tally.errors.append(str(error))
            except JevError as error:
                tally.failed += 1
                tally.errors.append(f"work {work_id}: {error}")
                dealt[work_id] = str(error)
            else:
                if done:
                    dealt[work_id] = None
                elif tally.ended is Ended.DONE:
                    tally.ended = Ended.CAP

    async with asyncio.TaskGroup() as group:
        for _ in range(at_once):
            group.create_task(one_after_another())
    return dealt


# --- the job --------------------------------------------------------------------------- #


async def read_feed(session: AsyncSession, sources: Collection[str]) -> int:
    """Put the works of the next change events on the list. Return how many events were read.

    The first time it starts at the newest event: what came before is for `lawc topics fill`."""
    last = await session.scalar(select(TopicCursor.last_event_id).with_for_update())
    if last is None:
        await session.execute(
            pg_insert(TopicCursor)
            .from_select(
                ["id", "last_event_id"],
                select(literal(1), func.coalesce(func.max(ChangeEvent.id), 0)),
            )
            .on_conflict_do_nothing()
        )
        return 0
    events = (
        select(ChangeEvent.id, ChangeEvent.work_id)
        .where(ChangeEvent.id > last)
        .order_by(ChangeEvent.id)
        .limit(EVENTS_AT_ONCE)
        .cte("events")
    )
    read = (await session.execute(select(func.count(), func.max(events.c.id)))).one()
    if not read[0]:
        return 0
    await session.execute(
        pg_insert(TopicTodo)
        .from_select(
            ["work_id"],
            select(events.c.work_id)
            .distinct()
            .join(Work, Work.id == events.c.work_id)
            .join(Source, Source.id == Work.source_id)
            .where(Source.key.in_(sources)),
        )
        .on_conflict_do_update(
            index_elements=[TopicTodo.work_id],
            # New text, new chances: what failed before says nothing of it. One that was given up
            # waits from now on; any other keeps its time, or a busy feed would hide a long wait.
            set_={
                "added_at": case(
                    (TopicTodo.tries >= GIVEN_UP_AFTER, func.now()), else_=TopicTodo.added_at
                ),
                "not_before": func.now(),
                "tries": 0,
                "last_error": None,
            },
        )
    )
    await session.execute(update(TopicCursor).values(last_event_id=read[1], updated_at=func.now()))
    return int(read[0])


def month_start(now: datetime) -> datetime:
    """The start of the month in Amsterdam: the job's cap counts from there."""
    return now.astimezone(AMSTERDAM).replace(day=1, hour=0, minute=0, second=0, microsecond=0)


async def one_pass(
    sessions: Sessions, jev: JevClient, *, sources: Collection[str], cap: float
) -> Tally:
    """Read the feed, then ask about the works on the list that are due.

    It makes way for the daily runs and for a publication, also halfway."""
    if await must_make_way(sessions):
        return Tally(ended=Ended.MADE_WAY)
    while True:
        async with sessions.begin() as session:
            if await read_feed(session, sources) < EVENTS_AT_ONCE:
                break
    now = datetime.now(UTC)
    async with sessions() as session:
        due = (
            await session.scalars(
                select(TopicTodo.work_id)
                .join(Work, Work.id == TopicTodo.work_id)
                .join(Source, Source.id == Work.source_id)
                .where(TopicTodo.not_before <= func.now(), Source.key.in_(sources))
                .order_by(TopicTodo.added_at, TopicTodo.work_id)
                .limit(WORKS_A_PASS)
            )
        ).all()
        spent = await spent_dollars(session, AskedFor.JOB, month_start(now))
    tally = Tally()
    dealt = await _ask_all(
        sessions, jev, due, AskedFor.JOB, _Budget(cap, spent), tally, at_once=AT_ONCE
    )
    async with sessions.begin() as session:
        settled = [work_id for work_id, error in dealt.items() if error is None]
        await session.execute(delete(TopicTodo).where(TopicTodo.work_id.in_(settled)))
        for work_id, error in dealt.items():
            if error is not None:
                tries = await session.scalar(
                    select(TopicTodo.tries).where(TopicTodo.work_id == work_id)
                )
                wait = min(timedelta(hours=2 ** (tries or 0)), LONGEST_WAIT)
                await session.execute(
                    update(TopicTodo)
                    .where(TopicTodo.work_id == work_id)
                    .values(
                        tries=TopicTodo.tries + 1, not_before=func.now() + wait, last_error=error
                    )
                )
    return tally


# --- the fill -------------------------------------------------------------------------- #

_WITHOUT_TOPICS = text("""
    SELECT work.id FROM work
    JOIN source ON source.id = work.source_id
    WHERE source.key = ANY(:sources) AND work.id > :after
      AND NOT (work.native_id = ANY(:without))
      AND NOT EXISTS (SELECT 1 FROM tombstone WHERE tombstone.work_id = work.id)
      AND EXISTS (
          SELECT 1 FROM expression
          JOIN expression_provision AS ep ON ep.expression_id = expression.id
          WHERE expression.work_id = work.id
      )
      AND NOT EXISTS (
          SELECT 1 FROM topic_answer AS answer
          WHERE answer.work_id = work.id AND answer.current
            AND answer.questions_version = :version
      )
    ORDER BY work.id LIMIT :most
""")


async def works_without_topics(
    session: AsyncSession,
    *,
    sources: Collection[str],
    without: Collection[str] = (),
    after: int = 0,
    most: int | None = None,
) -> list[int]:
    """The works that were never asked about with the questions of today, by id."""
    found = await session.scalars(
        _WITHOUT_TOPICS,
        {
            "sources": list(sources),
            "without": list(without),
            "after": after,
            "version": QUESTIONS_VERSION,
            "most": most,
        },
    )
    return list(found)


async def fill(
    sessions: Sessions,
    jev: JevClient,
    *,
    sources: Collection[str],
    cap: float,
    without: Collection[str] = (),
    most: int | None = None,
    say: Callable[[str], None] = log.info,
) -> Tally:
    """Ask about every work that has no answer yet. Started again, it goes on where it was.

    `cap` counts all that the fill ever spent on the questions of today, not this start alone."""
    tally, after, seen = Tally(), 0, 0
    async with sessions() as session:
        budget = _Budget(cap, await spent_dollars(session, AskedFor.FILL))
    while tally.ended is Ended.DONE and (most is None or seen < most):
        if quiet := seconds_of_quiet(datetime.now(UTC)):
            say("the daily runs come first: waiting until 07:45 in Amsterdam")
            await asyncio.sleep(quiet)
        while await publishing(sessions):
            await asyncio.sleep(PUBLISHING_WAIT)
        page = PAGE if most is None else min(PAGE, most - seen)
        async with sessions() as session:
            works = await works_without_topics(
                session, sources=sources, without=without, after=after, most=page
            )
        if not works:
            break
        await _ask_all(sessions, jev, works, AskedFor.FILL, budget, tally, at_once=FILL_AT_ONCE)
        after, seen = works[-1], seen + len(works)
        say(
            f"{tally.answered} answered, {tally.failed} failed, "
            f"${budget.spent:.2f} of ${cap:.2f} spent"
        )
    return tally


async def apply_rule(sessions: Sessions) -> tuple[int, int]:
    """Count the topics again from the stored answers, after another cut-off. Asks nothing.

    Returns how many works were counted, and how many got another set of topics."""
    after = counted = changed = 0
    while True:
        async with sessions.begin() as session:
            works = (
                await session.scalars(
                    select(TopicAnswer.work_id)
                    .where(TopicAnswer.current, TopicAnswer.work_id > after)
                    .order_by(TopicAnswer.work_id)
                    .limit(PAGE)
                )
            ).all()
            for work_id in works:
                await lock_work(session, work_id)
                # Read under the lock: the job may have another answer by now.
                answer = (
                    await session.scalars(
                        select(TopicAnswer).where(
                            TopicAnswer.work_id == work_id, TopicAnswer.current
                        )
                    )
                ).one()
                changed += await set_topics(
                    session, work_id, answer.id, topics_of(answer_of(answer))
                )
        if not works:
            return counted, changed
        after, counted = works[-1], counted + len(works)
