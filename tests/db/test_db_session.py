"""Tests for lawc.db.session: the async engine and session factory from the settings."""

import traceback
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text, update
from sqlalchemy.exc import DBAPIError, IntegrityError, PendingRollbackError
from sqlalchemy.ext.asyncio import AsyncSession

from lawc.config import Settings
from lawc.db.models import Base, Source
from lawc.db.models.accounts import Account, AccountSession, LoginAttempt
from lawc.db.models.api import ApiKey
from lawc.db.models.webhooks import Watch
from lawc.db.session import (
    SUBSCRIBER_TABLES,
    async_database_url,
    create_engine,
    create_session_factory,
)


def test_plain_postgres_url_gets_the_psycopg_driver() -> None:
    url = async_database_url("postgresql://u:p@db:5432/lawc")
    assert url == "postgresql+psycopg://u:p@db:5432/lawc"


def test_psycopg_url_is_kept() -> None:
    url = "postgresql+psycopg://u:p@db:5432/lawc"
    assert async_database_url(url) == url


def test_other_drivers_are_refused() -> None:
    with pytest.raises(ValueError, match="postgresql\\+psycopg"):
        async_database_url("postgresql+asyncpg://u:p@db:5432/lawc")


async def test_engine_defaults_to_the_settings_url() -> None:
    engine = create_engine()
    try:
        assert engine.url.drivername == "postgresql+psycopg"
        assert engine.url.host == "localhost"
        assert engine.url.port == 15432
        assert engine.url.database == "lawc"
    finally:
        await engine.dispose()


async def test_engine_takes_explicit_settings() -> None:
    settings = Settings(_env_file=None, database_url="postgresql://u:p@elsewhere:5432/other")
    engine = create_engine(settings)
    try:
        assert engine.url.drivername == "postgresql+psycopg"
        assert engine.url.host == "elsewhere"
        assert engine.url.database == "other"
    finally:
        await engine.dispose()


async def test_session_factory_keeps_objects_usable_after_commit() -> None:
    engine = create_engine()
    try:
        factory = create_session_factory(engine)
        assert factory.kw["expire_on_commit"] is False
    finally:
        await engine.dispose()


async def test_session_factory_talks_to_postgres(database_url: str) -> None:
    settings = Settings(_env_file=None, database_url=database_url)
    engine = create_engine(settings)
    try:
        async with create_session_factory(engine)() as session:
            assert await session.scalar(text("SELECT 1")) == 1
    finally:
        await engine.dispose()


# --- a failed statement on an account table ------------------------------------------ #

EMAIL, HASH, OTHER = "someone@example.com", "$argon2id$v=19$the-hash", "not-a-hash-but-private"
VALUES = (EMAIL, HASH, OTHER, "the-token", "the-browser", "192.0.2.7")


@pytest.fixture
async def session(fresh_database_url: str) -> AsyncIterator[AsyncSession]:
    engine = create_engine(Settings(_env_file=None, database_url=fresh_database_url))
    try:
        async with create_session_factory(engine)() as opened:
            yield opened
    finally:
        await engine.dispose()


def as_logged(error: BaseException) -> str:
    """The error as `log.exception` writes it, its causes included."""
    return "".join(traceback.format_exception(error))


def nothing_private(error: BaseException) -> None:
    logged = as_logged(error)
    assert [value for value in VALUES if value in logged] == []


async def test_a_refused_account_is_named_without_its_values(session: AsyncSession) -> None:
    session.add(Account(email=EMAIL, password_hash=OTHER))
    with pytest.raises(IntegrityError) as caught:
        await session.flush()
    nothing_private(caught.value)
    assert "INSERT INTO account" in as_logged(caught.value)
    assert "password_hash_argon2id" in as_logged(caught.value)  # what is wrong is still said
    assert getattr(caught.value.orig, "sqlstate", None) == "23514"


async def test_an_account_that_exists_is_named_without_its_values(session: AsyncSession) -> None:
    session.add(Account(email=EMAIL, password_hash=HASH))
    await session.commit()
    session.add(Account(email=EMAIL, password_hash=HASH))
    with pytest.raises(IntegrityError) as caught:
        await session.flush()
    nothing_private(caught.value)


async def test_a_refused_change_of_an_account_is_named_without_its_values(
    session: AsyncSession,
) -> None:
    session.add(Account(email=EMAIL, password_hash=HASH))
    await session.commit()
    with pytest.raises(IntegrityError) as caught:
        await session.execute(
            update(Account).where(Account.email == EMAIL).values(password_hash=OTHER)
        )
    nothing_private(caught.value)


async def test_an_error_about_the_failed_write_does_not_repeat_it(session: AsyncSession) -> None:
    session.add(Account(email=EMAIL, password_hash=OTHER))
    with pytest.raises(IntegrityError):
        await session.flush()
    with pytest.raises(PendingRollbackError) as caught:
        await session.execute(text("SELECT 1"))
    nothing_private(caught.value)


@pytest.mark.parametrize("table", ["account_session", "login_attempt", "api_key", "watch"])
async def test_the_other_account_tables_are_covered(table: str, session: AsyncSession) -> None:
    now = datetime.now(UTC)
    if table == "account_session":
        session.add(
            AccountSession(
                account_id=1,
                token_sha256="the-token",
                expires_at=now + timedelta(days=1),
                last_seen_at=now,
                user_agent="the-browser",
            )
        )
    elif table == "api_key":
        session.add(ApiKey(prefix="the-token", key_sha256=OTHER, owner=EMAIL, label="the-browser"))
    elif table == "watch":
        session.add(Watch(api_key_id=1, endpoint_id=OTHER, url=EMAIL, description="the-browser"))
    else:
        session.add(
            LoginAttempt(
                email=EMAIL + "\x00", client_ip="192.0.2.7", attempted_at=now, succeeded=False
            )
        )
    with pytest.raises(DBAPIError) as caught:
        await session.flush()
    assert table in as_logged(caught.value)
    nothing_private(caught.value)


def test_every_table_that_leads_to_an_account_is_covered() -> None:
    """A new table with a link to an account, direct or through others, must be in the list."""
    tables = Base.metadata.tables.values()
    linked = {"account"}
    while more := {
        table.name
        for table in tables
        if table.name not in linked
        and any(key.column.table.name in linked for key in table.foreign_keys)
    }:
        linked |= more
    # A sign-in attempt names an address, and has no link: the address may have no account.
    assert linked | {"login_attempt"} == SUBSCRIBER_TABLES


async def test_another_tables_error_still_shows_its_values(session: AsyncSession) -> None:
    session.add(Source(key="Not A Key", name="the name"))
    with pytest.raises(DBAPIError) as caught:
        await session.flush()
    assert "Not A Key" in as_logged(caught.value)
