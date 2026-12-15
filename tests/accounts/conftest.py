"""Fixtures for account tests: a private database, the API on it, accounts and a browser.

Postgres follows the stack convention (plan §10): the database fixtures are W3's,
re-exported through `tests/api/conftest.py` (loaded by path, as `tests/webhooks` does).
Every test gets its own migrated `lawc_test_*` database (`fresh_database_url`), skipped
when Postgres is down and failing instead under `LAWC_REQUIRE_STACK=1`. Nothing is shared,
so the tests run under pytest-xdist in any order.

`browser(**settings)` is FastAPI's `TestClient` on `https://testserver`, so the session
cookie (Secure by default) is sent back as a browser would. The API signs webhooks with
`TEST_KEY`: the public local key is refused unless `LAWC_ENV=local` is set explicitly.
"""

import importlib.util
from collections.abc import Awaitable, Callable
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from lawc.accounts.service import create_account
from lawc.api.app import create_app
from lawc.collectors.registry import RegisteredSource, Registry
from lawc.config import Settings
from lawc.db.models.accounts import Account
from lawc.webhooks.signing import SigningKey

TESTS = Path(__file__).resolve().parents[1]
ORIGIN = "https://testserver"
PASSWORD = "correct horse battery"


def _load(relative: str, name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, TESTS / relative)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_api = _load("api/conftest.py", "lawc_tests_accounts_api_fixtures")

postgres_available = _api.postgres_available
template_database = _api.template_database
fresh_database_url = _api.fresh_database_url
toy = _api.toy
clock = _api.clock
api_engine = _api.api_engine
sessions = _api.sessions
issue_key = _api.issue_key
lawc_env = _api.lawc_env

FrozenClock = _api.FrozenClock
NOW = _api.NOW

TEST_KEY = SigningKey.generate()


def settings_for(database_url: str, **overrides: Any) -> Settings:
    """Settings on the test's database, signing webhooks with `TEST_KEY`."""
    values: dict[str, Any] = {
        "database_url": database_url,
        "webhook_signing_key": TEST_KEY.secret,
    }
    return Settings(_env_file=None, **(values | overrides))


@pytest.fixture
def make_settings(fresh_database_url: str) -> Callable[..., Settings]:
    def make(**overrides: Any) -> Settings:
        return settings_for(fresh_database_url, **overrides)

    return make


Browser = Callable[..., TestClient]


@pytest.fixture
def browser(
    make_settings: Callable[..., Settings],
    api_engine: AsyncEngine,
    toy: RegisteredSource,
    clock: Any,
) -> Browser:
    """`browser(webapp_dir=None, **setting_overrides)`: a client on `https://testserver`."""

    def make(*, webapp_dir: Path | None = None, **overrides: Any) -> TestClient:
        app = create_app(
            make_settings(**overrides),
            engine=api_engine,
            registry=Registry([toy]),
            clock=clock,
            webapp_dir=webapp_dir,
        )
        return TestClient(app, base_url=ORIGIN)

    return make


MakeAccount = Callable[..., Awaitable[Account]]


@pytest.fixture
def make_account(sessions: async_sessionmaker[AsyncSession]) -> MakeAccount:
    """`await make_account(email=..., password=PASSWORD, **fields)`: a committed account."""

    async def make(
        email: str = "ana@example.com", password: str = PASSWORD, **fields: Any
    ) -> Account:
        async with sessions.begin() as session:
            return await create_account(session, email=email, password=password, **fields)

    return make


SignIn = Callable[..., Awaitable[tuple[TestClient, str]]]


@pytest.fixture
def signed_in(browser: Browser, make_account: MakeAccount) -> SignIn:
    """`await signed_in(email=..., **setting_overrides)`: a browser signed in to a new
    account, and its CSRF token."""

    async def sign_in(email: str = "ana@example.com", **overrides: Any) -> tuple[TestClient, str]:
        await make_account(email=email)
        client = browser(**overrides)
        response = client.post(
            "/app/api/session",
            json={"email": email, "password": PASSWORD},
            headers={"Origin": ORIGIN},
        )
        assert response.status_code == 200, response.text
        return client, str(response.json()["csrf_token"])

    return sign_in
