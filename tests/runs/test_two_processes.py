"""Two real processes, one portal, one Postgres (W61, acceptance criteria 2, 3 and 5).

The portal is a small server on this machine that notes when each request arrives. Nothing
here asks a real portal."""

import asyncio
import itertools
import json
import os
import shutil
import signal
import sys
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from lawc.db.models import Run, RunStatus, Source
from lawc.db.models.fetch import FetchHost
from lawc.db.session import create_session_factory
from lawc.fetch import HostPolicy
from lawc.fetch.shared import LOOK_AGAIN_SECONDS
from lawc.runs import rates

if TYPE_CHECKING:
    from tests.runs.conftest import TurnLog

SCRIPT = Path(__file__).with_name("pace_process.py")
HOST = "127.0.0.1"
POLICY = HostPolicy(accept="*/*", rate_per_second=10, ceiling_per_minute=1200)
OK = b"HTTP/1.1 200 OK\r\ncontent-length: 2\r\nconnection: close\r\n\r\nok"
BOT_CHECK = (
    b"HTTP/1.1 202 Accepted\r\nx-amzn-waf-action: challenge\r\ncontent-length: 0\r\n"
    b"connection: close\r\n\r\n"
)
Sessions = async_sessionmaker[AsyncSession]


def gaps(times: list[float]) -> list[float]:
    return [later - earlier for earlier, later in itertools.pairwise(times)]


RUN_SCRIPT = Path(__file__).with_name("run_process.py")
CLI_SCRIPT = Path(__file__).with_name("cli_process.py")
TOY = Path(__file__).resolve().parents[1] / "collectors" / "toy_source"


def http_json(content: object) -> bytes:
    body = json.dumps(content).encode()
    head = f"HTTP/1.1 200 OK\r\ncontent-length: {len(body)}\r\nconnection: close\r\n\r\n"
    return head.encode() + body


@dataclass
class Portal:
    """The server's notes: when each request came, and from which process."""

    base: str = ""
    seen: list[tuple[float, str]] = field(default_factory=list)
    challenge_at: int | None = None
    during: dict[str, Callable[[], None]] = field(default_factory=dict)
    """What happens once, while a request for this path is on its way."""

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        request = await reader.readuntil(b"\r\n\r\n")
        self.seen.append((time.monotonic(), request.split()[1].decode().split("/")[1]))
        self.during.pop(request.split()[1].decode(), lambda: None)()
        refuses = len(self.seen) == self.challenge_at
        writer.write(BOT_CHECK if refuses else self.answer(request.split()[1].decode()))
        await writer.drain()
        writer.close()

    def answer(self, path: str) -> bytes:
        """`ok`, or what the toy source's API says to a run of the source at `/<name>/`."""
        _, name, *rest = path.split("/")
        if rest[0].startswith(("changes", "all")):
            urls = {f"D{n}": f"{self.base}/{name}/docs/D{n}.json" for n in range(500)}
            items = [{"id": key, "action": "added", "url": url} for key, url in urls.items()]
            return http_json({"items": items})
        if rest[0] == "docs":
            law = {"id": rest[1].removesuffix(".json"), "schema": "toy-1", "language": "nl"}
            articles = [{"number": "1", "text": "Tekst."}]
            return http_json({**law, "valid_from": "2026-01-01", "articles": articles})
        return OK

    def between(self, start: float, end: float) -> list[str]:
        return [name for at, name in self.seen if start <= at < end]


@pytest.fixture
async def portal() -> AsyncIterator[Portal]:
    notes = Portal()
    server = await asyncio.start_server(notes.serve, HOST, 0)
    notes.base = f"http://{HOST}:{server.sockets[0].getsockname()[1]}"
    async with server:
        yield notes


@pytest.fixture
async def sessions(fresh_database_url: str) -> AsyncIterator[Sessions]:
    engine = create_async_engine(fresh_database_url, poolclass=NullPool)
    yield create_session_factory(engine)
    await engine.dispose()


Start = Callable[..., Awaitable[asyncio.subprocess.Process]]


