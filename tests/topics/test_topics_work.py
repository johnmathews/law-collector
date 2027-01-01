"""The job's pass, the fill and the stored topics, on a real Postgres."""

import asyncio
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lawc.db.models import ChangeEvent, Expression, Tombstone, TombstoneReason
from lawc.db.models.topics import (
    AskedFor,
    TopicAnswer,
    TopicCursor,
    TopicLostTokens,
    TopicTodo,
    WorkTopic,
)
from lawc.pipeline.publish import source_publish_lock
from lawc.topics import rule, store, work
from lawc.topics.jev import DOLLARS_PER_TOKEN, MOST_TOKENS
from lawc.topics.store import MOST_DOLLARS, spent_dollars
from lawc.topics.text import opening_of
from lawc.topics.work import Ended, Tally, apply_rule, fill, one_pass, seconds_of_quiet

if TYPE_CHECKING:
    from tests.topics.conftest import Jev, Library
else:
    Jev = Library = Any

Sessions = async_sessionmaker[AsyncSession]
TODAY = date(2027, 1, 2)
SOURCES = frozenset({"one"})
DEAREST = MOST_TOKENS * DOLLARS_PER_TOKEN


def _room_for(questions: int) -> float:
    """A cap at which so many of the dearest questions are asked: each needs room for its tries."""
    return (questions - 0.5) * DEAREST + MOST_DOLLARS


async def _pass(sessions: Sessions, jev: Jev, *, cap: float = 5.0) -> Tally:
    async with jev.client() as client:
        return await one_pass(sessions, client, sources=SOURCES, cap=cap)


async def _fill(sessions: Sessions, jev: Jev, *, cap: float = 40.0, **more: Any) -> Tally:
    async with jev.client() as client:
        return await fill(sessions, client, sources=SOURCES, cap=cap, **more)


async def _topics(sessions: Sessions, work_id: int) -> list[str]:
    async with sessions() as session:
        rows = await session.scalars(
            select(WorkTopic.topic)
            .where(WorkTopic.work_id == work_id, WorkTopic.until.is_(None))
            .order_by(WorkTopic.position)
        )
        return list(rows)


async def _count(sessions: Sessions, table: type[Any]) -> int:
    async with sessions() as session:
        return await session.scalar(select(func.count()).select_from(table)) or 0


@pytest.fixture
async def started(sessions: Sessions, jev: Jev) -> None:
    """The job has run before, on an empty feed."""
    await _pass(sessions, jev)


# --- the text that stands for a document ------------------------------------------------ #


async def test_the_text_is_the_newest_version_that_has_started(
    sessions: Sessions, library: Library
) -> None:
    for year in (2019, 2025, 2028):
        work_id = await library.add("a", f"of {year}", valid_from=date(year, 1, 1))
    later = await library.add("b", "of 2029", valid_from=date(2029, 1, 1))
    await library.add("b", "of 2028", valid_from=date(2028, 1, 1))
    async with sessions() as session:
        now = await opening_of(session, work_id, TODAY)
        to_come = await opening_of(session, later, TODAY)
        assert now is not None and now.title == "of 2025"
        assert to_come is not None and to_come.title == "of 2028"


async def test_the_text_is_in_english_then_dutch_then_german(
    sessions: Sessions, library: Library
) -> None:
    for known, language in enumerate(("fr", "de", "nl", "en")):
        # The other languages have a newer version: the language comes first.
        started = date(2024 - known, 1, 1)
        work_id = await library.add("a", language, language=language, valid_from=started)
        async with sessions() as session:
            opening = await opening_of(session, work_id, TODAY)
        assert opening is not None and opening.language == language


async def test_only_the_start_of_the_text_is_read(sessions: Sessions, library: Library) -> None:
    pieces = ["a" * 3000, "  ", "b" * 3000, "c" * 3000]
    work_id = await library.add("a", "t", "\n".join(pieces))
    async with sessions() as session:
        opening = await opening_of(session, work_id, TODAY)
    assert opening is not None
    assert opening.text == "a" * 3000 + "\n" + "b" * 499


