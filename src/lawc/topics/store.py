"""Keep the answers and the topics they give, and count what was spent."""

from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime

from sqlalchemy import func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from lawc.db.models.topics import AskedFor, TopicAnswer, TopicLostTokens, WorkTopic
from lawc.topics.jev import (
    DOLLARS_PER_TOKEN,
    MODEL,
    MOST_TOKENS,
    QUESTIONS_VERSION,
    TRIES,
    JevAnswer,
)
from lawc.topics.model import TOPIC_IDS
from lawc.topics.rule import Answer, topics_of
from lawc.topics.text import Opening, opening_of

MOST_DOLLARS = TRIES * MOST_TOKENS * DOLLARS_PER_TOKEN
"""The most that one question can cost, when each of its tries is paid for."""
_LOCK_CLASS = 0x746F70  # "top"


def _some(probabilities: Mapping[str, float]) -> dict[str, float]:
    return {topic: p for topic, p in probabilities.items() if p}


def answer_of(row: TopicAnswer) -> Answer:
    """The stored answer as the rule takes it."""
    none = dict.fromkeys(TOPIC_IDS, 0.0)
    return Answer(none | row.yes, row.choice, none | row.choices)


async def lock_work(session: AsyncSession, work_id: int) -> None:
    """Keep the job and the fill from settling one work at once, until the transaction ends."""
    await session.execute(
        text("SELECT pg_advisory_xact_lock(:class, hashint8(:work))"),
        {"class": _LOCK_CLASS, "work": work_id},
    )


async def set_topics(
    session: AsyncSession, work_id: int, answer_id: int, topics: Sequence[str]
) -> bool:
    """Make `topics` those of the work, the main one first. Return whether the set changed."""
    now = datetime.now(UTC)
    rows = await session.scalars(
        select(WorkTopic).where(WorkTopic.work_id == work_id, WorkTopic.until.is_(None))
    )
    had = {row.topic: row for row in rows}
    for topic, row in had.items():
        if topic not in topics:
            row.until = now
    for position, topic in enumerate(topics, start=1):
        if topic in had:
            had[topic].position = position
            had[topic].answer_id = answer_id
        else:
            session.add(
                WorkTopic(
                    work_id=work_id,
                    topic=topic,
                    position=position,
                    answer_id=answer_id,
                    since=now,
                )
            )
    await session.flush()
    return had.keys() != set(topics)


async def known_answer(session: AsyncSession, work_id: int, opening: Opening) -> TopicAnswer | None:
    """The answer about exactly this text, if it was ever asked."""
    found: TopicAnswer | None = await session.scalar(
        select(TopicAnswer).where(
            TopicAnswer.work_id == work_id,
            TopicAnswer.questions_version == QUESTIONS_VERSION,
            TopicAnswer.sent_sha256 == opening.sha256,
        )
    )
    return found


async def keep_answer(
    session: AsyncSession, work_id: int, opening: Opening, said: JevAnswer, asked_for: AskedFor
) -> None:
    """Keep what was paid for. The topics do not change until `settle`."""
    kept = await session.scalar(
        pg_insert(TopicAnswer)
        .values(
            work_id=work_id,
            model=MODEL,
            questions_version=QUESTIONS_VERSION,
            sent_sha256=opening.sha256,
            language=opening.language,
            yes=_some(said.answer.yes),
            choices=_some(said.answer.choices),
            choice=said.answer.choice,
            input_tokens=said.input_tokens,
            asked_for=asked_for,
        )
        .on_conflict_do_nothing()
        .returning(TopicAnswer.id)
    )
    # The job and the fill can ask about one text at once. Both are paid for, and one is kept.
    lost = said.lost_tokens + (said.input_tokens if kept is None else 0)
    await keep_lost(session, asked_for, lost)


async def keep_lost(session: AsyncSession, asked_for: AskedFor, tokens: int) -> None:
    """Count what may have been paid for without an answer to show for it."""
    if tokens:
        session.add(
            TopicLostTokens(
                asked_for=asked_for, questions_version=QUESTIONS_VERSION, input_tokens=tokens
            )
        )
        await session.flush()


async def settle(session: AsyncSession, work_id: int, today: date) -> Opening | None:
    """Give the work the topics of its text as it is now.

    Returns the text that still has to be asked about, or None when nothing is left to do: the
    text has its answer, or there is no text. The text is read here, under the lock, so an
    answer about a text that was corrected in the meantime never gives the topics."""
    await lock_work(session, work_id)
    opening = await opening_of(session, work_id, today)
    if opening is None:
        return None
    answer = await known_answer(session, work_id, opening)
    if answer is None:
        return opening
    if not answer.current:
        await session.execute(
            update(TopicAnswer)
            .where(TopicAnswer.work_id == work_id, TopicAnswer.current)
            .values(current=False)
        )
        answer.current = True
        await session.flush()
    await set_topics(session, work_id, answer.id, topics_of(answer_of(answer)))
    return None


async def spent_dollars(
    session: AsyncSession, asked_for: AskedFor, since: datetime | None = None
) -> float:
    """What the questions cost since `since`, or what all of this version of them cost.

    What may have been paid for without an answer counts too."""
    tokens = 0
    for table in (TopicAnswer, TopicLostTokens):
        query = select(func.coalesce(func.sum(table.input_tokens), 0)).where(
            table.asked_for == asked_for
        )
        if since is None:
            query = query.where(table.questions_version == QUESTIONS_VERSION)
        else:
            query = query.where(table.asked_at >= since)
        tokens += int(await session.scalar(query) or 0)
    return tokens * DOLLARS_PER_TOKEN