@pytest.fixture
async def start(portal: Portal, fresh_database_url: str) -> AsyncIterator[Start]:
    running: list[asyncio.subprocess.Process] = []

    async def begin(name: str, database: str = fresh_database_url) -> asyncio.subprocess.Process:
        arguments = (str(SCRIPT), name, portal.base, database, POLICY.model_dump_json())
        process = await asyncio.create_subprocess_exec(
            sys.executable, *arguments, stdout=asyncio.subprocess.PIPE
        )
        running.append(process)
        assert process.stdout is not None
        async with asyncio.timeout(30):
            assert await process.stdout.readline() == b"ready\n"
        return process

    yield begin
    for process in running:
        if process.returncode is None:
            process.kill()
        await process.wait()


async def until(portal: Portal, names: set[str], seconds: float = 20.0) -> None:
    """Wait until each of `names` has sent a request."""
    async with asyncio.timeout(seconds):
        while not names <= {name for _, name in portal.seen}:
            await asyncio.sleep(0.02)


async def more(portal: Portal, requests: int, name: str = "", seconds: float = 30.0) -> None:
    """Wait for this many more requests, of the process `name` if it is given."""

    def count() -> int:
        return sum(name in ("", who) for _, who in portal.seen)

    enough = count() + requests
    async with asyncio.timeout(seconds):
        while count() < enough:
            await asyncio.sleep(0.02)


async def set_rate(sessions: Sessions, rate: int) -> float:
    async with sessions.begin() as session:
        await rates.set_rate(session, HOST, POLICY, rate, by="a test", why="a test")
    return time.monotonic()


async def test_together_they_stay_within_the_rate_and_follow_a_change(
    portal: Portal, sessions: Sessions, start: Start, turn_log: "TurnLog"
) -> None:
    await start("a")
    await start("b")
    await until(portal, {"a", "b"})
    await more(portal, 20)
    await set_rate(sessions, 120)
    await more(portal, 8)
    async with sessions() as session:
        host = (await session.scalars(select(FetchHost))).one()
    assert host.changed_at is not None
    changed = host.changed_at.timestamp()

    asked = len(portal.seen)  # first: a request follows its turn
    given = await turn_log.counts_from()
    assert asked <= len(given), "no request without a turn"
    before, after = [t for t in given if t < changed], [t for t in given if t > changed]
    assert min(gaps(before)) >= 0.1 - 1e-6  # 600 a minute, both processes together
    assert min(gaps(after)) >= 0.5 - 1e-6  # 120 a minute, from the first turn on


async def test_a_new_rate_reaches_processes_that_wait_within_five_seconds(
    portal: Portal, sessions: Sessions, start: Start
) -> None:
    await set_rate(sessions, 1)
    await start("a")
    await start("b")
    await more(portal, 1 - len(portal.seen))
    await asyncio.sleep(1.5)
    assert len(portal.seen) == 1  # at one a minute the other waits
    changed = await set_rate(sessions, 600)
    async with asyncio.timeout(20):
        while set(portal.between(changed, changed + 60)) != {"a", "b"}:
            await asyncio.sleep(0.02)
    # Three seconds for a busy machine: at the old rate the wait is a minute.
    assert time.monotonic() - changed <= LOOK_AGAIN_SECONDS + 3


async def test_after_a_bot_check_to_one_nobody_asks_again(
    portal: Portal, sessions: Sessions, start: Start, turn_log: "TurnLog"
) -> None:
    processes = [await start("a"), await start("b")]
    await until(portal, {"a", "b"})  # both collect, so both have something to stop
    portal.challenge_at = len(portal.seen) + 1
    async with asyncio.timeout(30):
        for process in processes:
            assert await process.wait() == 3
            assert process.stdout is not None
            said = (await process.stdout.read()).decode()
            assert "HostClosedError" in said
            assert "x-amzn-waf-action" in said
    asked = len(portal.seen)
    assert await (await start("c")).wait() == 3
    assert len(portal.seen) == asked
    async with sessions() as session:
        host = (await session.scalars(select(FetchHost))).one()
    assert host.closed_by in {"a", "b"}
    assert asked <= len(await turn_log.given()), "no request without a turn"
    assert await turn_log.at_a_closed_host() == 0