async def test_a_document_that_is_withdrawn_or_empty_has_no_text(
    sessions: Sessions, library: Library
) -> None:
    empty = await library.add("a", "t", " ")
    gone = await library.add("b", "t")
    async with sessions.begin() as session:
        session.add(Tombstone(work_id=gone, reason=TombstoneReason.SOURCE_WITHDRAWN))
    async with sessions() as session:
        assert await opening_of(session, empty, TODAY) is None
        assert await opening_of(session, gone, TODAY) is None


# --- the job ---------------------------------------------------------------------------- #


async def test_the_job_starts_at_the_newest_event(
    sessions: Sessions, library: Library, jev: Jev
) -> None:
    await library.add("old", "tax")
    assert (await _pass(sessions, jev)).answered == 0
    new = await library.add("new", "customs transport")
    tally = await _pass(sessions, jev)
    assert (tally.ended, tally.answered) == (Ended.DONE, 1)
    assert [asked["title"] for asked in jev.asked] == ["customs transport"]
    assert await _topics(sessions, new) == ["customs", "transport"]
    assert await _count(sessions, TopicTodo) == 0


async def test_another_source_is_not_asked_about(
    sessions: Sessions, library: Library, jev: Jev, started: None
) -> None:
    await library.add("a", "tax", source="two")
    await _pass(sessions, jev)
    assert jev.asked == [] and await _count(sessions, TopicTodo) == 0


async def test_a_correction_of_the_text_gives_new_topics_and_keeps_the_old(
    sessions: Sessions, library: Library, jev: Jev, started: None
) -> None:
    work_id = await library.add("a", "customs transport")
    await _pass(sessions, jev)
    await library.correct(work_id, "transport tax")
    await _pass(sessions, jev)
    assert await _topics(sessions, work_id) == ["transport", "tax"]
    async with sessions() as session:
        rows = await session.execute(
            select(WorkTopic.topic, WorkTopic.until.is_(None)).order_by(WorkTopic.id)
        )
        assert [tuple(row) for row in rows] == [
            ("customs", False),
            ("transport", True),
            ("tax", True),
        ]


async def test_the_same_text_is_paid_for_once(
    sessions: Sessions, library: Library, jev: Jev, started: None
) -> None:
    work_id = await library.add("a", "tax")
    await _pass(sessions, jev)
    await library.correct(work_id, "tax")
    await library.correct(work_id, "food")
    await _pass(sessions, jev)
    await library.correct(work_id, "tax")
    tally = await _pass(sessions, jev)
    assert (tally.answered, tally.settled) == (0, 1)
    assert [asked["title"] for asked in jev.asked] == ["tax", "food"]
    assert await _topics(sessions, work_id) == ["tax"]


async def test_a_document_can_have_no_topic(
    sessions: Sessions, library: Library, jev: Jev, started: None
) -> None:
    work_id = await library.add("a", "Mededelingen")
    await _pass(sessions, jev)
    assert await _topics(sessions, work_id) == []
    async with sessions() as session:
        answer = (await session.scalars(select(TopicAnswer))).one()
    assert (answer.current, answer.choice, answer.yes) == (True, None, {})


async def test_topics_leave_the_document_and_the_feed_alone(
    sessions: Sessions, library: Library, jev: Jev, started: None
) -> None:
    work_id = await library.add("a", "tax")

    async def all_of_it() -> list[Any]:
        async with sessions() as session:
            versions = text("SELECT to_jsonb(e) FROM expression e ORDER BY id")
            works = text("SELECT to_jsonb(w) FROM work w ORDER BY id")
            return [
                list(await session.scalars(versions)),
                list(await session.scalars(works)),
                await session.scalar(select(func.count()).select_from(ChangeEvent)),
            ]

    before = await all_of_it()
    await _pass(sessions, jev)
    assert await _topics(sessions, work_id) == ["tax"]
    assert await all_of_it() == before


