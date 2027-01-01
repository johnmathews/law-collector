"""The record of the repair agent (W69): what a session did, what it cost, and that both can be
read afterwards, whatever happened to the session, the worker or the database.

Postgres follows the stack convention (`tests/db/conftest.py`). No container starts: the
sandbox is a stub that reports steps and an end.
"""

import argparse
import asyncio
import contextlib
import gc
import importlib.util
import json
import logging
import signal
import sys
import tempfile
import time
from collections.abc import AsyncIterator, Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import ModuleType
from typing import Any, cast

import pytest
from prometheus_client import CollectorRegistry
from sqlalchemy import func, select, update
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from lawc.config import Settings
from lawc.db.models import Run, Source
from lawc.db.models.healer import (
    AgentSession,
    AgentSessionStatus,
    AgentStep,
    Incident,
    IncidentState,
    SessionEnd,
)
from lawc.healer import agent_cli, record, sandbox
from lawc.healer.agent_cli import plain, run_agent
from lawc.healer.budget import (
    AgentBudget,
    BudgetExhaustedError,
    HealerMetrics,
    ModelUse,
    month_money,
    month_start,
)
from lawc.healer.incidents import IncidentRecord
from lawc.healer.metrics import OUTCOME_CODES, READ, READ_AT, show_agent
from lawc.healer.record import SessionOutcomes, StepLog, delete_old_texts, storable
from lawc.healer.sandbox import (
    Sandbox,
    SandboxConfig,
    SessionRequest,
    SessionResult,
    SessionStatus,
    StepSink,
    run_budgeted_session,
)
from lawc.healer.tools import ToolHandler
from lawc.runs.source_metrics import SourceFigures

HERE = Path(__file__).resolve().parent
NOW = datetime(2026, 12, 14, 9, 0, tzinfo=UTC)
MARK = "MARKED-TEXT-OF-A-DOCUMENT"
Sessions = async_sessionmaker[AsyncSession]