async def test_a_killed_process_does_not_hold_up_the_other(portal: Portal, start: Start) -> None:
    killed = await start("a")
    await start("b")
    await until(portal, {"a", "b"})
    killed.kill()
    await killed.wait()
    await more(portal, 10, "b")


class Forwarder:
    """A way to Postgres that can be cut and restored, as a restart of the server does."""

    def __init__(self, database: str) -> None:
        url = make_url(database)
        self._target = (url.host or "127.0.0.1", url.port or 5432)
        self._url = url
        self._server: asyncio.Server | None = None
        self._writers: set[asyncio.StreamWriter] = set()
        self._port = 0

    async def open(self) -> str:
        self._server = await asyncio.start_server(self._forward, "127.0.0.1", self._port)
        self._port = self._server.sockets[0].getsockname()[1]
        url = self._url.set(host="127.0.0.1", port=self._port)
        return url.render_as_string(hide_password=False)

    def cut(self) -> None:
        assert self._server is not None
        self._server.close()
        for writer in self._writers:
            writer.transport.abort()
        self._writers.clear()

    async def _forward(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        there, back = await asyncio.open_connection(*self._target)
        self._writers |= {writer, back}

        async def pump(source: asyncio.StreamReader, sink: asyncio.StreamWriter) -> None:
            try:
                while data := await source.read(65536):
                    sink.write(data)
                    await sink.drain()
            except OSError:
                pass
            finally:
                sink.close()

        await asyncio.gather(pump(reader, back), pump(there, writer))


async def test_a_process_survives_a_postgres_that_goes_away(
    portal: Portal, sessions: Sessions, start: Start, fresh_database_url: str
) -> None:
    way = Forwarder(fresh_database_url)
    process = await start("a", await way.open())
    await until(portal, {"a"})
    way.cut()
    await asyncio.sleep(0.5)  # a request on its way still arrives
    cut = time.monotonic()
    await asyncio.sleep(3)
    assert portal.between(cut, cut + 3) == []  # without its pace, no request
    await way.open()
    back = time.monotonic()
    async with asyncio.timeout(20):
        while not portal.between(back, back + 60):
            await asyncio.sleep(0.05)
    assert portal.between(back, back + 0.9) == []  # a refusal met meanwhile is recorded first
    assert process.returncode is None
    way.cut()
    async with sessions() as session:
        assert await session.scalar(text("SELECT sum(requests) FROM fetch_slot")) is not None


def toy_source(directory: Path, name: str, portal: Portal) -> Path:
    """The toy source, asking `portal` at `/<name>/`."""
    source = directory / name
    shutil.copytree(TOY, source, ignore=shutil.ignore_patterns("__pycache__"))
    for file in ("source.toml", "collector.py"):
        code = (source / file).read_text(encoding="utf-8")
        code = code.replace("https://toy.example.test", f"{portal.base}/{name}")
        code = code.replace("toy.example.test", HOST)
        code = code.replace("rate_per_second = 1000", "rate_per_second = 10")
        (source / file).write_text(code, encoding="utf-8")
    return source


async def test_a_run_that_lost_its_lock_stops_when_another_run_has_it(
    portal: Portal, fresh_database_url: str, tmp_path: Path
) -> None:
    """Postgres drops the run lock with its connection. The first run waits for Postgres, and
    meanwhile a second run of the source starts, here over a way that still works."""

    async def begin(name: str, database: str) -> asyncio.subprocess.Process:
        source = toy_source(tmp_path, name, portal)
        return await asyncio.create_subprocess_exec(
            sys.executable, str(RUN_SCRIPT), str(source), database, stdout=asyncio.subprocess.PIPE
        )

    way = Forwarder(fresh_database_url)
    portal.during["/first/docs/D3.json"] = way.cut
    first = await begin("first", await way.open())
    second = None
    try:
        async with asyncio.timeout(40):  # the start of a process included
            while portal.during:
                await asyncio.sleep(0.02)
        second = await begin("second", fresh_database_url)
        await until(portal, {"second"})
        await way.open()
        back = time.monotonic()
        async with asyncio.timeout(30):
            while first.returncode is None and "first" not in portal.between(back, back + 60):
                await asyncio.sleep(0.05)
        assert "first" not in portal.between(back, back + 60), "two runs collect side by side"
        said, _ = await first.communicate()
        assert "failed: CallerReplacedError" in said.decode()
        assert "lost its run lock" in said.decode()
        assert second.returncode is None  # and the second run goes on
    finally:
        way.cut()
        for process in (first, second):
            if process is not None and process.returncode is None:
                process.kill()
                await process.wait()


COMPARES = """
    documents_per_work = seconds_per_document = 1.0
    named_works_route, named_works_max = "all", 100

    def countable_routes(self): return ()
    async def count_works(self, routes, start, end): return 0
    def comparable_routes(self): return ("all",)
    def covers(self, route, work_type, metadata): return True
    def work_of(self, expression_native_id): return expression_native_id
    def describe_batch(self): return 100
    async def describe_works(self, works): return []
    async def why_gone(self, route, works): return {}

    async def listed_pages(self, route):
        for page in range(500):
            await self.http.get(self.config.endpoint("all").replace("/all", f"/docs/D{page}.json"))
            yield [f"D{page}"]
"""
"""What a collector needs for `lawc compare`, with a list of 500 pages."""


async def lawc_command(
    tmp_path: Path, portal: Portal, database: str, *arguments: str
) -> asyncio.subprocess.Process:
    """A `lawc` command, as a container of its own runs it."""
    source = toy_source(tmp_path / "sources", "toy_source", portal)
    with (source / "collector.py").open("a", encoding="utf-8") as code:
        code.write(COMPARES)
    return await asyncio.create_subprocess_exec(
        sys.executable,
        str(CLI_SCRIPT),
        str(source.parent),
        *arguments,
        env={**os.environ, "LAWC_ENV": "local", "LAWC_DATABASE_URL": database},
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )


@pytest.mark.parametrize(
    "arguments",
    [
        ("run", "toy_source"),
        ("backfill", "toy_source", "--from", "2026-01-01", "--to", "2026-01-31"),
        ("compare", "toy_source", "--route", "all"),
    ],
    ids=lambda arguments: arguments[0],
)
async def test_a_command_that_is_told_to_stop_ends_and_closes_its_run(
    arguments: tuple[str, ...],
    portal: Portal,
    sessions: Sessions,
    fresh_database_url: str,
    tmp_path: Path,
) -> None:
    """`docker stop` sends SIGTERM. Without an answer to it the process is killed later, and
    its run stays `running`."""
    async with sessions.begin() as session:  # `compare` wants a source that has collected
        session.add(Source(key="toy_source", name="Toy source", jurisdiction="XX"))
    process = await lawc_command(tmp_path, portal, fresh_database_url, *arguments)
    try:
        await more(portal, 5, "toy_source")
        process.send_signal(signal.SIGTERM)
        async with asyncio.timeout(15):
            _, logged = await process.communicate()
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    assert process.returncode == 128 + signal.SIGTERM, logged.decode()[-2000:]
    assert "Traceback" not in logged.decode()
    async with sessions() as session:
        runs = list(await session.scalars(select(Run)))
    ends = [(run.status, run.error, run.finished_at is not None) for run in runs]
    closed = (RunStatus.CANCELLED, "cancelled", True)
    assert ends == ([] if arguments[0] == "compare" else [closed])


async def test_a_stopped_run_names_the_command_for_a_refusal_it_cannot_store(
    portal: Portal, fresh_database_url: str, tmp_path: Path
) -> None:
    way = Forwarder(fresh_database_url)
    portal.challenge_at = 5
    portal.during["/toy_source/docs/D3.json"] = way.cut
    process = await lawc_command(tmp_path, portal, await way.open(), "run", "toy_source")
    try:
        async with asyncio.timeout(40):
            while portal.during:
                await asyncio.sleep(0.02)
        await asyncio.sleep(1)  # the refusal arrives, and cannot be stored
        process.send_signal(signal.SIGTERM)
        async with asyncio.timeout(30):
            _, logged = await process.communicate()
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    lines = [json.loads(line)["msg"] for line in logged.decode().splitlines() if line[:1] == "{"]
    assert any(f"run `lawc rates close {HOST} " in line for line in lines), lines
    assert any("`lawc runs cancel 1` closes it" in line for line in lines), lines
    assert process.returncode == 128 + signal.SIGTERM