async def test_a_text_that_changes_while_the_question_is_out_gets_no_old_topics(
    sessions: Sessions, library: Library, jev: Jev, started: None
) -> None:
    work_id = await library.add("a", "tax")

    async def correct() -> None:
        jev.during = None
        await library.correct(work_id, "food", event=False)

    jev.during = correct
    tally = await _pass(sessions, jev)
    assert (tally.answered, tally.failed) == (0, 1)
    assert await _topics(sessions, work_id) == []
    # The answer was paid for, so it is kept.
    assert await _count(sessions, TopicAnswer) == 1
    async with sessions.begin() as session:
        await session.execute(update(TopicTodo).values(not_before=func.now()))
    await _pass(sessions, jev)
    assert await _topics(sessions, work_id) == ["food"]


async def test_a_document_that_fails_waits_longer_each_time_and_holds_up_no_other(
    sessions: Sessions, library: Library, jev: Jev, started: None
) -> None:
    bad = await library.add("a", "bad")
    good = await library.add("b", "tax")
    jev.trouble["bad"] = 422
    waits = []
    for _ in range(2):
        tally = await _pass(sessions, jev)
        assert (tally.ended, tally.failed) == (Ended.DONE, 1)
        async with sessions.begin() as session:
            todo = (await session.scalars(select(TopicTodo))).one()
            waits.append(todo.not_before - datetime.now(UTC))
            todo.not_before = datetime.now(UTC) - timedelta(minutes=1)
    assert (todo.work_id, todo.tries) == (bad, 2)
    assert todo.last_error is not None and "HTTP 422" in todo.last_error
    assert [round(wait / timedelta(hours=1)) for wait in waits] == [1, 2]
    assert await _topics(sessions, good) == ["tax"]
    # Another text is another chance.
    await library.correct(bad, "food")
    await _pass(sessions, jev)
    assert await _topics(sessions, bad) == ["food"]


@pytest.mark.parametrize(("tries", "days"), [(work.GIVEN_UP_AFTER, 0), (1, 2)])
async def test_a_correction_starts_the_wait_again_only_for_one_that_was_given_up(
    sessions: Sessions, library: Library, jev: Jev, started: None, tries: int, days: int
) -> None:
    work_id = await library.add("a", "bad")
    jev.trouble |= {"bad": 422, "worse": 422}
    await _pass(sessions, jev)
    async with sessions.begin() as session:
        long_ago = datetime.now(UTC) - timedelta(days=2)
        await session.execute(update(TopicTodo).values(tries=tries, added_at=long_ago))
    await library.correct(work_id, "worse")
    await _pass(sessions, jev)
    async with sessions() as session:
        todo = (await session.scalars(select(TopicTodo))).one()
    assert todo.tries == 1
    assert (datetime.now(UTC) - todo.added_at).days == days


@pytest.mark.parametrize(("status", "ended"), [(401, Ended.STOPPED), (529, Ended.BUSY)])
async def test_a_service_that_gives_no_answer_ends_the_pass_and_all_still_wait(
    sessions: Sessions, library: Library, jev: Jev, started: None, status: int, ended: Ended
) -> None:
    for name in "abcdefgh":
        await library.add(name, "tax")
    jev.trouble["tax"] = status
    tally = await _pass(sessions, jev)
    assert (tally.ended, tally.answered, tally.failed) == (ended, 0, 0)
    assert len(jev.asked) <= work.AT_ONCE * 6
    jev.trouble.clear()
    assert (await _pass(sessions, jev)).answered == 8


async def test_the_month_has_a_cap(
    sessions: Sessions, library: Library, jev: Jev, started: None
) -> None:
    for name in "abcdefgh":
        await library.add(name, "tax")
    jev.tokens = 64_000  # the most a question can cost
    tally = await _pass(sessions, jev, cap=_room_for(3))
    assert (tally.ended, tally.answered) == (Ended.CAP, 3)
    assert (await _pass(sessions, jev, cap=_room_for(3))).answered == 0
    assert await _count(sessions, TopicTodo) == 5
    # Last month's questions do not count.
    async with sessions.begin() as session:
        await session.execute(update(TopicAnswer).values(asked_at=func.now() - timedelta(days=32)))
    assert (await _pass(sessions, jev, cap=_room_for(3))).answered == 3


