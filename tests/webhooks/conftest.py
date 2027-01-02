"""Fixtures for webhook tests: a private database, the API on it, published events, a
scripted receiver and a webhook runtime the test controls.

Postgres follows the stack convention (plan §10): the database fixtures are W3's,
re-exported through `tests/api/conftest.py` and `tests/api/routes/conftest.py` (loaded by
path, as the other test packages do). Every test gets its own migrated `lawc_test_*`
database (`fresh_database_url`), skipped when Postgres is down and failing instead under
`LAWC_REQUIRE_STACK=1`; nothing is shared, so the tests run under pytest-xdist in any
order.

No test touches the network. The receiver is an `httpx2.MockTransport` that answers from
a script and records every request; the resolver is a dictionary of host names.

The API here signs with `TEST_KEY`, the same key as the webhook runtime: the public local
key is refused unless `LAWC_ENV=local` is set explicitly, and these tests leave it unset.
"""

import contextlib
import importlib.util
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from random import Random
from types import ModuleType
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from lawc.api.app import create_app as create_api_app
from lawc.collectors.registry import RegisteredSource, Registry
from lawc.config import Settings
from lawc.runs.jobs import RunApp, conninfo_from_url
from lawc.runs.jobs import create_app as create_job_app
from lawc.runs.service import RunEnvironment
from lawc.webhooks.dispatch import Defer
from lawc.webhooks.jobs import defer_delivery
from lawc.webhooks.runtime import WebhookRuntime
from lawc.webhooks.signing import SigningKey

TESTS = Path(__file__).resolve().parents[1]

RECEIVER_HOST = "hooks.example.com"
RECEIVER_URL = f"https://{RECEIVER_HOST}/law"
# A public address (not a documentation range: those are not global, so the guard
# refuses them).
RECEIVER_ADDRESS = "93.184.215.14"


def _load(relative: str, name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, TESTS / relative)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_api = _load("api/conftest.py", "lawc_tests_webhooks_api_fixtures")
_routes = _load("api/routes/conftest.py", "lawc_tests_webhooks_routes_fixtures")

postgres_available = _api.postgres_available
template_database = _api.template_database
fresh_database_url = _api.fresh_database_url
toy = _api.toy
clock = _api.clock
api_engine = _api.api_engine
sessions = _api.sessions
issue_key = _api.issue_key
production_settings = _api.production_settings
sources = _routes.sources
rulebook = _routes.rulebook
run_env = _routes.run_env
seed = _routes.seed
client = _routes.client
headers = _routes.headers

FrozenClock = _api.FrozenClock
Seeder = _routes.Seeder
PipelineHarness = _routes.PipelineHarness
FixedVerdict = _routes.FixedVerdict
problem_of = _routes.problem_of
LARGE_QUOTA: int = _routes.LARGE_QUOTA


# --- the receiver ------------------------------------------------------------------- #


@dataclass
class Receiver:
    """A webhook receiver: answers each request from `script` (then `default`), records it."""

    script: list[int | httpx2.Response | Exception] = field(default_factory=list)
    default: int = 200
    # `webhook-id`s answered 500 every time, whatever the script says.
    failing_ids: set[str] = field(default_factory=set)
    requests: list[httpx2.Request] = field(default_factory=list)

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        if request.headers.get("webhook-id") in self.failing_ids:
            return httpx2.Response(500, text="no")
        answer: int | httpx2.Response | Exception = (
            self.script.pop(0) if self.script else self.default
        )
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, httpx2.Response):
            return answer
        return httpx2.Response(answer, text="ok" if answer < 300 else "no")

    @property
    def transport(self) -> httpx2.MockTransport:
        return httpx2.MockTransport(self.handle)

    def bodies(self) -> list[dict[str, Any]]:
        return [json.loads(request.content) for request in self.requests]


@pytest.fixture
def receiver() -> Receiver:
    return Receiver()


@dataclass
class FakeResolver:
    """Host name to addresses; an unknown name does not resolve.

    Like `getaddrinfo`, it first encodes the name with Python's `idna` codec, which
    raises UnicodeError for a name DNS cannot carry (a label over 63 characters, an
    empty label).
    """

    answers: dict[str, list[str]] = field(
        default_factory=lambda: {RECEIVER_HOST: [RECEIVER_ADDRESS]}
    )
    asked: list[str] = field(default_factory=list)

    async def __call__(self, host: str, port: int) -> list[str]:
        self.asked.append(host)
        host.encode("idna")
        if host not in self.answers:
            msg = f"[Errno 8] nodename nor servname provided, or not known: {host}"
            raise OSError(msg)
        return list(self.answers[host])


@pytest.fixture
def resolver() -> FakeResolver:
    return FakeResolver()


# --- the runtime -------------------------------------------------------------------- #


@dataclass
class MovingClock:
    """The webhook runtime's clock: real time plus an offset the test moves forward.

    Real time, so the official verifier's five-minute tolerance accepts the
    `webhook-timestamp` of a fresh delivery.
    """

    offset: timedelta = timedelta(0)

    def __call__(self) -> datetime:
        return datetime.now(UTC) + self.offset

    def advance(self, by: timedelta) -> None:
        self.offset += by


@pytest.fixture
def moving_clock() -> MovingClock:
    return MovingClock()


TEST_KEY = SigningKey.generate()


