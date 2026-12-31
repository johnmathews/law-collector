"""Fixtures for tests against the local Postgres (the Compose stack: `make up`).

Stack convention (plan §10): connect at the `Settings` defaults, skip when Postgres is
unreachable, and fail instead when `LAWC_REQUIRE_STACK=1` (CI sets it). The variable is
read at import time, because the root conftest strips every `LAWC_*` variable before
each test runs.

Isolation: the developer's `lawc` database is used only to create and drop databases
named `lawc_test_*`; its own data is never read or written. Once per session, Alembic
migrates a template database to head. Tests then get one of:

- `session`: an `AsyncSession` on a session-wide copy of the template, inside a
  transaction that is rolled back after the test (`session.begin_nested()` for steps
  that are expected to fail);
- `fresh_database_url`: a private copy of the template, for tests that must commit
  (concurrency, append-only rows that cannot be deleted afterwards);
- `empty_database_url`: an empty database, for the migration up/down/up test.

Every database a fixture creates is dropped when the fixture ends. A run that is killed
never gets there, so each run first drops what earlier runs left behind
(`_drop_leftover_databases`).
"""

import os
import re
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import Any

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from psycopg import sql
from sqlalchemy import select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from lawc.config import Settings
from lawc.db.models import (
    Expression,
    ExpressionProvision,
    IdentifierAlias,
    Provision,
    ProvisionVersion,
    RawSnapshot,
    Source,
    Work,
)

REQUIRE_STACK = os.environ.get("LAWC_REQUIRE_STACK") == "1"
ROOT = Path(__file__).resolve().parents[2]
_RUN_TOKEN = f"{os.getpid()}_{uuid.uuid4().hex[:8]}"
# Every name the fixtures below make; the first number is the test process's id.
_TEST_DATABASE = re.compile(r"lawc_test_(\d{1,9})_[0-9a-f]{8}(_[0-9a-f]{8})?(_tpl|_empty)?")
# Far longer than a test run. A run in a container uses this Postgres too, and its process
# ids mean nothing here, so an ended process alone does not make a database a leftover.
_LEFTOVER_AGE = timedelta(hours=2)

# Callables the seeding fixtures return. Keyword arguments only; see each fixture.
MakeWork = Callable[..., Awaitable[Work]]
MakeExpression = Callable[..., Awaitable[Expression]]
AddProvisions = Callable[..., Awaitable[list[ProvisionVersion]]]


def _unavailable(reason: str) -> None:
    message = f"Postgres is not available at the settings defaults ({reason}); run `make up`"
    if REQUIRE_STACK:
        pytest.fail(f"LAWC_REQUIRE_STACK=1 but {message}")
    pytest.skip(message)


def _libpq_url(database: str | None = None) -> str:
    """The settings-default URL as libpq understands it, optionally for another database."""
    url = make_url(Settings(_env_file=None).database_url).set(drivername="postgresql")
    if database is not None:
        url = url.set(database=database)
    return url.render_as_string(hide_password=False)


def _async_url(database: str) -> str:
    url = make_url(_libpq_url(database)).set(drivername="postgresql+psycopg")
    return url.render_as_string(hide_password=False)


def _create_database(name: str, template: str | None = None) -> None:
    query = sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name))
    if template is not None:
        query = sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(
            sql.Identifier(name), sql.Identifier(template)
        )
    with psycopg.connect(_libpq_url(), autocommit=True) as conn:
        conn.execute(query)


def _drop_database(name: str) -> None:
    assert name.startswith("lawc_test_"), "fixtures only ever drop their own databases"
    query = sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
    with psycopg.connect(_libpq_url(), autocommit=True) as conn:
        conn.execute(query)


