"""Alembic environment: runs migrations over the async psycopg engine.

The URL comes from, in order: `config.attributes["database_url"]` (set by code, such as
the tests), `sqlalchemy.url` in the config, then `Settings.database_url`
(LAWC_DATABASE_URL). Code can also pass an open sync connection as
`config.attributes["connection"]`.

procrastinate's tables (migration 0002) are not models; `include_name` keeps
autogenerate from proposing to drop them.
"""

import asyncio
from logging.config import fileConfig

from alembic import context
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from lawc.config import get_settings
from lawc.db.models import Base
from lawc.db.session import async_database_url
from lawc.runs.queue_schema import include_name

config = context.config
target_metadata = Base.metadata

if config.config_file_name is not None and config.attributes.get("configure_logging", True):
    fileConfig(config.config_file_name, disable_existing_loggers=False)


def _database_url() -> str:
    url = (
        config.attributes.get("database_url")
        or config.get_main_option("sqlalchemy.url")
        or get_settings().database_url
    )
    return async_database_url(str(url))


def run_migrations_offline() -> None:
    """Write the migration SQL to the output instead of running it (`--sql`)."""
    context.configure(
        url=_database_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
        compare_server_default=True,
        include_name=include_name,
    )
    with context.begin_transaction():
        context.run_migrations()


def _run(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        compare_type=True,
        compare_server_default=True,
        include_name=include_name,
        # One that waits for its locks (0018) must not keep those of the migrations before it.
        transaction_per_migration=True,
    )
    with context.begin_transaction():
        context.run_migrations()


async def _run_async() -> None:
    engine = create_async_engine(_database_url(), poolclass=NullPool)
    try:
        async with engine.connect() as connection:
            await connection.run_sync(_run)
    finally:
        await engine.dispose()


def run_migrations_online() -> None:
    connection = config.attributes.get("connection")
    if connection is not None:
        _run(connection)
    else:
        asyncio.run(_run_async())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
