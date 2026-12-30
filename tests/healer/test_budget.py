"""The agent's budget: reservations in Postgres, the monthly cap and its alert gauge.

Postgres follows the stack convention (plan §10): W3's fixtures from `tests/db/conftest.py`,
loaded by path as `tests/health` does, give each test a private migrated database; they
skip when Postgres is down and fail instead under `LAWC_REQUIRE_STACK=1`. The gauge lives
on a `CollectorRegistry` per test. No test starts a container: the sandbox here has a
Docker client that fails the test if it is ever called.
"""

import asyncio
import contextlib
import importlib.util
import tempfile
from collections.abc import AsyncIterator, Callable, Iterator, Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from prometheus_client import CollectorRegistry
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from lawc.config import Settings
from lawc.db.models.healer import AgentSession, AgentSessionStatus
from lawc.healer import wire
from lawc.healer.budget import (
    AgentBudget,
    BudgetExhaustedError,
    HealerMetrics,
    month_start,
)
from lawc.healer.sandbox import (
    AgentDisabledError,
    GateRefusedError,
    Sandbox,
    SandboxConfig,
    SessionRequest,
    run_budgeted_session,
)
from lawc.healer.tools import ToolReply

TESTS = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 14, 9, 0, tzinfo=UTC)


def _load_db_conftest() -> ModuleType:
    path = TESTS / "db" / "conftest.py"
    spec = importlib.util.spec_from_file_location("lawc_tests_healer_db_fixtures", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_db = _load_db_conftest()
postgres_available = _db.postgres_available
template_database = _db.template_database
fresh_database_url = _db.fresh_database_url


class Clock:
    def __init__(self, now: datetime = NOW) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
async def sessions(
    fresh_database_url: str,
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(fresh_database_url, poolclass=NullPool)
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


@pytest.fixture
def metrics() -> HealerMetrics:
    return HealerMetrics(CollectorRegistry())


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def make_budget(
    sessions: async_sessionmaker[AsyncSession], metrics: HealerMetrics, clock: Clock
) -> Callable[..., AgentBudget]:
    def make(monthly: str = "10", session: str = "4", **kwargs: Any) -> AgentBudget:
        return AgentBudget(
            sessions,
            monthly_cap_usd=Decimal(monthly),
            session_cap_usd=Decimal(session),
            metrics=metrics,
            clock=clock,
            **kwargs,
        )

    return make


def gauge(metrics: HealerMetrics) -> float:
    value = metrics.registry.get_sample_value("lawc_healer_agent_budget_exhausted")
    assert value is not None
    return value


async def rows(sessions: async_sessionmaker[AsyncSession]) -> Sequence[AgentSession]:
    async with sessions() as session:
        return (await session.scalars(select(AgentSession).order_by(AgentSession.id))).all()


class Asked:
    """A gate's socket that says no and keeps what it was asked."""

    def __init__(self, socket: Path) -> None:
        self.socket, self.asked = socket, 0

    async def __aenter__(self) -> "Asked":
        self.server = await asyncio.start_unix_server(self._no, path=self.socket)
        return self

    async def _no(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.asked += 1
        await wire.receive(reader)
        await wire.send_json(writer, wire.EVENT, {"event": "refused", "why": "the test says no"})
        writer.close()

    async def __aexit__(self, *_: object) -> None:
        self.server.close()


@pytest.fixture
def gate_socket() -> Iterator[Path]:
    with tempfile.TemporaryDirectory(prefix="lawcgate") as folder:  # short, for its path
        yield Path(folder, "gate.sock")


class NoTools:
    async def handle(self, tool: str, payload: object) -> ToolReply:
        raise AssertionError("no tool may be called")


def enabled_settings(gate_socket: Path, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "healer_enabled": True,
        "healer_gate_socket": str(gate_socket),
        "healer_monthly_cap_usd": Decimal(10),
        "healer_session_cap_usd": Decimal(4),
        **overrides,
    }
    return Settings(_env_file=None, **values)


def request(tmp_path: Path) -> SessionRequest:
    bundle = tmp_path / "bundle"
    (bundle / "repo").mkdir(parents=True)
    return SessionRequest(source_key="toy_source", bundle_dir=bundle, prompt="Fix it.")


# --- the acceptance criterion ---------------------------------------------------- #


async def test_a_session_past_the_monthly_cap_does_not_start(
    make_budget: Callable[..., AgentBudget],
    sessions: async_sessionmaker[AsyncSession],
    metrics: HealerMetrics,
    gate_socket: Path,
    tmp_path: Path,
) -> None:
    settings = enabled_settings(gate_socket)
    budget = make_budget()  # $10 a month, $4 a session
    # This month: one session settled at $5, one still running with its $4 reserved.
    settled = await budget.reserve(source_key="toy_source", model="claude-opus-5-5")
    await budget.settle(settled, spent_usd=Decimal("5"), failed=False)
    await budget.reserve(source_key="nl_bwb", model="claude-opus-5-5")
    assert gauge(metrics) == 0  # $5 settled + one more $4 session still fits in $10
    sandbox = Sandbox(SandboxConfig.from_settings(settings))

    # $5 + $4 reserved + $4 for this one = $13 > $10: refused before the gate is asked.
    async with Asked(gate_socket) as gate:
        with pytest.raises(BudgetExhaustedError) as refused:
            await run_budgeted_session(
                request(tmp_path), NoTools(), settings=settings, budget=budget, sandbox=sandbox
            )

    assert gate.asked == 0
    assert gauge(metrics) == 1
    assert refused.value.month_spend_usd == Decimal(9)
    assert refused.value.monthly_cap_usd == Decimal(10)
    recorded = await rows(sessions)
    assert [row.status for row in recorded] == [
        AgentSessionStatus.FINISHED,
        AgentSessionStatus.RUNNING,
        AgentSessionStatus.REFUSED,
    ]
    refusal = recorded[-1]
    assert refusal.source_key == "toy_source"
    assert refusal.reserved_usd == 0
    assert refusal.refusal_reason is not None
    assert "monthly cap" in refusal.refusal_reason


async def test_the_kill_switch_stops_a_session_before_the_budget(
    make_budget: Callable[..., AgentBudget],
    sessions: async_sessionmaker[AsyncSession],
    gate_socket: Path,
    tmp_path: Path,
) -> None:
    settings = enabled_settings(gate_socket, healer_enabled=False)
    sandbox = Sandbox(SandboxConfig.from_settings(settings))
    async with Asked(gate_socket) as gate:
        with pytest.raises(AgentDisabledError, match="LAWC_HEALER_ENABLED"):
            await run_budgeted_session(
                request(tmp_path),
                NoTools(),
                settings=settings,
                budget=make_budget(),
                sandbox=sandbox,
            )
    assert gate.asked == 0
    assert list(await rows(sessions)) == []


@pytest.mark.parametrize("there", [True, False], ids=["it says no", "it is not there"])
async def test_a_session_that_the_gate_does_not_start_costs_nothing(
    make_budget: Callable[..., AgentBudget],
    sessions: async_sessionmaker[AsyncSession],
    gate_socket: Path,
    tmp_path: Path,
    there: bool,
) -> None:
    settings = enabled_settings(gate_socket)
    sandbox = Sandbox(SandboxConfig.from_settings(settings))
    async with contextlib.AsyncExitStack() as stack:
        if there:
            await stack.enter_async_context(Asked(gate_socket))
        with pytest.raises(GateRefusedError, match="says no" if there else "does not answer"):
            await run_budgeted_session(
                request(tmp_path),
                NoTools(),
                settings=settings,
                budget=make_budget(),
                sandbox=sandbox,
            )
    (row,) = await rows(sessions)
    assert row.status is AgentSessionStatus.FAILED
    assert (row.spent_usd, row.spent_is_cap) == (Decimal(0), False)
    assert row.ended_detail is not None and "agent gate" in row.ended_detail


# --- reservations and settlement ------------------------------------------------- #


async def test_a_reservation_holds_the_session_cap_until_it_is_settled(
    make_budget: Callable[..., AgentBudget],
    sessions: async_sessionmaker[AsyncSession],
    metrics: HealerMetrics,
    clock: Clock,
) -> None:
    budget = make_budget()
    reservation = await budget.reserve(
        source_key="toy_source", model="claude-opus-5-5", session_key="s-1"
    )

    assert reservation.session_key == "s-1"
    assert reservation.month == date(2026, 12, 1)
    assert reservation.reserved_usd == Decimal(4)
    assert await budget.month_spend() == Decimal(4)
    [row] = await rows(sessions)
    assert row.status is AgentSessionStatus.RUNNING
    assert row.started_at == NOW
    assert row.finished_at is None
    assert (row.monthly_cap_usd, row.session_cap_usd) == (Decimal(10), Decimal(4))
    assert row.model == "claude-opus-5-5"

    clock.now = NOW + timedelta(minutes=12)
    assert await budget.settle(reservation, spent_usd=Decimal("0.731250"), failed=False)

    [row] = await rows(sessions)
    assert row.status is AgentSessionStatus.FINISHED
    assert row.spent_usd == Decimal("0.731250")
    assert row.finished_at == NOW + timedelta(minutes=12)
    assert await budget.month_spend() == Decimal("0.731250")
    assert gauge(metrics) == 0


async def test_a_failed_session_is_settled_as_failed(
    make_budget: Callable[..., AgentBudget], sessions: async_sessionmaker[AsyncSession]
) -> None:
    budget = make_budget()
    reservation = await budget.reserve(source_key="toy_source", model="claude-opus-5-5")
    await budget.settle(reservation, spent_usd=Decimal(4), failed=True)
    [row] = await rows(sessions)
    assert row.status is AgentSessionStatus.FAILED
    assert row.spent_usd == Decimal(4)
    # A second settlement of the same reservation changes nothing.
    assert not await budget.settle(reservation, spent_usd=Decimal(0), failed=False)
    [row] = await rows(sessions)
    assert row.status is AgentSessionStatus.FAILED


async def test_spend_past_the_point_of_one_more_session_raises_the_gauge(
    make_budget: Callable[..., AgentBudget], metrics: HealerMetrics
) -> None:
    budget = make_budget()
    first = await budget.reserve(source_key="toy_source", model="claude-opus-5-5")
    await budget.settle(first, spent_usd=Decimal("6.5"), failed=False)
    # $6.50 + a $4 session > $10: no further session can start.
    assert gauge(metrics) == 1
    assert await budget.refresh() is True
    with pytest.raises(BudgetExhaustedError):
        await budget.reserve(source_key="toy_source", model="claude-opus-5-5")


async def test_a_session_refused_for_held_money_keeps_the_gauge_up_until_the_money_is_free(
    make_budget: Callable[..., AgentBudget], metrics: HealerMetrics, clock: Clock
) -> None:
    budget = make_budget(monthly="10", session="4")
    first = await budget.reserve(source_key="nl_bwb", model="m")
    await budget.settle(first, spent_usd=Decimal(3), failed=False)
    running = await budget.reserve(source_key="nl_bwb", model="m")
    # 3 spent and 4 held: another would not fit, but none was refused, and 4 may come back.
    assert not await budget.refresh()
    assert gauge(metrics) == 0
    clock.now += timedelta(minutes=1)
    with pytest.raises(BudgetExhaustedError):
        await budget.reserve(source_key="nl_op", model="m")
    assert await budget.refresh()  # as the worker does every 30 seconds
    assert gauge(metrics) == 1
    await budget.settle(running, spent_usd=Decimal(1), failed=False)
    assert not await budget.refresh()
    assert gauge(metrics) == 0


async def test_a_new_month_starts_from_nothing(
    make_budget: Callable[..., AgentBudget], metrics: HealerMetrics, clock: Clock
) -> None:
    budget = make_budget()
    first = await budget.reserve(source_key="toy_source", model="claude-opus-5-5")
    await budget.settle(first, spent_usd=Decimal(8), failed=False)
    assert gauge(metrics) == 1

    clock.now = datetime(2027, 1, 1, 0, 0, 1, tzinfo=UTC)
    assert await budget.refresh() is False
    assert gauge(metrics) == 0
    reservation = await budget.reserve(source_key="toy_source", model="claude-opus-5-5")
    assert reservation.month == date(2027, 1, 1)
    assert await budget.month_spend(date(2026, 12, 1)) == Decimal(8)


async def test_a_session_left_running_is_charged_in_full_once_stale(
    make_budget: Callable[..., AgentBudget],
    sessions: async_sessionmaker[AsyncSession],
    clock: Clock,
) -> None:
    budget = make_budget(stale_after=timedelta(hours=1))
    await budget.reserve(source_key="toy_source", model="claude-opus-5-5", session_key="lost")

    clock.now = NOW + timedelta(minutes=59)
    await budget.reserve(source_key="toy_source", model="claude-opus-5-5", session_key="b")
    assert {row.session_key: row.status for row in await rows(sessions)}["lost"] == (
        AgentSessionStatus.RUNNING
    )

    clock.now = NOW + timedelta(hours=2)
    await budget.refresh()
    by_key = {row.session_key: row for row in await rows(sessions)}
    assert by_key["lost"].status is AgentSessionStatus.FAILED
    assert by_key["lost"].spent_usd == Decimal(4)
    assert by_key["lost"].finished_at == NOW + timedelta(hours=2)
    # "b" started at 59 minutes, so at two hours it is stale too.
    assert by_key["b"].status is AgentSessionStatus.FAILED


async def test_concurrent_reservations_admit_only_what_fits(
    make_budget: Callable[..., AgentBudget],
    sessions: async_sessionmaker[AsyncSession],
    metrics: HealerMetrics,
) -> None:
    budget = make_budget(monthly="10", session="3")

    async def reserve(n: int) -> bool:
        try:
            await budget.reserve(source_key="toy_source", model="m", session_key=f"c-{n}")
        except BudgetExhaustedError:
            return False
        return True

    admitted = await asyncio.gather(*(reserve(n) for n in range(10)))

    assert sum(admitted) == 3  # 3 x $3 = $9; a fourth would make $12
    statuses = [row.status for row in await rows(sessions)]
    assert statuses.count(AgentSessionStatus.RUNNING) == 3
    assert statuses.count(AgentSessionStatus.REFUSED) == 7
    assert gauge(metrics) == 1


async def test_month_start_is_the_first_of_the_utc_month() -> None:
    assert month_start(datetime(2026, 12, 31, 23, 59, tzinfo=UTC)) == date(2026, 12, 1)
    # 00:30 in Amsterdam on 1 January is still December in UTC.
    amsterdam = datetime(2027, 1, 1, 0, 30, tzinfo=UTC) - timedelta(hours=1)
    assert month_start(amsterdam) == date(2026, 12, 1)


async def test_the_table_refuses_inconsistent_rows(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    def row(**changes: Any) -> AgentSession:
        values: dict[str, Any] = {
            "session_key": "k",
            "source_key": "toy_source",
            "model": "claude-opus-5-5",
            "status": AgentSessionStatus.REFUSED,
            "month": date(2026, 12, 1),
            "started_at": NOW,
            "finished_at": NOW,
            "monthly_cap_usd": Decimal(10),
            "session_cap_usd": Decimal(4),
            "reserved_usd": Decimal(0),
            "refusal_reason": "over the monthly cap",
            **changes,
        }
        return AgentSession(**values)

    bad = [
        row(reserved_usd=Decimal(4)),  # a refusal reserves nothing
        row(refusal_reason=None),  # a refusal says why
        row(month=date(2026, 12, 14)),  # months start on the 1st
        row(status=AgentSessionStatus.FINISHED, refusal_reason=None),  # settled needs a spend
        row(status=AgentSessionStatus.RUNNING, refusal_reason=None),  # running is unfinished
        row(finished_at=NOW - timedelta(seconds=1)),
        row(source_key=""),
        row(monthly_cap_usd=Decimal(0)),
    ]
    for candidate in bad:
        async with sessions() as session:
            session.add(candidate)
            with pytest.raises(IntegrityError):
                await session.commit()
    async with sessions() as session:
        session.add(row())
        await session.commit()


# --- settings ---------------------------------------------------------------------- #


def test_the_session_cap_cannot_exceed_the_monthly_cap() -> None:
    with pytest.raises(ValidationError, match="must not exceed"):
        Settings(
            _env_file=None,
            healer_monthly_cap_usd=Decimal(5),
            healer_session_cap_usd=Decimal(6),
        )


def test_the_agent_is_off_by_default_with_adr_0010_s_cap() -> None:
    settings = Settings(_env_file=None)
    assert settings.healer_enabled is False
    assert settings.healer_monthly_cap_usd == Decimal(50)
    assert settings.healer_api_key_file == ""


def test_the_budget_takes_its_caps_from_the_settings(
    sessions: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    settings = enabled_settings(tmp_path, healer_session_timeout_seconds=600)
    budget = AgentBudget.from_settings(
        settings, sessions, metrics=HealerMetrics(CollectorRegistry())
    )
    assert budget.monthly_cap_usd == Decimal(10)
    assert budget.session_cap_usd == Decimal(4)
    assert budget.stale_after == timedelta(seconds=1200)
