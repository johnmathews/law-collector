"""Web sessions: random tokens stored as hashes, two lifetimes, revocation."""

import hashlib
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lawc.accounts.sessions import (
    csrf_token_for,
    end_session,
    session_for,
    start_session,
)
from lawc.config import Settings
from lawc.db.models.accounts import AccountSession

if TYPE_CHECKING:
    from collections.abc import Callable

    from tests.accounts.conftest import MakeAccount

NOW = datetime(2026, 12, 14, 17, 0, tzinfo=UTC)


async def _row(sessions: async_sessionmaker[AsyncSession], session_id: int) -> AccountSession:
    async with sessions() as session:
        row = await session.get(AccountSession, session_id)
        assert row is not None
        return row


async def test_a_session_token_is_random_and_only_its_hash_is_stored(
    make_account: "MakeAccount",
    sessions: async_sessionmaker[AsyncSession],
    make_settings: "Callable[..., Settings]",
) -> None:
    settings = make_settings()
    account = await make_account()
    async with sessions.begin() as session:
        first = await start_session(
            session, account_id=account.id, settings=settings, now=NOW, user_agent="x" * 500
        )
        second = await start_session(session, account_id=account.id, settings=settings, now=NOW)
    assert first.token != second.token
    assert len(first.token) >= 43
    row = await _row(sessions, first.session_id)
    assert row.token_sha256 == hashlib.sha256(first.token.encode()).hexdigest()
    async with sessions() as session:
        stored = " ".join(
            str(value)
            for r in (await session.scalars(select(AccountSession))).all()
            for value in vars(r).values()
        )
    assert first.token not in stored and first.csrf_token not in stored
    assert row.expires_at == NOW + timedelta(hours=settings.web_session_max_age_hours)
    assert row.user_agent is not None and len(row.user_agent) == 200
    assert first.csrf_token == csrf_token_for(first.token) != csrf_token_for(second.token)


async def test_a_session_is_found_by_its_token_with_its_account(
    make_account: "MakeAccount",
    sessions: async_sessionmaker[AsyncSession],
    make_settings: "Callable[..., Settings]",
) -> None:
    settings = make_settings()
    account = await make_account(username="ana", display_name="Ana")
    async with sessions.begin() as session:
        started = await start_session(session, account_id=account.id, settings=settings, now=NOW)
    async with sessions.begin() as session:
        active = await session_for(session, started.token, settings=settings, now=NOW)
        assert active is not None
        assert (active.account_id, active.email, active.username, active.display_name) == (
            account.id,
            "ana@example.com",
            "ana",
            "Ana",
        )
        assert active.csrf_token == started.csrf_token
        changed = started.token[:-1] + ("B" if started.token.endswith("A") else "A")
        for wrong in ("", "x", started.token + "x", changed):
            assert await session_for(session, wrong, settings=settings, now=NOW) is None


async def test_a_session_ends_at_its_absolute_lifetime_however_active(
    make_account: "MakeAccount",
    sessions: async_sessionmaker[AsyncSession],
    make_settings: "Callable[..., Settings]",
) -> None:
    settings = make_settings(web_session_max_age_hours=48, web_session_idle_hours=24)
    account = await make_account()
    async with sessions.begin() as session:
        started = await start_session(session, account_id=account.id, settings=settings, now=NOW)
    for hours in (12, 24, 36, 47):
        async with sessions.begin() as session:
            moment = NOW + timedelta(hours=hours)
            assert await session_for(session, started.token, settings=settings, now=moment)
    async with sessions.begin() as session:
        end = NOW + timedelta(hours=48)
        assert await session_for(session, started.token, settings=settings, now=end) is None


async def test_a_session_ends_after_the_idle_timeout(
    make_account: "MakeAccount",
    sessions: async_sessionmaker[AsyncSession],
    make_settings: "Callable[..., Settings]",
) -> None:
    settings = make_settings(web_session_idle_hours=1)
    account = await make_account()
    async with sessions.begin() as session:
        started = await start_session(session, account_id=account.id, settings=settings, now=NOW)
    async with sessions.begin() as session:
        later = NOW + timedelta(minutes=59)
        assert await session_for(session, started.token, settings=settings, now=later)
    async with sessions.begin() as session:
        # Seen at NOW + 59 minutes, so it is idle only from NOW + 119 minutes.
        later = NOW + timedelta(minutes=118)
        assert await session_for(session, started.token, settings=settings, now=later)
    async with sessions.begin() as session:
        idle = NOW + timedelta(minutes=118, hours=1)
        assert await session_for(session, started.token, settings=settings, now=idle) is None


async def test_last_seen_is_written_at_most_once_a_minute(
    make_account: "MakeAccount",
    sessions: async_sessionmaker[AsyncSession],
    make_settings: "Callable[..., Settings]",
) -> None:
    settings = make_settings()
    account = await make_account()
    async with sessions.begin() as session:
        started = await start_session(session, account_id=account.id, settings=settings, now=NOW)
    for seconds, seen in ((30, NOW), (59, NOW), (60, NOW + timedelta(seconds=60))):
        async with sessions.begin() as session:
            moment = NOW + timedelta(seconds=seconds)
            await session_for(session, started.token, settings=settings, now=moment)
        assert (await _row(sessions, started.session_id)).last_seen_at == seen, seconds


async def test_an_ended_session_is_gone(
    make_account: "MakeAccount",
    sessions: async_sessionmaker[AsyncSession],
    make_settings: "Callable[..., Settings]",
) -> None:
    settings = make_settings()
    account = await make_account()
    async with sessions.begin() as session:
        started = await start_session(session, account_id=account.id, settings=settings, now=NOW)
    async with sessions.begin() as session:
        assert await end_session(session, started.token, now=NOW) is True
        assert await end_session(session, started.token, now=NOW) is False
        assert await end_session(session, "not a token", now=NOW) is False
    async with sessions.begin() as session:
        assert await session_for(session, started.token, settings=settings, now=NOW) is None
    assert (await _row(sessions, started.session_id)).revoked_at == NOW
