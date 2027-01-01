"""`GET /readyz` (W53): 503 when the database hangs, within 5 seconds, whatever it does.

`/healthz` never asks the database, so it stays green while every request hangs. The hard
case is a query that neither ends nor reacts to being cancelled, as on a disk that stopped
answering. Two stand-ins: a check that blocks for ever, and a proxy before the real
Postgres that goes silent, so the real driver waits on a real connection.
"""

import asyncio
import logging
import os
import signal
import socket
import subprocess
import sys
import textwrap
import threading
import time
from collections.abc import AsyncIterator, Iterator
from typing import Any

import httpx2
import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from lawc.api.app import create_app
from lawc.api.readiness import LIMIT, DatabaseProbe, Readiness, conninfo_of
from lawc.collectors.registry import RegisteredSource, Registry
from lawc.config import Settings
from lawc.db.session import create_engine

READY = {"status": "ok"}
UNAVAILABLE = {"status": "unavailable"}


class Blocked:
    """A check that never returns until `release` is set: nothing else can end it."""

    def __init__(self) -> None:
        self.release = threading.Event()
        self.calls = 0

    def __call__(self) -> str | None:
        self.calls += 1
        self.release.wait()
        return None


@pytest.fixture
def blocked() -> Iterator[Blocked]:
    check = Blocked()
    yield check
    check.release.set()


def app_with(readiness: Readiness | None = None, **kwargs: Any) -> FastAPI:
    return create_app(
        Settings(_env_file=None), registry=Registry([]), readiness=readiness, **kwargs
    )


async def beat(sessions: async_sessionmaker[AsyncSession], seconds_ago: float) -> None:
    async with sessions.begin() as session:
        await session.execute(
            text(
                "insert into procrastinate_workers (last_heartbeat) "
                "values (now() - make_interval(secs => :ago))"
            ),
            {"ago": seconds_ago},
        )


# --- the answer ---------------------------------------------------------------------- #


async def test_ready_when_the_database_answers_and_the_worker_beats(
    api_engine: AsyncEngine, sessions: async_sessionmaker[AsyncSession]
) -> None:
    await beat(sessions, 3600)  # a killed worker's row: the newest one counts
    await beat(sessions, 5)
    with TestClient(app_with(engine=api_engine)) as client:
        response = client.get("/readyz")
        assert (response.status_code, response.json()) == (200, READY)
        assert response.headers["cache-control"] == "no-store"
        head = client.head("/readyz")
        assert (head.status_code, head.content) == (200, b"")


@pytest.mark.parametrize(
    ("ages", "reason"),
    [([], "no worker"), ([90.0], "heartbeat is over 60 seconds old")],
)
async def test_unavailable_without_a_fresh_heartbeat_and_only_the_log_says_why(
    ages: list[float],
    reason: str,
    api_engine: AsyncEngine,
    sessions: async_sessionmaker[AsyncSession],
    caplog: pytest.LogCaptureFixture,
) -> None:
    for age in ages:
        await beat(sessions, age)
    with TestClient(app_with(engine=api_engine)) as client:
        response = client.get("/readyz")
    assert (response.status_code, response.json()) == (503, UNAVAILABLE)
    assert reason in caplog.text


def test_unavailable_when_nothing_listens_and_the_body_does_not_say_where() -> None:
    with socket.create_server(("127.0.0.1", 0)) as server:
        port = server.getsockname()[1]
    settings = Settings(_env_file=None, database_url=f"postgresql://u:secret@127.0.0.1:{port}/x")
    with TestClient(create_app(settings, registry=Registry([]))) as client:
        response = client.get("/readyz")
    assert (response.status_code, response.json()) == (503, UNAVAILABLE)


@pytest.mark.parametrize("password", ["hunter two", "hunter%20two", "hun'ter%5C two"])
def test_no_part_of_a_password_with_a_space_reaches_the_log(
    password: str, caplog: pytest.LogCaptureFixture
) -> None:
    """libpq refuses an unescaped space, and its message repeats what follows it."""
    with socket.create_server(("127.0.0.1", 0)) as server:
        port = server.getsockname()[1]
    url = f"postgresql://u:{password}@127.0.0.1:{port}/x?application_name=api"
    given = psycopg.conninfo.conninfo_to_dict(conninfo_of(make_url(url)))
    assert given["password"] == make_url(url).password
    assert (given["host"], given["port"], given["dbname"]) == ("127.0.0.1", str(port), "x")
    assert given["application_name"] == "api"
    settings = Settings(_env_file=None, database_url=url)
    with TestClient(create_app(settings, registry=Registry([]))) as client:
        assert client.get("/readyz").status_code == 503
    assert "not ready: " in caplog.text
    assert "refused" in caplog.text  # it got as far as connecting
    for part in ("hun", "ter", "two"):
        assert part not in caplog.text