async def test_answers_that_cannot_be_used_count_against_the_cap(
    sessions: Sessions, library: Library, jev: Jev
) -> None:
    for name in "abcdefgh":
        await library.add(name, "unreadable")
    jev.trouble["unreadable"] = 200  # without a body: nothing says what it cost
    first = await _fill(sessions, jev, cap=_room_for(3))
    assert (first.ended, first.failed) == (Ended.CAP, 3)
    assert first.dollars == pytest.approx(3 * DEAREST)
    async with sessions() as session:
        assert await spent_dollars(session, AskedFor.FILL) == pytest.approx(3 * DEAREST)
    # Started again, it does not forget them.
    assert (await _fill(sessions, jev, cap=_room_for(3))).failed == 0
    assert len(jev.asked) == 3


async def test_another_model_ends_the_fill_at_once(
    sessions: Sessions, library: Library, jev: Jev
) -> None:
    for name in range(40):
        await library.add(str(name), "tax")
    jev.model = "jev-1.17.0"
    tally = await _fill(sessions, jev)
    assert (tally.ended, tally.answered) == (Ended.STOPPED, 0)
    assert len(jev.asked) <= work.FILL_AT_ONCE
    assert tally.dollars == pytest.approx(len(jev.asked) * jev.tokens * DOLLARS_PER_TOKEN)


async def test_a_text_that_the_job_and_the_fill_both_asked_about_counts_twice(
    sessions: Sessions, library: Library, jev: Jev
) -> None:
    await library.add("a", "tax")

    async def the_job_was_first() -> None:
        jev.during = None
        assert (await _fill(sessions, jev)).answered == 1

    jev.during = the_job_was_first
    assert (await _fill(sessions, jev)).answered == 1
    assert await _count(sessions, TopicAnswer) == 1
    assert await _count(sessions, TopicLostTokens) == 1
    async with sessions() as session:
        spent = await spent_dollars(session, AskedFor.FILL)
    assert spent == pytest.approx(2 * jev.tokens * DOLLARS_PER_TOKEN)