def _load_db_conftest() -> ModuleType:
    path = HERE.parent / "db" / "conftest.py"
    spec = importlib.util.spec_from_file_location("lawc_tests_record_db_fixtures", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_db = _load_db_conftest()
postgres_available = _db.postgres_available
template_database = _db.template_database
fresh_database_url = _db.fresh_database_url


@pytest.fixture
async def sessions(fresh_database_url: str) -> AsyncIterator[Sessions]:
    engine = create_async_engine(fresh_database_url, poolclass=NullPool)
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


class Away:
    """A database that can go away."""

    def __init__(self, real: Sessions, *, away: bool = True) -> None:
        self.real, self.away, self.asked = real, away, 0

    def __call__(self) -> AsyncSession:
        self.asked += 1
        if self.away:
            raise OperationalError("INSERT INTO agent_step", {}, OSError("the server is gone"))
        return self.real()


def the(sessions: Away) -> Sessions:
    return cast("Sessions", sessions)


class Stub(Sandbox):
    """A sandbox that reports `steps` and then ends with `end`, or does what it says."""

    def __init__(
        self,
        steps: list[Any],
        end: SessionResult | BaseException | None = None,
        then: Callable[[], Any] | None = None,
    ) -> None:
        super().__init__(
            SandboxConfig(
                gate_socket=Path("/nonexistent/gate.sock"),
                model="claude-opus-5-5",
                session_cap_usd=Decimal(5),
                max_turns=5,
                timeout_seconds=60,
            )
        )
        self.steps, self.end, self.then = steps, end, then

    async def run(
        self, request: SessionRequest, tools: ToolHandler, *, on_step: StepSink | None = None
    ) -> SessionResult:
        assert on_step is not None
        for step in self.steps:
            on_step(step)
        if self.then is not None:
            await self.then()
        if isinstance(self.end, BaseException):
            raise self.end
        return self.end or ended()


def ended(
    status: SessionStatus = SessionStatus.FINISHED, spent: str | None = "1.25", detail: str = "done"
) -> SessionResult:
    use = ModelUse(3, 1000, 200, 5000, 300) if spent is not None else None
    return SessionResult("s-1", status, Decimal(spent) if spent else None, detail, use=use)


def settings(**changes: Any) -> Settings:
    return Settings(_env_file=None, env="local", **{"healer_enabled": True, **changes})


def budget_of(sessions: Sessions, clock: Callable[[], datetime] = lambda: NOW) -> AgentBudget:
    metrics = HealerMetrics(CollectorRegistry())
    return AgentBudget.from_settings(settings(), sessions, metrics=metrics, clock=clock)


async def run(
    sessions: Sessions, stub: Stub, key: str = "s-1", budget: AgentBudget | None = None, **of: Any
) -> SessionResult:
    return await run_budgeted_session(
        SessionRequest("nl_bwb", Path("/bundle"), "Fix it.", session_key=key, **of),
        cast("ToolHandler", None),
        settings=settings(),
        budget=budget or budget_of(sessions),
        sandbox=stub,
    )


async def row_of(sessions: Sessions, key: str = "s-1") -> AgentSession:
    async with sessions() as session:
        row = await session.scalar(select(AgentSession).where(AgentSession.session_key == key))
    assert row is not None
    return row


async def steps_of(sessions: Sessions, key: str = "s-1") -> list[dict[str, Any]]:
    async with sessions() as session:
        return list(
            await session.scalars(
                select(AgentStep.content)
                .join(AgentSession, AgentSession.id == AgentStep.session_id)
                .where(AgentSession.session_key == key)
                .order_by(AgentStep.nth)
            )
        )


async def an_incident(sessions: Sessions, key: str = "20261214-abcdef", **values: Any) -> int:
    async with sessions() as session, session.begin():
        source = Source(key=f"src_{key[-6:]}", name="Toy", jurisdiction="XX")
        session.add(source)
        await session.flush()
        failed = Run(source_id=source.id)
        session.add(failed)
        await session.flush()
        given = {"state": IncidentState.OPEN, "opened_at": NOW, "updated_at": NOW, **values}
        incident = Incident(
            key=key,
            source_key=source.key,
            run_id=failed.id,
            last_run_id=failed.id,
            reason="quarantined",
            **given,
        )
        session.add(incident)
        await session.flush()
        return incident.id


def says(text: str) -> dict[str, Any]:
    return {"kind": "text", "text": text}


# --- a session and its steps --------------------------------------------------------- #


async def test_a_session_keeps_its_steps_its_end_its_tokens_and_its_incident(
    sessions: Sessions,
) -> None:
    incident = await an_incident(sessions)
    steps = [says("I look."), {"kind": "tool_use", "name": "Read", "input": {"file_path": "/b"}}]
    await run(sessions, Stub(steps), incident_key="20261214-abcdef", attempt=2)

    row = await row_of(sessions)
    assert await steps_of(sessions) == steps
    assert (row.steps, row.steps_missing) == (2, 0)
    assert (row.incident_id, row.attempt) == (incident, 2)
    assert (row.ended, row.ended_detail) == (SessionEnd.FINISHED, "done")
    assert row.spent_usd == Decimal("1.25")
    assert not row.spent_is_cap
    assert (row.model_calls, row.input_tokens, row.output_tokens) == (3, 1000, 200)
    assert (row.cache_read_tokens, row.cache_write_tokens) == (5000, 300)


@pytest.mark.parametrize(
    ("end", "how", "spent", "is_cap"),
    [
        (ended(SessionStatus.TIMEOUT), SessionEnd.TIMEOUT, "1.25", False),
        (ended(SessionStatus.FAILED), SessionEnd.FAILED, "1.25", False),
        (ended(SessionStatus.FAILED, None), SessionEnd.FAILED, "5", True),
        (RuntimeError("the sandbox broke"), SessionEnd.FAILED, "5", True),
        (asyncio.CancelledError(), SessionEnd.STOPPED, "5", True),
    ],
)
async def test_a_session_that_ends_badly_is_recorded_too(
    sessions: Sessions, end: Any, how: SessionEnd, spent: str, is_cap: bool
) -> None:
    stub = Stub([says("I look.")], end)
    if isinstance(end, BaseException):
        with pytest.raises(type(end)):
            await run(sessions, stub)
    else:
        await run(sessions, stub)
    row = await row_of(sessions)
    assert (row.status, row.ended) == (AgentSessionStatus.FAILED, how)
    assert (row.spent_usd, row.spent_is_cap) == (Decimal(spent), is_cap)
    assert await steps_of(sessions) == [says("I look.")]


async def test_a_killed_worker_leaves_the_steps_until_then_and_the_session_is_settled(
    sessions: Sessions, fresh_database_url: str, tmp_path: Path
) -> None:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        str(HERE / "session_process.py"),
        fresh_database_url,
        str(tmp_path),
        stdout=asyncio.subprocess.PIPE,
    )
    assert process.stdout is not None
    try:
        async with asyncio.timeout(40):
            assert (await process.stdout.readline()).strip() == b"working"
            while len(await steps_of(sessions, "killed")) < 2:
                await asyncio.sleep(0.1)
    finally:
        process.send_signal(signal.SIGKILL)
        await process.wait()

    row = await row_of(sessions, "killed")
    assert (row.status, row.steps) == (AgentSessionStatus.RUNNING, 2)
    figures = SourceFigures(CollectorRegistry(), READ, READ_AT)
    later = row.started_at + timedelta(hours=1, minutes=1)
    await show_agent(sessions, settings(), figures, lambda: later)
    row = await row_of(sessions, "killed")
    assert (row.ended, row.spent_usd, row.spent_is_cap) == (SessionEnd.STOPPED, Decimal(5), True)
    assert len(await steps_of(sessions, "killed")) == 2


async def test_a_step_past_a_limit_is_counted_and_the_record_says_so(sessions: Sessions) -> None:
    await budget_of(sessions).reserve(source_key="nl_bwb", model="m", session_key="s-1")
    log_ = StepLog(sessions, "s-1", max_steps=3)
    for n in range(5):
        log_.add(says(str(n)))
    await log_.finish()
    row = await row_of(sessions)
    assert (row.steps, row.steps_missing) == (3, 2)

    small = StepLog(sessions, "s-1", max_bytes=100)
    small.add(says("x" * 60))
    small.add(says("y" * 60))
    assert (len(small._waiting), small.missing) == (1, 1)


async def test_one_step_that_is_too_large_does_not_push_out_the_next(sessions: Sessions) -> None:
    huge = {"kind": "tool_use", "input": {str(n): "x" * 2000 for n in range(50)}}
    await run(sessions, Stub([huge, says("after it")]))
    first, second = await steps_of(sessions)
    assert first["kind"] == "tool_use"
    assert first["note"].startswith("left out: 10")
    assert second == says("after it")


