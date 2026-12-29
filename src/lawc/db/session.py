"""The async engine and session factory, built from `Settings.database_url`.

The driver is psycopg 3 in async mode (`postgresql+psycopg://`). A plain `postgresql://`
URL from the environment gets that driver added, since SQLAlchemy would otherwise pick
psycopg2, which is not installed.
"""

import re
from typing import Any

import psycopg
from sqlalchemy import event
from sqlalchemy.engine import ExceptionContext, make_url
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from sqlalchemy.ext.asyncio import create_async_engine as _create_async_engine

from lawc.config import Settings, get_settings
from lawc.db.models.accounts import Account, AccountSession, LoginAttempt
from lawc.db.models.api import ApiKey

ASYNC_DRIVER = "postgresql+psycopg"
_ACCOUNT_TABLES = (Account, AccountSession, LoginAttempt, ApiKey)
_ACCOUNT_TABLE = re.compile(rf"\b({'|'.join(model.__tablename__ for model in _ACCOUNT_TABLES)})\b")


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
    engine = _create_async_engine(async_database_url(settings.database_url), **kwargs)
    event.listen(engine.sync_engine, "handle_error", _leave_out_account_values)
    return engine


def _leave_out_account_values(context: ExceptionContext) -> None:
    """An error of a statement on an account table says what failed, without its values.

    SQLAlchemy adds the parameters to the message, and Postgres the row or the key in its
    DETAIL. Both go; the statement, the constraint and the SQLSTATE stay.
    """
    if context.statement is None or not _ACCOUNT_TABLE.search(context.statement):
        return
    original, raised = context.original_exception, context.sqlalchemy_exception
    full = str(original)
    if isinstance(original, psycopg.Error):
        original.args = (original.diag.message_primary or full.partition("\n")[0],)
    if raised is not None:
        raised.hide_parameters = True
        raised.args = tuple(str(arg).replace(full, str(original)) for arg in raised.args)


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """A session factory whose objects stay readable after commit (no lazy reloads)."""
    return async_sessionmaker(engine, expire_on_commit=False)
