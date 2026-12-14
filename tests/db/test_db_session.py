"""Tests for lawc.db.session: the async engine and session factory from the settings."""

import pytest
from sqlalchemy import text

from lawc.config import Settings
from lawc.db.session import async_database_url, create_engine, create_session_factory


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
