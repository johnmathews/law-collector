"""Fixtures for run tests: W3's Postgres fixtures, the toy source and a scripted toy API.

Postgres follows the stack convention (plan §10): the fixtures are W3's, from
`tests/db/conftest.py`, loaded by path and re-exported here so this directory gets the
same isolated `lawc_test_*` databases (skipped when Postgres is down, failing instead
under `LAWC_REQUIRE_STACK=1`). The toy source's HTTP API is an `httpx2.MockTransport`;
no test touches the network.
"""

import asyncio
import importlib.util
import json
import logging
from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx2
import pytest
from procrastinate.periodic import PeriodicDeferrer
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from lawc.blobstore import InMemoryBlobStore
from lawc.collectors.registry import RegisteredSource, load_source_package
from lawc.db.session import create_session_factory
from lawc.runs.service import RunEnvironment

TESTS = Path(__file__).resolve().parents[1]
TOY_DIR = TESTS / "collectors" / "toy_source"
TOY_FIXTURES = TOY_DIR / "fixtures"
TOY_HOST = "toy.example.test"


@pytest.fixture(autouse=True)
def no_job_by_the_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """A worker queues what its schedules had due in the last 10 minutes. The toy source is due at
    04:30 in Amsterdam, so until 04:40 each test with a worker would get a run that it did not
    ask for."""
    monkeypatch.setattr(PeriodicDeferrer, "get_previous_tasks", lambda self, at: ())


@pytest.fixture(autouse=True)
def restored_logging() -> Iterator[None]:
    """Undo the log set-up of a one-off command (`lawc run` and the like): its handler
    writes to the test's own stderr, which is closed when the test ends."""
    root, client = logging.getLogger(), logging.getLogger("httpx2")
    handlers, level, client_level = list(root.handlers), root.level, client.level
    yield
    root.handlers[:] = handlers
    root.setLevel(level)
    client.setLevel(client_level)