def _is_running(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _is_leftover_database(name: str, created: datetime, *, now: datetime) -> bool:
    """Whether a test run that has ended made this database and never dropped it."""
    match = _TEST_DATABASE.fullmatch(name)
    if match is None or now - created < _LEFTOVER_AGE:
        return False
    return not _is_running(int(match[1]))


def _drop_leftover_databases(*, containing: str = "", now: datetime | None = None) -> list[str]:
    """Drop the databases of killed test runs, and return their names.

    Never forced: Postgres refuses to drop a database that is in use. Several test processes
    may do this at the same time, so a drop that fails is left for the next run.
    """
    now = now or datetime.now(UTC)
    dropped: list[str] = []
    with psycopg.connect(_libpq_url(), autocommit=True) as conn:
        # Postgres keeps no creation time; this file is written once, when a database is made.
        # `true`: no row fails when another process drops the database meanwhile.
        rows = conn.execute(
            "SELECT datname, (pg_stat_file('base/' || oid || '/PG_VERSION', true)).modification"
            " FROM pg_database WHERE starts_with(datname, 'lawc_test_') ORDER BY datname"
        ).fetchall()
        for name, created in rows:
            if created is None or containing not in name:
                continue
            if not _is_leftover_database(name, created, now=now):
                continue
            try:
                conn.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))
            except psycopg.Error:
                continue
            dropped.append(name)
    return dropped


def alembic_config(database_url: str) -> Config:
    """An Alembic config for `alembic.ini`, aimed at `database_url`, without log setup."""
    config = Config(str(ROOT / "alembic.ini"))
    config.attributes["database_url"] = database_url
    config.attributes["configure_logging"] = False
    return config


@pytest.fixture(scope="session")
def postgres_available() -> None:
    try:
        with psycopg.connect(_libpq_url(), connect_timeout=3, autocommit=True) as conn:
            conn.execute("SELECT 1")
    except psycopg.Error as error:
        _unavailable(f"{type(error).__name__}: {error}")


@pytest.fixture(scope="session")
def template_database(postgres_available: None) -> Iterator[str]:
    """A database migrated to head with Alembic, used only as a template."""
    _drop_leftover_databases()
    name = f"lawc_test_{_RUN_TOKEN}_tpl"
    _create_database(name)
    try:
        command.upgrade(alembic_config(_async_url(name)), "head")
        yield name
    finally:
        _drop_database(name)


@pytest.fixture(scope="session")
def database_url(template_database: str) -> Iterator[str]:
    """The session's working database (a copy of the template); tests roll back."""
    name = f"lawc_test_{_RUN_TOKEN}"
    _create_database(name, template=template_database)
    try:
        yield _async_url(name)
    finally:
        _drop_database(name)


@pytest.fixture
def fresh_database_url(template_database: str) -> Iterator[str]:
    """A private migrated database for one test that needs to commit."""
    name = f"lawc_test_{_RUN_TOKEN}_{uuid.uuid4().hex[:8]}"
    _create_database(name, template=template_database)
    try:
        yield _async_url(name)
    finally:
        _drop_database(name)


@pytest.fixture
def empty_database_url(postgres_available: None) -> Iterator[str]:
    """A private empty database (no migrations applied)."""
    name = f"lawc_test_{_RUN_TOKEN}_{uuid.uuid4().hex[:8]}_empty"
    _create_database(name)
    try:
        yield _async_url(name)
    finally:
        _drop_database(name)


@pytest.fixture
def is_leftover_database() -> Callable[..., bool]:
    return _is_leftover_database


@pytest.fixture
def drop_leftover_databases() -> Callable[..., list[str]]:
    return _drop_leftover_databases


@pytest.fixture
def make_alembic_config() -> Callable[[str], Config]:
    return alembic_config