@pytest.fixture
def make_app(
    fresh_database_url: str,
    api_engine: AsyncEngine,
    sources: dict[str, RegisteredSource],
    clock: Any,
) -> Callable[..., FastAPI]:
    """`make_app(**setting_overrides)`: the API on the test's database and clock (as
    tests/api/routes' `make_app`), signing with `TEST_KEY` unless told otherwise."""

    def make(**overrides: Any) -> FastAPI:
        values: dict[str, Any] = {
            "database_url": fresh_database_url,
            "webhook_signing_key": TEST_KEY.secret,
        }
        settings = Settings(_env_file=None, **(values | overrides))
        return create_api_app(
            settings, engine=api_engine, registry=Registry(sources.values()), clock=clock
        )

    return make


MakeRuntime = Callable[..., WebhookRuntime]


@pytest.fixture
def make_runtime(
    sessions: async_sessionmaker[AsyncSession],
    sources: dict[str, RegisteredSource],
    receiver: Receiver,
    resolver: FakeResolver,
    moving_clock: MovingClock,
) -> MakeRuntime:
    """`make_runtime(**overrides)`: a runtime on the test's database, receiver and clock."""

    def make(**overrides: Any) -> WebhookRuntime:
        values: dict[str, Any] = {
            "session_factory": sessions,
            "registry": Registry(sources.values()),
            "signing_key": TEST_KEY,
            "allow_http": False,
            "allow_private": False,
            "timeout": 10.0,
            "resolver": resolver,
            "transport": receiver.transport,
            "clock": moving_clock,
            "rng": Random(7),  # noqa: S311 (seeded jitter, not cryptography)
        }
        return WebhookRuntime(**(values | overrides))

    return make


@pytest.fixture
def runtime(make_runtime: MakeRuntime) -> WebhookRuntime:
    return make_runtime()


@dataclass
class Deferred:
    """Records the delivery jobs a dispatcher or a delivery asks for: (delivery id, due
    time) in `jobs`, and in `first` whether each is a first attempt."""

    jobs: list[tuple[int, datetime | None]] = field(default_factory=list)
    first: list[bool] = field(default_factory=list)

    async def __call__(self, delivery_id: int, at: datetime | None, *, first: bool = True) -> None:
        self.jobs.append((delivery_id, at))
        self.first.append(first)

    def ids(self) -> list[int]:
        return [delivery_id for delivery_id, _ in self.jobs]

    def clear(self) -> None:
        self.jobs.clear()
        self.first.clear()


@pytest.fixture
def deferred() -> Deferred:
    return Deferred()


# --- procrastinate ------------------------------------------------------------------ #

JobApp = Callable[[WebhookRuntime], contextlib.AbstractAsyncContextManager[RunApp]]


@pytest.fixture
def job_app(
    fresh_database_url: str, run_env: RunEnvironment, sources: dict[str, RegisteredSource]
) -> JobApp:
    """`async with job_app(runtime) as app`: the worker's procrastinate app on the test's
    database, its webhook jobs running on `runtime`."""

    @contextlib.asynccontextmanager
    async def open_app(runtime: WebhookRuntime) -> AsyncIterator[RunApp]:
        app = create_job_app(
            conninfo=conninfo_from_url(fresh_database_url),
            registry=Registry(sources.values()),
            environment=lambda: run_env,
            webhooks=lambda: runtime,
        )
        async with app.open_async():
            yield app

    return open_app


QueueOn = Callable[[RunApp], Defer]


@pytest.fixture
def queue_on() -> QueueOn:
    """`queue_on(app)`: the `defer` the worker's webhook jobs use, a real procrastinate job
    per call."""

    def on(app: RunApp) -> Defer:
        async def queue(delivery_id: int, at: datetime | None, *, first: bool = True) -> None:
            await defer_delivery(app, delivery_id, at=at, first=first)

        return queue

    return on


@pytest.fixture
def signing_key() -> SigningKey:
    """The key the test API and runtimes sign with."""
    return TEST_KEY


# --- watches ------------------------------------------------------------------------ #

CreateWatch = Callable[..., Awaitable[dict[str, Any]]]


@pytest.fixture
def create_watch(client: Any, headers: dict[str, str]) -> CreateWatch:
    """`await create_watch(url=..., headers=None, **filters)`: POST /v1/watches, checked 201."""

    default_headers = headers

    async def create(
        *, url: str = RECEIVER_URL, headers: dict[str, str] | None = None, **fields: Any
    ) -> dict[str, Any]:
        response = client.post(
            "/v1/watches", json={"url": url, **fields}, headers=headers or default_headers
        )
        assert response.status_code == 201, response.text
        body: dict[str, Any] = response.json()
        return body

    return create


@pytest.fixture
def other_headers(issue_key: Any) -> Callable[[], Awaitable[dict[str, str]]]:
    """`await other_headers()`: the Authorization header of another, new key."""

    async def make() -> dict[str, str]:
        issued = await issue_key(owner="bo@example.com", daily_quota=LARGE_QUOTA)
        return {"Authorization": f"Bearer {issued.key}"}

    return make


Rows = Callable[[Any], Awaitable[list[Any]]]


@pytest.fixture
def db_rows(sessions: async_sessionmaker[AsyncSession]) -> Rows:
    """`await db_rows(Model)`: every row of the model, by id, read now."""

    async def read(model: Any) -> list[Any]:
        async with sessions() as session:
            return list((await session.scalars(select(model).order_by(model.id))).all())

    return read