def _load_db_conftest() -> ModuleType:
    path = TESTS / "db" / "conftest.py"
    spec = importlib.util.spec_from_file_location("lawc_tests_db_fixtures", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_db = _load_db_conftest()
postgres_available = _db.postgres_available
template_database = _db.template_database
fresh_database_url = _db.fresh_database_url
empty_database_url = _db.empty_database_url
make_alembic_config = _db.make_alembic_config
alembic_config = _db.alembic_config
REQUIRE_STACK: bool = _db.REQUIRE_STACK


@pytest.fixture
def toy() -> RegisteredSource:
    return load_source_package(TOY_DIR)


def toy_document(
    native_id: str,
    *,
    schema: str = "toy-1",
    text: str = "Tekst.",
    aliases: dict[str, str] | None = None,
) -> bytes:
    """A toy document's bytes."""
    body: dict[str, Any] = {
        "schema": schema,
        "id": native_id,
        "version": f"{native_id}@2026-01-01",
        "language": "nl",
        "title": f"Wet {native_id}",
        "valid_from": "2026-01-01",
        "aliases": aliases or {},
    }
    if schema == "toy-2":
        body["sections"] = [{"nr": "1", "kop": None, "body": text}]
    else:
        body["articles"] = [{"number": "1", "heading": None, "text": text}]
    return json.dumps(body).encode()


@dataclass
class ToyApi:
    """The toy source's API, scripted: a feed of items, and documents by id.

    `feed_gate`, when set, makes the feed wait until the test opens it (to hold a run
    open while a second one starts). `requests` records every request; `etags` answers
    conditional requests for a document with 304; `last_modified` sends a document's
    Last-Modified header.
    """

    items: list[dict[str, Any]] = field(default_factory=list)
    documents: dict[str, bytes] = field(default_factory=dict)
    statuses: dict[str, int] = field(default_factory=dict)
    feed_status: int = 200
    etags: dict[str, str] = field(default_factory=dict)
    last_modified: dict[str, str] = field(default_factory=dict)
    feed_gate: asyncio.Event | None = None
    feed_entered: asyncio.Event = field(default_factory=asyncio.Event)
    requests: list[httpx2.Request] = field(default_factory=list)

    document = staticmethod(toy_document)

    def add(self, native_id: str, body: bytes | None = None, **item: Any) -> None:
        url = f"https://{TOY_HOST}/docs/{native_id}.json"
        self.items.append({"id": native_id, "action": "added", "url": url, **item})
        self.documents[native_id] = body if body is not None else toy_document(native_id)

    def withdraw(self, native_id: str) -> None:
        self.items.append({"id": native_id, "action": "withdrawn", "reason": "Verwijderd"})

    async def handle(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        path = request.url.path
        if path in {"/changes", "/all"}:
            self.feed_entered.set()
            if self.feed_gate is not None:
                await self.feed_gate.wait()
            return httpx2.Response(self.feed_status, json={"items": self.items})
        native_id = path.removeprefix("/docs/").removesuffix(".json")
        if native_id in self.statuses:
            return httpx2.Response(self.statuses[native_id], text="no")
        if native_id not in self.documents:
            return httpx2.Response(404, text="not found")
        etag = self.etags.get(native_id)
        if etag is not None and request.headers.get("if-none-match") == etag:
            return httpx2.Response(304, headers={"ETag": etag})
        headers = {"Content-Type": "application/json"}
        if etag is not None:
            headers["ETag"] = etag
        if native_id in self.last_modified:
            headers["Last-Modified"] = self.last_modified[native_id]
        return httpx2.Response(200, content=self.documents[native_id], headers=headers)

    def transport(self) -> httpx2.MockTransport:
        return httpx2.MockTransport(self.handle)


@pytest.fixture
def toy_api() -> ToyApi:
    return ToyApi()


@pytest.fixture
def blobstore() -> InMemoryBlobStore:
    return InMemoryBlobStore()


class NoNetwork(httpx2.AsyncBaseTransport):
    """A run's transport that records every request and fails it."""

    def __init__(self) -> None:
        self.calls: list[httpx2.Request] = []

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        self.calls.append(request)
        msg = f"a request was sent: {request.method} {request.url}"
        raise AssertionError(msg)


@pytest.fixture
def real_network(monkeypatch: pytest.MonkeyPatch) -> list[httpx2.Request]:
    """Every request that reaches httpx's real network transport, recorded, then failed.

    A re-parse swaps the run's transport for `StoredResponses`, so a request that leaves
    the process could only go through httpx's own network transport. Raising alone is not
    enough to see it: a run counts an exception in a fetch as a fetch failure and goes on.
    So the request is recorded first; a test asserts the list is empty after the run."""
    calls: list[httpx2.Request] = []

    async def record(self: object, request: httpx2.Request) -> httpx2.Response:
        calls.append(request)
        msg = f"a request reached the network: {request.method} {request.url}"
        raise AssertionError(msg)

    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", record)
    return calls


@pytest.fixture
def no_network(real_network: list[httpx2.Request]) -> NoNetwork:
    """`NoNetwork`, for a re-parse's environment; httpx's real network is recorded too."""
    return NoNetwork()


@pytest.fixture
def batch_of_two(monkeypatch: pytest.MonkeyPatch) -> str:
    """A new source may have two documents until its first batch is released (W8). Gives the start
    of the reason of a run that would make it three."""
    monkeypatch.setattr("lawc.pipeline.batch.MAX_FIRST_BATCH", 2)
    return "3 documents of toy_source would be public after this run"


MakeEnvironment = Callable[..., RunEnvironment]


@pytest.fixture
async def run_env(
    fresh_database_url: str, toy_api: ToyApi, blobstore: InMemoryBlobStore
) -> AsyncIterator[RunEnvironment]:
    """A run environment on a private migrated database, the toy API and an in-memory store."""
    engine = create_async_engine(fresh_database_url)  # a pool, as in production
    env = RunEnvironment(
        engine=engine,
        session_factory=create_session_factory(engine),
        blobstore=blobstore,
        transport=toy_api.transport(),
    )
    try:
        yield env
    finally:
        await engine.dispose()


# --- the turns of a pace ------------------------------------------------------------- #

_NOTE_TURNS = (
    "CREATE TABLE turn_log (id bigint GENERATED ALWAYS AS IDENTITY, counts_from timestamptz, "
    "given timestamptz, closed boolean)",
    "CREATE FUNCTION note_turn() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
    "INSERT INTO turn_log (counts_from, given, closed) "
    "VALUES (new.last_at, clock_timestamp(), new.closed_at IS NOT NULL); "
    "RETURN NULL; END $$",
    "CREATE TRIGGER note_turn AFTER UPDATE OF last_at ON fetch_host "
    "FOR EACH ROW EXECUTE FUNCTION note_turn()",
)


class TurnLog:
    """Every turn that a pace takes in this test's database, written down by Postgres (W61).

    A test on a busy machine cannot measure the distance between two requests with its own
    clock. A trigger notes when each turn counts from (`last_at`), and when it was given."""

    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def counts_from(self) -> list[float]:
        return await self._times("SELECT extract(epoch FROM counts_from) FROM turn_log ORDER BY id")

    async def given(self) -> list[float]:
        return await self._times("SELECT extract(epoch FROM given) FROM turn_log ORDER BY id")

    async def at_a_closed_host(self) -> int:
        async with self._engine.connect() as connection:
            count = await connection.scalar(text("SELECT count(*) FROM turn_log WHERE closed"))
        return count or 0

    async def _times(self, query: str) -> list[float]:
        async with self._engine.connect() as connection:
            return [float(time) for time in await connection.scalars(text(query))]


@pytest.fixture
async def turn_log(fresh_database_url: str) -> AsyncIterator[TurnLog]:
    engine = create_async_engine(fresh_database_url, poolclass=NullPool)
    async with engine.begin() as connection:
        for statement in _NOTE_TURNS:
            await connection.execute(text(statement))
    yield TurnLog(engine)
    await engine.dispose()