@pytest.fixture
async def engine(database_url: str) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(database_url, poolclass=NullPool)
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest.fixture
async def session(engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    """A session whose work is rolled back after the test, commits included."""
    async with engine.connect() as connection:
        transaction = await connection.begin()
        session = AsyncSession(
            bind=connection,
            join_transaction_mode="create_savepoint",
            expire_on_commit=False,
        )
        try:
            yield session
        finally:
            await session.close()
            await transaction.rollback()


# --- seeding ------------------------------------------------------------------ #


def text_hash(text: str) -> str:
    return sha256(text.encode("utf-8")).hexdigest()


@pytest.fixture
async def source(session: AsyncSession) -> Source:
    source = Source(key="test_source", name="Test source", jurisdiction="NL")
    session.add(source)
    await session.flush()
    return source


@pytest.fixture
async def raw(session: AsyncSession) -> RawSnapshot:
    digest = text_hash("raw bytes")
    snapshot = RawSnapshot(
        sha256=digest,
        blob_key=f"sha256/{digest[:2]}/{digest[2:4]}/{digest}",
        size_bytes=9,
        media_type="application/xml",
    )
    session.add(snapshot)
    await session.flush()
    return snapshot


@pytest.fixture
def make_work(session: AsyncSession, source: Source) -> MakeWork:
    """`await make_work(native_id=..., jurisdiction="NL", type="act", aliases={scheme: value})`."""

    async def make(
        *,
        native_id: str,
        jurisdiction: str = "NL",
        type: str = "act",
        aliases: dict[str, str] | None = None,
    ) -> Work:
        work = Work(source_id=source.id, jurisdiction=jurisdiction, native_id=native_id, type=type)
        session.add(work)
        await session.flush()
        for scheme, value in (aliases or {}).items():
            session.add(IdentifierAlias(work_id=work.id, scheme=scheme, value=value))
        await session.flush()
        return work

    return make


@pytest.fixture
def make_expression(session: AsyncSession, raw: RawSnapshot) -> MakeExpression:
    """`await make_expression(work=..., valid_from=..., language="nl", ...)`; dates as `date`."""

    async def make(
        *,
        work: Work,
        valid_from: date,
        valid_to: date | None = None,
        language: str = "nl",
        efficacy_from: date | None = None,
        efficacy_to: date | None = None,
        observed_at: datetime | None = None,
        native_id: str | None = None,
        **extra: Any,
    ) -> Expression:
        seen = observed_at or datetime(2026, 12, 14, 9, 0, tzinfo=UTC)
        fields: dict[str, Any] = {
            "source_declared": True,
            "authoritative": False,
            "source_url": "https://example.test/doc.xml",
            "retrieved_at": seen,
            "raw_sha256": raw.sha256,
            "source_format": "test-xml",
        }
        expression = Expression(
            work_id=work.id,
            native_id=native_id,
            language=language,
            valid_from=valid_from,
            valid_to=valid_to,
            efficacy_from=efficacy_from,
            efficacy_to=efficacy_to,
            observed_at=seen,
            **(fields | extra),
        )
        session.add(expression)
        await session.flush()
        return expression

    return make


@pytest.fixture
def add_provisions(session: AsyncSession) -> AddProvisions:
    """`await add_provisions(expression=..., provisions=[(path, text), ...])`.

    Reuses the provision (work, path) and the provision version (provision, language,
    hash) when they exist, as the pipeline will, and links each to the expression in
    list order. Returns the provision versions in that order.
    """

    async def add(
        *, expression: Expression, provisions: list[tuple[str, str]]
    ) -> list[ProvisionVersion]:
        versions: list[ProvisionVersion] = []
        for ordinal, (path, text) in enumerate(provisions):
            provision = await session.scalar(
                select(Provision).where(
                    Provision.work_id == expression.work_id, Provision.path == path
                )
            )
            if provision is None:
                provision = Provision(work_id=expression.work_id, path=path)
                session.add(provision)
                await session.flush()
            digest = text_hash(text)
            version = await session.scalar(
                select(ProvisionVersion).where(
                    ProvisionVersion.provision_id == provision.id,
                    ProvisionVersion.language == expression.language,
                    ProvisionVersion.text_sha256 == digest,
                )
            )
            if version is None:
                version = ProvisionVersion(
                    provision_id=provision.id,
                    language=expression.language,
                    text_sha256=digest,
                    number=path.removeprefix("art"),
                    heading=None,
                    text=text,
                )
                session.add(version)
                await session.flush()
            session.add(
                ExpressionProvision(
                    expression_id=expression.id,
                    provision_id=provision.id,
                    provision_version_id=version.id,
                    work_id=expression.work_id,
                    language=expression.language,
                    ordinal=ordinal,
                )
            )
            versions.append(version)
        await session.flush()
        return versions

    return add