async def test_what_postgres_refuses_in_json_is_replaced(sessions: Sessions) -> None:
    hostile = json.loads('{"kind": "text", "text": "a\\u0000b\\ud800c", "n": NaN, "m": [1e999]}')
    await run(sessions, Stub([hostile, "not an object"]))
    assert await steps_of(sessions) == [
        {"kind": "text", "text": "a\ufffdb?c", "n": "nan", "m": ["inf"]},
        {"value": "not an object"},
    ]
    assert storable(None) is None


# --- a database that is away --------------------------------------------------------- #


async def test_without_the_database_memory_is_bounded_and_the_cost_still_arrives(
    sessions: Sessions, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(record, "AGAIN_SECONDS", 0.05)
    monkeypatch.setattr(record, "KEEP_TRYING_SECONDS", 10.0)
    away = Away(sessions, away=False)
    logs: list[StepLog] = []

    def small(factory: Sessions, key: str) -> StepLog:
        logs.append(StepLog(factory, key, every=0.01, max_bytes=10_000))
        return logs[-1]

    monkeypatch.setattr(sandbox, "StepLog", small)
    back: list[asyncio.Task[None]] = []

    async def gone() -> None:
        assert sum(len(json.dumps(w["content"])) for w in logs[0]._waiting) <= 10_000
        await asyncio.sleep(0.1)  # several saves fail

        async def comes_back() -> None:
            await asyncio.sleep(0.3)
            away.away = False

        back.append(asyncio.create_task(comes_back()))

    stub = Stub([says(MARK + "x" * 1000)] * 40, then=gone)
    budget = budget_of(the(away))
    original = budget.reserve

    async def reserve(**given: Any) -> Any:
        held = await original(**given)
        away.away = True  # from here to after the end of the session
        return held

    monkeypatch.setattr(budget, "reserve", reserve)
    with caplog.at_level(logging.DEBUG):
        await run(sessions, stub, budget=budget)
    await back[0]

    row = await row_of(sessions)
    assert (row.status, row.spent_usd) == (AgentSessionStatus.FINISHED, Decimal("1.25"))
    assert row.steps == len(await steps_of(sessions)) > 0
    assert row.steps + row.steps_missing == 40
    assert (
        "cost of a repair session is not saved yet: (builtins.OSError) the server is gone"
        in caplog.text
    )
    # Said once, not at every try.
    assert caplog.text.count("steps of a repair session not saved yet") == 1


async def test_a_settlement_that_never_arrives_is_an_error_and_the_row_stays_reserved(
    sessions: Sessions, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(record, "AGAIN_SECONDS", 0.01)
    monkeypatch.setattr(record, "KEEP_TRYING_SECONDS", 0.05)
    away = Away(sessions, away=False)

    async def gone() -> None:
        away.away = True

    with pytest.raises(OperationalError), caplog.at_level(logging.DEBUG):
        await run(sessions, Stub([says(MARK)], then=gone), budget=budget_of(the(away)))
    assert (await row_of(sessions)).status is AgentSessionStatus.RUNNING  # its cap is held
    assert "steps of a repair session are lost" in caplog.text


async def test_steps_that_the_database_refuses_end_nothing(
    sessions: Sessions, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def broken(factory: Sessions, key: str) -> StepLog:
        steps = StepLog(factory, key, every=0.01)
        steps._accepted = -1  # so the first step gets number 0, which the table refuses
        return steps

    monkeypatch.setattr(sandbox, "StepLog", broken)

    async def a_while() -> None:
        await asyncio.sleep(0.2)

    with caplog.at_level(logging.DEBUG):
        result = await run(sessions, Stub([says(MARK), says(MARK)], then=a_while))
    assert result.status is SessionStatus.FINISHED
    row = await row_of(sessions)
    assert (row.ended, row.spent_usd) == (SessionEnd.FINISHED, Decimal("1.25"))
    assert (row.steps, row.steps_missing) == (0, 2)
    assert "violates check constraint" in caplog.text  # the log says why


async def test_a_worker_that_stops_without_a_database_stops_at_once(
    sessions: Sessions, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    away = Away(sessions, away=False)

    async def gone() -> None:
        away.away = True

    stub = Stub([says(MARK)], asyncio.CancelledError(), then=gone)
    monkeypatch.setattr(record, "AGAIN_SECONDS", 1.0)
    monkeypatch.setattr(record, "KEEP_TRYING_SECONDS", 3.0)
    with pytest.raises(asyncio.CancelledError), caplog.at_level(logging.DEBUG):
        await run(sessions, stub, budget=budget_of(the(away)))
    assert caplog.text.count("cost of a repair session is not saved yet") == 1


class Silent:
    """A database that takes a connection and then never answers, also not to a cancel."""

    def __init__(self, real: Sessions) -> None:
        self.real, self.silent, self.asked = real, False, 0

    def __call__(self) -> Any:
        self.asked += 1
        return self if self.silent else self.real()

    async def __aenter__(self) -> Any:
        while self.silent:
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.sleep(0.02)
        raise OSError

    async def __aexit__(self, *_: object) -> None: ...


async def test_a_worker_that_stops_on_a_silent_connection_stops_in_time(
    sessions: Sessions, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(record, "STOP_SAVE_SECONDS", 0.2)
    monkeypatch.setattr(record, "STOP_SECONDS", 0.6)
    database = Silent(sessions)

    def often(factory: Sessions, key: str) -> StepLog:
        return StepLog(factory, key, every=0.01)

    monkeypatch.setattr(sandbox, "StepLog", often)

    async def goes_silent() -> None:
        database.silent = True
        await asyncio.sleep(0.2)  # a save hangs by now

    factory = cast("Sessions", database)
    stub = Stub([says("a")], asyncio.CancelledError(), then=goes_silent)
    began = time.monotonic()
    try:
        with pytest.raises(asyncio.CancelledError):
            await run(sessions, stub, budget=budget_of(factory))
        # 0.2 of work, 0.6 for the cost and three times 0.2 for the steps.
        assert time.monotonic() - began < 2.2
        assert database.asked <= 5, "the reservation, the settlement, a save and two new ones"
    finally:
        database.silent = False
        await asyncio.sleep(0.1)  # what hung fails now, the saves and the settlement
    gc.collect()
    assert "never retrieved" not in caplog.text
    assert (await row_of(sessions)).status is AgentSessionStatus.RUNNING  # its cap is held


class Relay:
    """Stands before Postgres. `silence` leaves the connections that are open now without an
    answer, for good, as a lost network path does; a new connection works."""

    def __init__(self, url: URL) -> None:
        self.url, self.open, self.tasks = url, list[asyncio.Event](), set[asyncio.Task[None]]()

    async def __aenter__(self) -> URL:
        self.server = await asyncio.start_server(self.relay, "127.0.0.1", 0)
        return self.url.set(host="127.0.0.1", port=self.server.sockets[0].getsockname()[1])

    async def __aexit__(self, *_: object) -> None:
        self.server.close()
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)

    def silence(self) -> None:
        for connection in self.open:
            connection.clear()

    async def relay(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        answers = asyncio.Event()
        answers.set()
        self.open.append(answers)
        far, to_far = await asyncio.open_connection(self.url.host, self.url.port)

        async def pump(source: asyncio.StreamReader, sink: asyncio.StreamWriter) -> None:
            try:
                while data := await source.read(65536):
                    await answers.wait()
                    sink.write(data)
                    await sink.drain()
            finally:
                sink.close()

        for pair in ((reader, to_far), (far, writer)):
            self.tasks.add(asyncio.create_task(pump(*pair)))


@pytest.mark.parametrize("then", ["it goes on", "it ends", "the worker stops"])
async def test_one_silent_connection_loses_no_step(
    fresh_database_url: str,
    sessions: Sessions,
    monkeypatch: pytest.MonkeyPatch,
    then: str,
) -> None:
    monkeypatch.setattr(record, "AGAIN_SECONDS", 0.01)
    monkeypatch.setattr(record, "ONE_TRY_SECONDS", 1.0)

    def often(factory: Sessions, key: str) -> StepLog:
        return StepLog(factory, key, every=0.05, last_save=1.0)

    monkeypatch.setattr(sandbox, "StepLog", often)
    relay = Relay(make_url(fresh_database_url))

    async def silent() -> None:
        while not await steps_of(sessions):
            await asyncio.sleep(0.02)
        relay.silence()

    class Longer(Stub):
        async def run(self, request: Any, tools: Any, *, on_step: Any = None) -> SessionResult:
            result = await super().run(request, tools, on_step=on_step)
            for n in range(30):
                on_step(says(str(n)))
            await asyncio.sleep(2.5 if then == "it goes on" else 0.2)  # a save hangs by now
            if then == "the worker stops":
                raise asyncio.CancelledError
            return result

    async with relay as url:
        engine = create_async_engine(url)  # with its pool, as the worker has it
        try:
            stops = pytest.raises(asyncio.CancelledError)
            with stops if then == "the worker stops" else contextlib.nullcontext():
                budget = budget_of(async_sessionmaker(engine, expire_on_commit=False))
                await run(sessions, Longer([says("first")], then=silent), budget=budget)
            row = await row_of(sessions)
            assert (row.steps, row.steps_missing) == (31, 0)
            assert len(await steps_of(sessions)) == 31
        finally:
            await relay.__aexit__()  # what hangs fails now
            await asyncio.sleep(0.2)
            await engine.dispose()


def test_the_time_a_stop_takes_fits_before_docker_kills_the_worker() -> None:
    grace = settings().worker_shutdown_grace_seconds
    assert grace + record.STOP_SECONDS + 3 * record.STOP_SAVE_SECONDS <= 40  # of the 60


async def test_a_step_nested_too_deeply_ends_nothing(sessions: Sessions) -> None:
    deep: Any = "x"
    for _ in range(1200):
        deep = {"a": deep}
    await run(sessions, Stub([{"kind": "tool_use", "input": deep}, says("after it")]))
    first, second = await steps_of(sessions)
    assert first["note"] == "left out: nested too deeply"
    assert second == says("after it")


async def test_a_session_that_does_nothing_new_writes_nothing(sessions: Sessions) -> None:
    await budget_of(sessions).reserve(source_key="nl_bwb", model="m", session_key="s-1")
    counting = Away(sessions, away=False)
    steps = StepLog(the(counting), "s-1", every=0.01)
    steps.add(says("one"))
    async with steps.saving():
        await asyncio.sleep(0.5)
    await steps.finish()
    assert (counting.asked, steps.saved) == (1, 1)


# --- what came of an attempt --------------------------------------------------------- #


def an_attempt(state: IncidentState, **values: Any) -> IncidentRecord:
    return IncidentRecord(
        key="20261214-abcdef",
        source_key="nl_bwb",
        state=state,
        run_id=1,
        last_run_id=1,
        reason="r",
        opened_at=NOW,
        updated_at=NOW,
        detail="why",
        **values,
    )


async def test_an_outcome_is_written_beside_its_own_session(sessions: Sessions) -> None:
    write = SessionOutcomes(sessions)
    await run(sessions, Stub([]), "s-1")
    await run(sessions, Stub([]), "s-2")
    pull = {"pr_number": 7, "pr_url": "https://example.org/7"}
    first = an_attempt(IncidentState.UNHEALED, **pull)
    await write(first, session_key="s-1", proposal=None, replay=None)
    second = an_attempt(IncidentState.FIX_PROPOSED, **pull)
    await write(second, session_key="s-2", proposal={"diff": "d\x00"}, replay={"total": 1})

    one, two = await row_of(sessions, "s-1"), await row_of(sessions, "s-2")
    assert (one.outcome, one.outcome_detail) == (IncidentState.UNHEALED, "why")
    assert (one.proposal, one.replay, one.pr_number) == (None, None, None)
    assert two.outcome is IncidentState.FIX_PROPOSED
    assert (two.proposal, two.replay) == ({"diff": "d\ufffd"}, {"total": 1})
    assert (two.pr_number, two.pr_url) == (7, "https://example.org/7")


FOUND: dict[str, Any] = {
    "report": {
        "summary": "The list moved.",
        "root_cause": "A new address\x1b[31m since 1 January.",
        "fields_affected": ["expression.title"],
        "evidence": [{"url": "https://x/list", "observation": "HTTP 404"}],
        "confidence": "low",
    }
}
"""What `report_findings` leaves: a report without a patch."""


# --- how long the texts stay --------------------------------------------------------- #


async def test_old_texts_go_and_the_row_stays_and_an_open_incident_keeps_its_copy(
    sessions: Sessions,
) -> None:
    copy: dict[str, Any] = {"proposal": {"diff": MARK}, "replay": {"total": 2}}
    old, new = NOW - timedelta(days=91), NOW - timedelta(days=89)
    times = {"opened_at": old, "updated_at": old}
    healed = {"state": IncidentState.HEALED, **times, **copy}
    ids = {
        "closed long ago": await an_incident(sessions, "k-000001", closed_at=old, **healed),
        "closed lately": await an_incident(sessions, "k-000002", closed_at=new, **healed),
        "only a report": await an_incident(
            sessions, "k-000004", closed_at=old, **healed | {"proposal": FOUND, "replay": None}
        ),
        "still open": await an_incident(
            sessions, "k-000003", state=IncidentState.UNHEALED, **times, **copy
        ),
    }
    for key, when in (("old", old), ("new", new)):
        budget = budget_of(sessions, lambda when=when: when)  # type: ignore[misc]
        await run(sessions, Stub([says(MARK)]), key, budget)
        done = an_attempt(IncidentState.UNHEALED)
        await SessionOutcomes(sessions)(done, session_key=key, **copy)

    done_ = await delete_old_texts(sessions, older_than=timedelta(days=90), now=NOW)

    assert (done_.sessions, done_.incidents) == (1, 2)
    row = await row_of(sessions, "old")
    assert (row.proposal, row.replay, row.texts_deleted_at) == (None, None, NOW)
    assert await steps_of(sessions, "old") == []
    assert (row.steps, row.spent_usd, row.input_tokens) == (1, Decimal("1.25"), 1000)
    assert row.outcome is IncidentState.UNHEALED
    assert (row.ended_detail, row.outcome_detail) == (None, None)  # they can quote the agent
    assert (await row_of(sessions, "new")).outcome_detail == "why"
    assert (await row_of(sessions, "new")).proposal == copy["proposal"]
    assert len(await steps_of(sessions, "new")) == 1
    async with sessions() as session:
        kept = {
            name: (await session.get_one(Incident, number)).proposal is not None
            for name, number in ids.items()
        }
    assert kept == {
        "closed long ago": False,
        "closed lately": True,
        "only a report": False,
        "still open": True,
    }
    again = await delete_old_texts(sessions, older_than=timedelta(days=90), now=NOW)
    assert (again.sessions, again.incidents) == (0, 0)


# --- the figures --------------------------------------------------------------------- #


@pytest.fixture
async def gate_socket() -> AsyncIterator[Path]:
    """The socket of a gate that only listens."""

    async def look(_: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.close()

    with tempfile.TemporaryDirectory(prefix="lawcgate") as folder:  # short, for its path
        async with await asyncio.start_unix_server(look, path=Path(folder, "gate.sock")):
            yield Path(folder, "gate.sock")


async def shown(
    sessions: Sessions, now: datetime = NOW, **changes: Any
) -> dict[tuple[str, tuple[str, ...]], float]:
    figures = SourceFigures(None, READ, READ_AT)
    await show_agent(sessions, settings(**changes), figures, lambda: now)
    return {
        (sample.name, tuple(sample.labels.values())): sample.value
        for family in figures.collect()
        for sample in family.samples
    }


async def test_the_months_figures_are_the_sum_that_the_cap_is_checked_against(
    sessions: Sessions,
) -> None:
    await run(sessions, Stub([]), "s-1")
    await run(sessions, Stub([], ended(SessionStatus.FAILED, None)), "s-2")  # the whole cap
    last_month = budget_of(sessions, lambda: NOW - timedelta(days=30))
    await run(sessions, Stub([], ended(spent="9")), "november", last_month)
    budget = budget_of(sessions)
    await budget.reserve(source_key="nl_op", model="m", session_key="runs")

    now = await shown(sessions)
    usd = {key[1][0]: value for key, value in now.items() if key[0] == "lawc_healer_month_usd"}
    assert usd == {"spent": 6.25, "held": 5, "left": 38.75, "cap": 50}
    assert Decimal(str(usd["spent"] + usd["held"])) == await budget.month_spend()
    async with sessions() as session:
        total = await session.scalar(
            select(func.sum(AgentSession.spent_usd)).where(AgentSession.month == month_start(NOW))
        )
        assert total == Decimal(str(usd["spent"]))
        assert (await month_money(session, date(2026, 11, 1))).total == 9
    assert now["lawc_healer_sessions", ("2026-12",)] == 3
    assert now["lawc_healer_spent_usd", ("2026-12",)] == 6.25
    assert now["lawc_healer_spent_usd", ("2026-11",)] == 9
    assert ("lawc_healer_spent_usd", ("2026-10",)) not in now
    assert now["lawc_healer_state", ("working",)] == 1

    # An hour later the running one counts as lost: from held to spent, the total the same.
    after = await shown(sessions, NOW + timedelta(hours=1, minutes=1))
    assert after["lawc_healer_month_usd", ("spent",)] == 11.25
    assert after["lawc_healer_month_usd", ("held",)] == 0
    assert after["lawc_healer_month_usd", ("left",)] == 38.75


async def test_the_state_is_one_word(sessions: Sessions, gate_socket: Path) -> None:
    def state(now: dict[Any, float]) -> list[str]:
        return [key[1][0] for key in now if key[0] == "lawc_healer_state"]

    assert state(await shown(sessions, healer_enabled=False)) == ["off"]
    assert state(await shown(sessions, healer_gate_socket=str(gate_socket))) == ["ready"]
    await run(sessions, Stub([], ended(spent="4")))
    tight = {"healer_monthly_cap_usd": Decimal(8)}
    assert state(await shown(sessions, NOW + timedelta(hours=2), **tight)) == ["spent"]


async def test_switched_on_without_a_gate_it_says_so_once_in_the_log_too(
    sessions: Sessions, gate_socket: Path, caplog: pytest.LogCaptureFixture
) -> None:
    name = ("lawc_healer_state", ("no gate",))
    with caplog.at_level(logging.INFO, logger="lawc.healer.metrics"):
        for _ in range(3):
            away = await shown(sessions, healer_gate_socket="/nonexistent/gate.sock")
            assert away[name] == 1
        assert name not in await shown(sessions, healer_gate_socket=str(gate_socket))
        # Switched off, nothing is missing.
        assert name not in await shown(
            sessions, healer_enabled=False, healer_gate_socket="/nonexistent/gate.sock"
        )
    assert [line.message for line in caplog.records] == [
        "the agent gate does not answer: no repair session can start",
        "the agent gate answers again",
    ]


async def test_a_month_without_a_session_has_no_amount(sessions: Sessions) -> None:
    october = budget_of(sessions, lambda: NOW - timedelta(days=60))
    await run(sessions, Stub([], ended(spent="9")), "october", october)
    await budget_of(sessions).reserve(source_key="nl_op", model="m", session_key="runs")
    now = await shown(sessions)
    months = {k[1][0]: v for k, v in now.items() if k[0] == "lawc_healer_sessions"}
    assert months == {"2026-10": 1, "2026-11": 0, "2026-12": 1}
    spent = {k[1][0]: v for k, v in now.items() if k[0] == "lawc_healer_spent_usd"}
    assert spent == {"2026-10": 9}  # and none for December: its session still runs


async def test_the_moment_that_half_is_spent_stays_where_it_is(sessions: Sessions) -> None:
    """The alert goes by it, so a restart must not move it and a new month must end it."""
    name = ("lawc_healer_half_spent_timestamp_seconds", ())
    for nth in range(7):  # $4 each: half of $50 is passed at the seventh
        assert name not in await shown(sessions, NOW + timedelta(days=nth))
        budget = budget_of(sessions, lambda nth=nth: NOW + timedelta(days=nth))  # type: ignore[misc]
        await run(sessions, Stub([], ended(spent="4")), f"s-{nth}", budget)
    crossed = (NOW + timedelta(days=6)).timestamp()
    for later in (timedelta(days=6), timedelta(days=9)):
        assert (await shown(sessions, NOW + later))[name] == crossed
    more = budget_of(sessions, lambda: NOW + timedelta(days=9))
    await run(sessions, Stub([], ended(spent="4")), "more", more)
    assert (await shown(sessions, NOW + timedelta(days=9)))[name] == crossed
    assert name not in await shown(sessions, datetime(2027, 1, 1, tzinfo=UTC))


async def test_the_agent_is_working_while_its_patch_is_checked(sessions: Sessions) -> None:
    started: dict[str, Any] = {"investigating_since": NOW, "attempts": 1}
    await an_incident(sessions, state=IncidentState.INVESTIGATING, **started)
    await run(sessions, Stub([]))  # the session is over, the heal job is not
    assert ("lawc_healer_state", ("working",)) in await shown(sessions)


async def test_without_a_session_nothing_is_shown_as_a_zero_that_was_measured(
    sessions: Sessions,
) -> None:
    now = await shown(sessions, healer_enabled=False)
    names = {name for name, _ in now}
    assert "lawc_healer_spent_usd" not in names
    assert "lawc_healer_recent" not in names
    assert "lawc_healer_sessions" not in names
    assert now["lawc_healer_month_usd", ("spent",)] == 0  # the panel says it in words


async def test_the_last_ten_sessions_with_what_came_of_each(sessions: Sessions) -> None:
    await an_incident(sessions)
    write = SessionOutcomes(sessions)
    ends: list[tuple[str, SessionResult, IncidentState | None]] = [
        ("fix proposed", ended(), IncidentState.FIX_PROPOSED),
        ("part of a fix", ended(), IncidentState.PARTLY_HEALED),
        ("no fix", ended(), IncidentState.UNHEALED),
        ("out of time", ended(SessionStatus.TIMEOUT), IncidentState.UNHEALED),
        ("failed", ended(SessionStatus.FAILED), IncidentState.UNHEALED),
        ("no outcome", ended(), None),  # its patch is being checked, or that was cut off
        ("report, no fix", ended(SessionStatus.TIMEOUT), IncidentState.UNHEALED),
    ]
    for word, end, outcome in ends:
        key = word.replace(" ", "-").replace(",", "")
        await run(sessions, Stub([says("a")], end), key, incident_key="20261214-abcdef", attempt=1)
        if outcome is not None:
            pull = {"pr_number": 7, "pr_url": "u"}
            done = an_attempt(outcome, **pull)
            report = FOUND if word == "report, no fix" else None
            await write(done, session_key=key, proposal=report, replay=None)

    now = await shown(sessions, NOW + timedelta(minutes=10))
    figure = {key[1]: value for key, value in now.items() if key[0] == "lawc_healer_recent"}
    got = [figure[f"{nth:02}", "outcome"] for nth in range(1, 8)]
    assert got == [OUTCOME_CODES[word] for word, _, _ in reversed(ends)]
    assert figure["07", "pull_request"] == 7
    assert ("05", "pull_request") not in figure
    assert figure["07", "tokens"] == 6500
    assert figure["07", "spent_usd"] == 1.25
    assert (figure["07", "steps"], figure["07", "attempt"]) == (1, 1)
    sources = {key[1][1:] for key in now if key[0] == "lawc_healer_recent_id"}
    assert sources == {("nl_bwb", "20261214-abcdef")}

    late = await shown(sessions, NOW + timedelta(hours=2))
    assert late["lawc_healer_recent", ("02", "outcome")] == OUTCOME_CODES["no outcome"]
    assert late["lawc_healer_recent", ("02", "spent_usd")] == 1.25
    for n in range(6):
        await run(sessions, Stub([]), f"more-{n}")
    assert len([key for key in await shown(sessions) if key[0] == "lawc_healer_recent_id"]) == 10


async def test_no_figure_holds_a_text_of_a_session(sessions: Sessions) -> None:
    """A label with a text in it would make a new series each time."""
    await run(sessions, Stub([says(MARK)], ended(detail=MARK)))
    done = an_attempt(IncidentState.UNHEALED)
    write = SessionOutcomes(sessions)
    await write(done, session_key="s-1", proposal={"diff": MARK}, replay={"total": MARK})
    assert MARK not in str(await shown(sessions))


# --- `lawc agent` ---------------------------------------------------------------------- #


@pytest.fixture
def ask(
    fresh_database_url: str, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> Callable[..., Any]:
    monkeypatch.setattr(agent_cli, "_now", lambda: NOW + timedelta(minutes=30))

    async def ask(*words: str, url: str = fresh_database_url) -> tuple[int, str]:
        parser = argparse.ArgumentParser()
        agent_cli.add_parser(parser.add_subparsers())
        errors: list[str] = []
        code = await run_agent(
            parser.parse_args(["agent", *words]), settings(database_url=url), errors.append
        )
        return code, capsys.readouterr().out + "\n".join(errors)

    return ask


async def test_a_person_reads_back_one_session(sessions: Sessions, ask: Callable[..., Any]) -> None:
    await an_incident(sessions)
    steps = [
        {"kind": "init", "model": "claude-opus-5-5"},
        says("First line.\nSecond \x1b[31mline."),
        {"kind": "tool_use", "name": "mcp__lawc__fetch_page", "input": {"url": "https://x/y"}},
        {"kind": "tool_result", "content": "z" * 500},
        {"kind": "tool_result", "is_error": True, "content": "refused"},
        {"kind": "tool_use", "name": "Edit", "input": {"file_path": "/a", "old_string": "b"}},
        {"kind": "result", "subtype": "success", "num_turns": 9},
        {"kind": ["odd"]},
    ]
    await run(sessions, Stub(steps), incident_key="20261214-abcdef", attempt=1)
    done = an_attempt(IncidentState.FIX_PROPOSED, pr_number=7, pr_url="https://example.org/pull/7")
    fixtures = [{"fixture": "a", "ok": True}, {"fixture": "b", "ok": False, "detail": "title"}]
    replay = {"passed": 1, "total": 2, "fixtures": fixtures}
    write = SessionOutcomes(sessions)
    await write(done, session_key="s-1", proposal={"diff": "+new line"}, replay=replay)

    code, out = await ask("show", "1")
    assert code == 0
    for line in (
        "Session 1: nl_bwb, incident 20261214-abcdef, attempt 1",
        "  Outcome  fix proposed: why",
        "  PR       https://example.org/pull/7",
        "  Cost     $1.25 ($1.25 of $50.00 this month)",
        "  Model    claude-opus-5-5, 3 calls, 6,500 tokens",
        "  Steps    8, texts kept until 14 Mar 2027",
        "starts        claude-opus-5-5",
        "says          First line. Second \ufffd[31mline.",
        "fetch_page    https://x/y",
        f"answer        {'z' * 160} ... (500 characters)",
        "error         refused",
        'Edit          {"file_path": "/a", "old_string": "b"}',
        "ends          success, 9 turns",
        'unknown       {"kind": ["odd"]}',
    ):
        assert line in out, line
    assert "+new line" not in out

    _, full = await ask("show", "1", "--full", "--patch")
    assert "z" * 500 in full
    assert "\n      Second \ufffd[31mline.\n" in full
    assert "+new line" in full
    assert "Replay: 1 of 2 fixtures pass\n  a: ok\n  b: FAIL title" in full

    code, listed = await ask("list")
    assert code == 0
    assert listed.splitlines()[0] == "$1.25 of $50.00 this month"
    assert listed.splitlines()[-1].split()[-3:] == ["min", "$1.25", "#7"]

    async with sessions() as session, session.begin():
        await session.execute(update(AgentSession).values(texts_deleted_at=NOW, proposal=None))
    _, gone = await ask("show", "1", "--patch")
    assert "texts deleted on 14 Dec 2026" in gone
    assert "deleted for their age" in gone


async def test_the_report_comes_before_the_steps_with_and_without_a_patch(
    sessions: Sessions, ask: Callable[..., Any]
) -> None:
    write, done = SessionOutcomes(sessions), an_attempt(IncidentState.UNHEALED)
    for number, given in enumerate((FOUND, FOUND | {"diff": "+new line"}, {"report": "odd"}), 1):
        await run(sessions, Stub([says("a step")]), f"s-{number}")
        await write(done, session_key=f"s-{number}", proposal=given, replay=None)

    _, out = await ask("show", "1", "--patch")
    assert "  Outcome  report, no fix: why" in out
    report, steps = out.split("a step")
    for line in (
        "Report of the agent (its own words, not checked)",
        "  Summary     The list moved.",
        "  Root cause  A new address\ufffd[31m since 1 January.",
        "  Fields      expression.title",
        "  Confidence  low",
        "  Seen        https://x/list: HTTP 404",
    ):
        assert line in report, line
    assert "No patch." in steps
    _, with_patch = await ask("show", "2")
    assert "  Outcome  no fix: why" in with_patch
    assert "  Summary     The list moved." in with_patch
    code, odd = await ask("show", "3")
    assert (code, "Report" in odd) == (0, False)
    _, listed = await ask("list")
    assert [("report, no fix" in line) for line in listed.splitlines()[2:]] == [True, False, True]


async def test_a_session_that_did_not_end_well_says_what_is_not_known(
    sessions: Sessions, ask: Callable[..., Any]
) -> None:
    assert await ask("list") == (0, "$0.00 of $50.00 this month\nNo session yet.\n")
    assert await ask("show", "4") == (
        2,
        "there is no session 4; `lawc agent list` shows them",
    )
    budget = budget_of(sessions)
    await run(sessions, Stub([], ended(SessionStatus.FAILED, None)), "s-1", budget)
    held = await budget.reserve(source_key="nl_op", model="m", session_key="s-2")
    _, out = await ask("show", "1", "--patch")
    assert "$5.00, the whole cap: unknown" in out
    assert "use not known" in out
    assert "attempt unknown" in out
    assert "No patch." in out
    _, out = await ask("show", "2")
    assert "up to $5.00" in out
    assert "held by a running session" in out
    await budget.settle(held, spent_usd=Decimal(41), failed=False)
    with pytest.raises(BudgetExhaustedError):
        await budget.reserve(source_key="nl_op", model="m", session_key="s-3")
    _, out = await ask("list", "--last", "1")
    assert out.splitlines()[-1].split()[-4:] == ["refused", "-", "nothing", "-"]


async def test_without_a_database_the_command_says_so(ask: Callable[..., Any]) -> None:
    code, out = await ask("list", url="postgresql://nobody:x@127.0.0.1:1/none")
    assert (code, out) == (1, "no answer from the database (OperationalError)")


def test_text_cannot_steer_the_terminal() -> None:
    assert plain("a\x1b]0;t\x07b\u202ec\r\n\td\x9b") == "a\ufffd]0;t\ufffdb\ufffdc\ufffd\n\td\ufffd"
