"""Migration 0009 and the tables of the shared pace (W61)."""

from collections.abc import Callable

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from lawc.db.models.fetch import FetchHost, FetchHostEvent, FetchHostEventKind

EU = "publications.europa.eu"


async def test_the_evidence_known_before_the_record_says_where_it_comes_from(
    session: AsyncSession,
) -> None:
    events = list(await session.scalars(select(FetchHostEvent).order_by(FetchHostEvent.at)))
    assert events
    assert {event.kind for event in events} == {FetchHostEventKind.KNOWN}
    assert all(event.origin and event.origin.startswith(("run ", "docs/")) for event in events)
    bot_checks = [event for event in events if "x-amzn-waf-action" in event.why]
    assert [(event.host, event.origin) for event in bot_checks] == [(EU, "run 10")]
    # The known evidence changes no rate: every host still has its start rate.
    assert await session.scalar(select(func.count()).select_from(FetchHost)) == 0


@pytest.mark.parametrize(
    "values",
    [
        "('Portal.Example', NULL, NULL, NULL)",
        "('a.example', now(), 'john', NULL)",
        "('a.example', now(), NULL, 'a bot check')",
        "('a.example', NULL, NULL, 'a bot check')",
    ],
)
async def test_a_host_is_lowercase_and_a_closed_one_says_who_and_why(
    session: AsyncSession, values: str
) -> None:
    insert = f"INSERT INTO fetch_host (host, closed_at, closed_by, closed_reason) VALUES {values}"  # noqa: S608
    with pytest.raises(IntegrityError):
        async with session.begin_nested():
            await session.execute(text(insert))


async def test_an_event_needs_who_and_why(session: AsyncSession) -> None:
    for who, why in (("", "because"), ("john", "")):
        with pytest.raises(IntegrityError):
            async with session.begin_nested():
                session.add(FetchHostEvent(host=EU, kind=FetchHostEventKind.NOTE, who=who, why=why))


def test_0010_going_down_keeps_an_ended_pause_as_a_note(
    empty_database_url: str, make_alembic_config: Callable[[str], Config]
) -> None:
    config = make_alembic_config(empty_database_url)
    command.upgrade(config, "head")
    engine = create_engine(empty_database_url)
    insert = text(
        "INSERT INTO fetch_host_event (host, kind, who, why) "
        "VALUES ('a.example', 'resumed', 'john', 'they are back')"
    )
    kept = text("SELECT kind, who, why FROM fetch_host_event WHERE host = 'a.example'")
    try:
        with engine.begin() as connection:
            connection.execute(insert)
        command.downgrade(config, "0009")
        with engine.connect() as connection:
            [row] = connection.execute(kept)
        assert tuple(row) == ("note", "john", "a pause ended early: they are back")
        with pytest.raises(IntegrityError), engine.begin() as connection:
            connection.execute(insert)
        command.upgrade(config, "head")
        with engine.begin() as connection:
            connection.execute(insert)
    finally:
        engine.dispose()


def test_0009_goes_down_and_up_again(
    empty_database_url: str, make_alembic_config: Callable[[str], Config]
) -> None:
    config = make_alembic_config(empty_database_url)
    command.upgrade(config, "head")
    command.downgrade(config, "0008")
    engine = create_engine(empty_database_url)
    try:
        with engine.connect() as connection:
            left = connection.scalar(
                text("SELECT count(*) FROM pg_tables WHERE tablename LIKE 'fetch\\_%'")
            )
        assert left == 1  # fetch_state, of 0001
        command.upgrade(config, "head")
        with engine.connect() as connection:
            known = connection.scalar(text("SELECT count(*) FROM fetch_host_event"))
        assert known and known > 0
    finally:
        engine.dispose()