def test_the_reason_is_logged_when_it_changes_not_at_every_check(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="lawc.api.readiness")
    answers: list[str | None] = [None, "down", "down", "late", None, None]
    with TestClient(app_with(Readiness(lambda: answers.pop(0), reuse=0))) as client:
        codes = [client.get("/readyz").status_code for _ in range(6)]
    assert codes == [200, 503, 503, 503, 200, 200]
    said = [r.message for r in caplog.records if r.name == "lawc.api.readiness"]
    assert said == ["not ready: down", "not ready: late", "ready again"]


# --- a check that hangs -------------------------------------------------------------- #


def test_a_check_that_never_ends_is_answered_within_five_seconds(blocked: Blocked) -> None:
    with TestClient(app_with(Readiness(blocked))) as client:  # the limit production uses
        started = time.monotonic()
        response = client.get("/readyz")
        first = time.monotonic() - started
        assert (response.status_code, response.json()) == (503, UNAVAILABLE)
        assert LIMIT - 0.1 < first < 5
        again = time.monotonic()
        assert client.get("/readyz").status_code == 503
        assert time.monotonic() - again < 0.5  # known to hang: no second wait
    assert blocked.calls == 1


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_a_check_that_breaks_off_does_not_block_the_next_one() -> None:
    """Not only an `Exception` ends a thread: the page must not wait for it for good."""
    calls: list[int] = []

    def check() -> None:
        calls.append(1)
        if len(calls) == 1:
            raise SystemExit

    with TestClient(app_with(Readiness(check, reuse=0))) as client:
        started = time.monotonic()
        assert client.get("/readyz").status_code == 503
        assert time.monotonic() - started < LIMIT / 2  # it ended, so nothing to wait for
        assert client.get("/readyz").status_code == 200
    # The thread reports its SystemExit after the page has its answer. Wait for it, or pytest
    # puts the report on whichever test runs next.
    for thread in threading.enumerate():
        if thread.name == "readyz":
            thread.join(5)


def test_an_answer_that_came_too_late_does_not_count(blocked: Blocked) -> None:
    with TestClient(app_with(Readiness(blocked, limit=1))) as client:
        assert client.get("/readyz").status_code == 503
        blocked.release.set()
        time.sleep(1)
        # The late "ready" is thrown away: this one is a new check, which answers at once.
        assert client.get("/readyz").status_code == 200
    assert blocked.calls == 2


def test_a_result_is_reused_for_a_while() -> None:
    calls: list[int] = []

    def check() -> None:
        calls.append(1)

    with TestClient(app_with(Readiness(check, reuse=3))) as client:
        assert [client.get("/readyz").status_code for _ in range(5)] == [200] * 5
        assert len(calls) == 1
        time.sleep(3.1)
        client.get("/readyz")
    assert len(calls) == 2


SERVER = """
    import signal, sys, threading, uvicorn
    from lawc.api.app import create_app
    from lawc.api.readiness import Readiness
    from lawc.collectors.registry import Registry
    from lawc.config import Settings

    readiness = Readiness(lambda: threading.Event().wait() and None, limit=0.3)
    app = create_app(Settings(_env_file=None), registry=Registry([]), readiness=readiness)
    # As process 1 of a container: uvicorn ends by raising SIGTERM again, which the kernel
    # ignores for process 1, so Python exits the normal way and joins its threads.
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    uvicorn.run(app, host="127.0.0.1", port=int(sys.argv[1]))
"""


def test_a_hanging_check_does_not_keep_the_process_from_stopping() -> None:
    """A deploy during an outage stops the API as quickly as any other."""
    with socket.create_server(("127.0.0.1", 0)) as server:
        port = server.getsockname()[1]
    process = subprocess.Popen(  # noqa: S603 - this file's own script
        [sys.executable, "-c", textwrap.dedent(SERVER), str(port)],
        env={**os.environ, "LAWC_ENV": "test"},
        stderr=subprocess.DEVNULL,
    )
    try:
        for _ in range(150):
            try:
                assert httpx2.get(f"http://127.0.0.1:{port}/readyz").status_code == 503
                break
            except httpx2.TransportError:
                time.sleep(0.1)
        else:
            pytest.fail("the server did not start")
        process.send_signal(signal.SIGTERM)
        process.wait(timeout=5)
    finally:
        process.kill()
        process.wait()


# --- the real driver on a database that goes silent ---------------------------------- #


