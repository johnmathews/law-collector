"""The async engine and session factory, built from `Settings.database_url`.

The driver is psycopg 3 in async mode (`postgresql+psycopg://`). A plain `postgresql://`
URL from the environment gets that driver added, since SQLAlchemy would otherwise pick
psycopg2, which is not installed.
"""

from typing import Any

from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from sqlalchemy.ext.asyncio import create_async_engine as _create_async_engine

from lawc.config import Settings, get_settings

ASYNC_DRIVER = "postgresql+psycopg"


def async_database_url(url: str) -> str:
    """Return `url` with the async psycopg driver, refusing any other driver."""
    parsed = make_url(url)
    if parsed.drivername == "postgresql":
        parsed = parsed.set(drivername=ASYNC_DRIVER)
    if parsed.drivername != ASYNC_DRIVER:
        msg = f"unsupported database driver {parsed.drivername!r}; use {ASYNC_DRIVER}://"
        raise ValueError(msg)
    return parsed.render_as_string(hide_password=False)


def create_engine(settings: Settings | None = None, **kwargs: Any) -> AsyncEngine:
    """An async engine for `settings.database_url` (the process settings by default).

    Keyword arguments go to SQLAlchemy's `create_async_engine` (pool sizes, `echo`).
    Connecting is lazy: nothing touches the network until the first query.
    """
    settings = settings or get_settings()
    kwargs.setdefault("pool_pre_ping", True)
    # An error does not quote the values of its statement: they can be a document's text.
    kwargs.setdefault("hide_parameters", True)
    return _create_async_engine(async_database_url(settings.database_url), **kwargs)


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """A session factory whose objects stay readable after commit (no lazy reloads)."""
    return async_sessionmaker(engine, expire_on_commit=False)
