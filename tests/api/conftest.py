"""Fixtures for API tests: a private database, the app on it, keys, and a frozen clock.

Postgres follows the stack convention (plan §10): the fixtures are W3's, re-exported
through `tests/runs/conftest.py` (loaded by path, as `tests/pipeline` and `tests/health`
do). So every test that touches the database gets its own migrated `lawc_test_*`
database (`fresh_database_url`), connected at the `Settings` defaults, skipped when
Postgres is down and failing instead under `LAWC_REQUIRE_STACK=1`. Each key, usage row
and run a test makes lives in that database alone, so the tests run under pytest-xdist
in any order.

The app is built per test with `make_client(**settings)`: FastAPI's `TestClient`
(httpx2 underneath) on `create_app`, with the test's engine (NullPool, so no connection
outlives a request or crosses event loops), a registry holding only the toy source, and
a clock the test controls.
"""

import importlib.util
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from lawc.api.app import create_app
from lawc.api.auth import IssuedKey, create_key
from lawc.collectors.registry import RegisteredSource, Registry
from lawc.config import Settings, get_settings
from lawc.db.session import create_session_factory

TESTS = Path(__file__).resolve().parents[1]
# 17:00 UTC: the quota resets in 7 hours (25,200 seconds).
NOW = datetime(2026, 12, 14, 17, 0, tzinfo=UTC)
SECONDS_TO_MIDNIGHT = 7 * 3600


def _load_runs_conftest() -> ModuleType:
    path = TESTS / "runs" / "conftest.py"
    spec = importlib.util.spec_from_file_location("lawc_tests_api_run_fixtures", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_runs = _load_runs_conftest()
postgres_available = _runs.postgres_available
template_database = _runs.template_database
fresh_database_url = _runs.fresh_database_url
toy = _runs.toy


@dataclass
class FrozenClock:
    """The API's clock in tests: `now` only moves when a test moves it."""

    now: datetime = NOW

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def clock() -> FrozenClock:
    """The API's clock, at 17:00 UTC on 2026-12-14 (seven hours before the reset)."""
    return FrozenClock()


@pytest.fixture
def production_settings(fresh_database_url: str) -> Callable[..., Settings]:
    """`production_settings(**overrides)`: settings a production process accepts (no
    local-only credential), on this test's database."""

    def build(**overrides: Any) -> Settings:
        values: dict[str, Any] = {
            "env": "production",
            "database_url": fresh_database_url,
            "s3_access_key_id": "GKaaaaaaaaaaaaaaaaaaaaaaaa",
            "s3_secret_access_key": "a-real-secret",
            "web_client_ip_header": "CF-Connecting-IP",
        }
        return Settings(_env_file=None, **(values | overrides))

    return build


@pytest.fixture
def lawc_env(fresh_database_url: str) -> Iterator[pytest.MonkeyPatch]:
    """A monkeypatch for `LAWC_*` variables and `Settings.model_config` in a test with a
    database. It is undone before the database is dropped: the drop reads `Settings` too,
    so a leftover `LAWC_ENV=production` or `LAWC_DATABASE_URL` would break it."""
    with pytest.MonkeyPatch.context() as patch:
        yield patch
    get_settings.cache_clear()


@pytest.fixture
async def api_engine(fresh_database_url: str) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(fresh_database_url, poolclass=NullPool)
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest.fixture
def sessions(api_engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return create_session_factory(api_engine)


MakeClient = Callable[..., TestClient]


@pytest.fixture
def make_client(
    fresh_database_url: str, api_engine: AsyncEngine, toy: RegisteredSource, clock: FrozenClock
) -> Iterator[MakeClient]:
    """`make_client(settings=None, raise_server_exceptions=True, **setting_overrides)`."""

    def make(
        settings: Settings | None = None,
        *,
        raise_server_exceptions: bool = True,
        **overrides: Any,
    ) -> TestClient:
        if settings is None:
            settings = Settings(_env_file=None, database_url=fresh_database_url, **overrides)
        app = create_app(settings, engine=api_engine, registry=Registry([toy]), clock=clock)
        return TestClient(app, raise_server_exceptions=raise_server_exceptions)

    yield make


@pytest.fixture
def client(make_client: MakeClient) -> TestClient:
    """The app with the test settings (`LAWC_ENV=test`), on this test's database."""
    return make_client()


IssueKey = Callable[..., Awaitable[IssuedKey]]


@pytest.fixture
def issue_key(sessions: async_sessionmaker[AsyncSession]) -> IssueKey:
    """`await issue_key(owner=..., label=None, daily_quota=None)`: a new key, committed."""

    async def issue(
        *, owner: str = "ana@example.com", label: str | None = None, daily_quota: int | None = None
    ) -> IssuedKey:
        async with sessions.begin() as session:
            return await create_key(session, owner=owner, label=label, daily_quota=daily_quota)

    return issue