class SilentProxy:
    """Postgres behind a proxy that can stop passing anything on, connections kept open:
    to the client, what a server waiting for its disk looks like. `opened` counts them."""

    def __init__(self, host: str, port: int) -> None:
        self._target = (host, port)
        self._server = socket.create_server(("127.0.0.1", 0))
        self.port: int = self._server.getsockname()[1]
        self.opened = 0
        self._sockets: list[socket.socket] = []
        self.passing = threading.Event()
        self.passing.set()
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                client, _ = self._server.accept()
            except OSError:
                return
            self.opened += 1
            server = socket.create_connection(self._target)
            self._sockets += [client, server]
            for pair in ((client, server), (server, client)):
                threading.Thread(target=self._pump, args=pair, daemon=True).start()

    def _pump(self, source: socket.socket, sink: socket.socket) -> None:
        try:
            while data := source.recv(65536):
                self.passing.wait()
                sink.sendall(data)
        except OSError:
            return

    def cut(self) -> None:
        """Close every connection, as a restart of Postgres does."""
        for one in self._sockets:
            one.close()
        self._sockets.clear()

    def close(self) -> None:
        self.passing.set()
        self._server.close()
        self.cut()


@pytest.fixture
def proxy(fresh_database_url: str) -> Iterator[SilentProxy]:
    url = make_url(fresh_database_url)
    proxy = SilentProxy(url.host or "localhost", url.port or 5432)
    yield proxy
    proxy.close()


@pytest.fixture
async def small_pool(fresh_database_url: str) -> AsyncIterator[AsyncEngine]:
    """The API's engine with a single connection: anything that takes it blocks `/v1`."""
    settings = Settings(_env_file=None, database_url=fresh_database_url)
    engine = create_engine(settings, pool_size=1, max_overflow=0, pool_timeout=1)
    yield engine
    await engine.dispose()


async def test_an_outage_costs_one_connection_and_ends_by_itself(
    proxy: SilentProxy,
    small_pool: AsyncEngine,
    fresh_database_url: str,
    toy: RegisteredSource,
    sessions: async_sessionmaker[AsyncSession],
    issue_key: Any,
) -> None:
    await beat(sessions, 1)
    key = await issue_key()
    through = make_url(fresh_database_url).set(host="127.0.0.1", port=proxy.port)
    readiness = Readiness(DatabaseProbe(conninfo_of(through)), limit=1, reuse=0)
    app = create_app(
        Settings(_env_file=None, database_url=fresh_database_url),
        engine=small_pool,
        registry=Registry([toy]),
        readiness=readiness,
    )
    transport = httpx2.ASGITransport(app=app)
    async with httpx2.AsyncClient(transport=transport, base_url="http://api") as client:
        assert (await client.get("/readyz")).status_code == 200

        proxy.passing.clear()
        started = time.monotonic()
        waiting = [asyncio.create_task(client.get("/readyz")) for _ in range(40)]
        await asyncio.sleep(0.2)  # they all wait now; `/v1` has its connection all the same
        headers = {"Authorization": f"Bearer {key.key}"}
        assert (await client.get("/v1/usage", headers=headers)).status_code == 200
        codes = {response.status_code for response in await asyncio.gather(*waiting)}
        assert codes == {503}
        assert time.monotonic() - started < 2
        for _ in range(5):
            assert (await client.get("/readyz")).status_code == 503
        assert proxy.opened == 1

        proxy.passing.set()
        await asyncio.sleep(0.3)
        assert (await client.get("/readyz")).status_code == 200
        assert proxy.opened == 1  # the same connection, never given up
    readiness.close()


async def test_a_restarted_postgres_is_reached_again_in_the_same_check(
    proxy: SilentProxy, fresh_database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    await beat(sessions, 1)
    through = make_url(fresh_database_url).set(host="127.0.0.1", port=proxy.port)
    probe = DatabaseProbe(conninfo_of(through))
    assert probe() is None
    proxy.cut()
    assert probe() is None
    assert proxy.opened == 2
    probe.close()


async def test_the_connection_is_never_left_in_a_transaction_and_its_death_is_noticed(
    fresh_database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    probe = DatabaseProbe(conninfo_of(make_url(fresh_database_url)))
    probe()
    async with sessions() as session:
        states = await session.scalars(
            text(
                "select state from pg_stat_activity where application_name = 'lawc-readyz' "
                "and datname = current_database()"
            )
        )
        assert set(states) == {"idle"}  # not "idle in transaction", which holds back vacuum
    connection = probe.connection
    assert connection is not None
    given = psycopg.conninfo.conninfo_to_dict(connection.info.dsn)
    wanted = {
        "keepalives_idle": "10",
        "keepalives_interval": "5",
        "keepalives_count": "3",
        "tcp_user_timeout": "10000",
        "connect_timeout": "3600",
    }
    assert {name: str(given.get(name)) for name in wanted} == wanted
    probe.close()