async def test_the_job_stands_still_for_the_daily_runs(
    sessions: Sessions, library: Library, jev: Jev, started: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    await library.add("a", "tax")
    monkeypatch.setattr(work, "seconds_of_quiet", lambda now: 60.0)
    assert (await _pass(sessions, jev)).ended is Ended.MADE_WAY
    assert jev.asked == [] and await _count(sessions, TopicTodo) == 0


async def test_the_job_makes_way_for_a_publication_also_halfway(
    sessions: Sessions, library: Library, jev: Jev, started: None
) -> None:
    for name in range(40):
        await library.add(str(name), "tax")
    async with sessions() as publisher:

        async def publish() -> None:
            jev.during = None
            await source_publish_lock(publisher, 1)

        jev.during = publish
        halfway = await _pass(sessions, jev)
        assert halfway.ended is Ended.MADE_WAY
        assert 1 <= halfway.answered <= 2 * work.AT_ONCE
        assert (await _pass(sessions, jev)).answered == 0
        await publisher.rollback()
    assert (await _pass(sessions, jev)).answered == 40 - halfway.answered


async def test_the_fill_waits_for_a_publication(
    sessions: Sessions, library: Library, jev: Jev, monkeypatch: pytest.MonkeyPatch
) -> None:
    await library.add("a", "tax")
    monkeypatch.setattr(work, "PUBLISHING_WAIT", 0.01)
    async with sessions() as publisher:
        await source_publish_lock(publisher, 1)
        filling = asyncio.create_task(_fill(sessions, jev))
        await asyncio.sleep(0.3)
        assert jev.asked == [] and not filling.done()
        await publisher.rollback()
    assert (await filling).answered == 1


async def test_a_long_feed_is_read_in_parts(
    sessions: Sessions,
    library: Library,
    jev: Jev,
    started: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(work, "EVENTS_AT_ONCE", 2)
    for name in "abcde":
        await library.add(name, "tax")
    assert (await _pass(sessions, jev)).answered == 5
    async with sessions() as session:
        newest = await session.scalar(select(func.max(ChangeEvent.id)))
        assert await session.scalar(select(TopicCursor.last_event_id)) == newest


# --- the fill --------------------------------------------------------------------------- #


async def test_the_fill_asks_about_every_document_once(
    sessions: Sessions, library: Library, jev: Jev, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(work, "PAGE", 2)
    works = [await library.add(name, "tax") for name in "abcde"]
    await library.add("empty", "tax", " ")
    await library.add("other", "tax", source="two")
    left_out = await library.add("left out", "tax")
    tally = await _fill(sessions, jev, without=["left out"])
    assert (tally.answered, tally.settled, tally.ended) == (5, 1, Ended.DONE)
    assert [await _topics(sessions, w) for w in works] == [["tax"]] * 5
    assert await _topics(sessions, left_out) == []
    assert (await _fill(sessions, jev, without=["left out"])).answered == 0
    assert len(jev.asked) == 5


async def test_the_fill_stops_at_its_cap_and_goes_on_from_there(
    sessions: Sessions, library: Library, jev: Jev
) -> None:
    for name in "abcde":
        await library.add(name, "tax")
    jev.tokens = 64_000
    first = await _fill(sessions, jev, cap=_room_for(2))
    assert (first.ended, first.answered) == (Ended.CAP, 2)
    # The cap counts earlier starts too.
    assert (await _fill(sessions, jev, cap=_room_for(2))).answered == 0
    assert (await _fill(sessions, jev, cap=_room_for(9))).answered == 3
    async with sessions() as session:
        spent = await spent_dollars(session, AskedFor.FILL)
        assert spent == pytest.approx(5 * DEAREST)
        assert await spent_dollars(session, AskedFor.JOB) == 0


async def test_the_fill_can_look_at_a_few_documents_first(
    sessions: Sessions, library: Library, jev: Jev
) -> None:
    for name in "abcde":
        await library.add(name, "tax")
    assert (await _fill(sessions, jev, most=3)).answered == 3


async def test_the_fill_stands_still_for_the_daily_runs(
    sessions: Sessions, library: Library, jev: Jev, monkeypatch: pytest.MonkeyPatch
) -> None:
    await library.add("a", "tax")
    quiet = iter([0.01])
    monkeypatch.setattr(work, "seconds_of_quiet", lambda now: next(quiet, 0.0))
    said: list[str] = []
    tally = await _fill(sessions, jev, say=said.append)
    assert tally.answered == 1 and said[0].startswith("the daily runs come first")


@pytest.mark.parametrize(
    ("moment", "minutes"),
    [
        (datetime(2027, 1, 2, 4, 59, tzinfo=UTC), 0),
        (datetime(2027, 1, 2, 5, 0, tzinfo=UTC), 105),
        (datetime(2027, 1, 2, 6, 44, tzinfo=UTC), 1),
        (datetime(2027, 1, 2, 6, 45, tzinfo=UTC), 0),
        (datetime(2027, 7, 2, 5, 0, tzinfo=UTC), 45),  # summer time
    ],
)
def test_the_daily_runs_come_first(moment: datetime, minutes: int) -> None:
    assert seconds_of_quiet(moment) == minutes * 60


# --- another cut-off -------------------------------------------------------------------- #


async def test_another_cutoff_counts_again_without_a_question(
    sessions: Sessions, library: Library, jev: Jev, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(work, "PAGE", 2)
    works = [await library.add(name, "tax food") for name in "abc"]
    await _fill(sessions, jev)
    asked = len(jev.asked)
    assert await apply_rule(sessions) == (3, 0)
    for module in (work, store):
        monkeypatch.setattr(module, "topics_of", lambda answer: rule.topics_of(answer, 0.96))
    assert await apply_rule(sessions) == (3, 3)
    assert [await _topics(sessions, w) for w in works] == [["tax"]] * 3
    assert len(jev.asked) == asked


async def test_the_title_may_be_missing(sessions: Sessions, library: Library, jev: Jev) -> None:
    work_id = await library.add("a", "tax")
    async with sessions.begin() as session:
        await session.execute(update(Expression).values(title=None))
    await _fill(sessions, jev)
    assert jev.asked[0]["title"] == "" and await _topics(sessions, work_id) == []
