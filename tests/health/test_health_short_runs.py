"""W77: a run that got too little is published, and the next run reads its days again.

A run reads `overlap_hours` that the run before read too, so the documents which that run
listed there must come back. When 20 or more are due and under 80% come back, or when a run
finds nothing at all, the run is `short`: `discovery_start` leaves it out. The runs here go
through the whole pipeline with the real health rules.
"""

from collections.abc import Awaitable, Callable, Iterable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import select, update

from lawc.collectors.registry import RegisteredSource
from lawc.db.models import Run, RunKind, RunVerdict
from lawc.health import HealthEvaluator
from lawc.pipeline import release_run
from lawc.pipeline.service import run_pipeline
from lawc.runs.service import RunEnvironment, discovery_start

if TYPE_CHECKING:
    from tests.runs.conftest import ToyApi

OVERLAP = timedelta(hours=48)  # the toy source's
Collect = Callable[..., Awaitable[Run]]


def names(count: int, start: int = 0) -> list[str]:
    return [f"W{number}" for number in range(start, start + count)]


@pytest.fixture
def collect(run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi") -> Collect:
    """One run in which the source lists `documents`, each changed an hour ago unless `old`.
    The run then started `days` ago."""

    async def go(
        documents: Iterable[str],
        *,
        days: float = 0,
        old: Iterable[str] = (),
        text: str = "Tekst.",
        **arguments: Any,
    ) -> Run:
        now, old = datetime.now(UTC), set(old)
        toy_api.items.clear()
        for name in documents:
            changed = now - (timedelta(days=9) if name in old else timedelta(hours=1))
            body = toy_api.document(name, text=text)
            toy_api.add(name, body, version=name, modified=changed.isoformat())
        arguments = {"kind": RunKind.SCHEDULED, "verdicts": HealthEvaluator(), **arguments}
        outcome = await run_pipeline(run_env, toy, **arguments)
        async with run_env.session_factory.begin() as session:
            begun = now - timedelta(days=days)
            await session.execute(
                update(Run)
                .where(Run.id == outcome.run.run_id)
                .values(started_at=begun, finished_at=begun + timedelta(minutes=5))
            )
        async with run_env.session_factory() as session:
            return (await session.scalars(select(Run).where(Run.id == outcome.run.run_id))).one()

    return go


async def start(env: RunEnvironment, source: RegisteredSource) -> datetime:
    return await discovery_start(env.session_factory, source, published=True)


@pytest.mark.parametrize(("back", "short"), [(15, True), (16, False), (20, False)])
async def test_a_run_that_misses_known_documents_is_published_and_does_not_move_the_start(
    run_env: RunEnvironment, toy: RegisteredSource, collect: Collect, back: int, short: bool
) -> None:
    first = await collect(names(20), days=1)
    second = await collect([*names(back), "NEW"])

    assert second.verdict is RunVerdict.PUBLISHABLE  # what it did find is good
    mark = second.stats.get("short")
    assert (mark is not None) == short
    begun = first.started_at if short else second.started_at
    assert await start(run_env, toy) == begun - OVERLAP
    if mark is not None:
        assert (mark["why"], mark["due"], mark["back"]) == ("missing", 20, 15)
        assert mark["missing"] == sorted(names(5, start=15))
        assert "5 of 20 documents" in (second.verdict_reason or "")


async def test_few_known_documents_prove_nothing(
    run_env: RunEnvironment, toy: RegisteredSource, collect: Collect
) -> None:
    await collect(names(19), days=1)
    second = await collect(["NEW"])
    assert "short" not in second.stats
    assert await start(run_env, toy) == second.started_at - OVERLAP


async def test_a_document_that_changed_before_the_overlap_is_not_due(collect: Collect) -> None:
    await collect(names(40), days=1, old=names(30))
    assert "short" not in (await collect(["NEW"])).stats


async def test_a_document_that_fails_or_is_withdrawn_has_come_back(
    collect: Collect, toy_api: "ToyApi"
) -> None:
    """The source named it: the list was whole, whatever became of the download."""
    await collect(names(20), days=1)
    toy_api.statuses["W0"] = 404
    second = await collect(names(16))
    assert second.failed_count == 1
    assert "short" not in second.stats


async def test_the_documents_of_a_short_run_are_due_too(
    run_env: RunEnvironment, toy: RegisteredSource, collect: Collect
) -> None:
    """Two lists that each lack another part: the second is not whole because the first was
    worse."""
    first = await collect(names(20), days=2)
    await collect(names(10) + names(20, start=50), days=1)
    third = await collect(names(20) + names(8, start=50))
    assert third.stats["short"]["due"] == 40
    assert third.stats["short"]["back"] == 28
    assert await start(run_env, toy) == first.started_at - OVERLAP


@pytest.mark.parametrize(("known", "why"), [(3, "empty"), (20, "missing")])
@pytest.mark.parametrize("days", [1, 40])
async def test_an_empty_run_never_moves_the_start(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    collect: Collect,
    days: int,
    known: int,
    why: str,
) -> None:
    """After a week of silence too: moving on would hide what was missed. An empty weekend is
    ordinary; a run that finds nothing where 20 documents were due is not."""
    first = await collect(names(known), days=days)
    empty = await collect([])
    assert empty.verdict is RunVerdict.PUBLISHABLE
    assert empty.stats["short"]["why"] == why
    assert await start(run_env, toy) == first.started_at - OVERLAP


async def test_after_seven_days_a_run_that_read_documents_moves_the_start(
    run_env: RunEnvironment, toy: RegisteredSource, collect: Collect
) -> None:
    await collect(names(20), days=7.1)
    last = await collect(names(10))
    assert "short" not in last.stats
    moved = last.stats["start_moved"]
    assert (moved["days"], moved["count"]) == (7, 10)
    assert moved["missing"] == sorted(names(10, start=10))
    assert await start(run_env, toy) == last.started_at - OVERLAP


async def test_a_run_on_another_route_is_not_compared(collect: Collect) -> None:
    """It reads less by design, and never moves the start."""
    await collect(names(20), days=1)
    assert "short" not in (await collect(["NEW"], route="all")).stats


async def test_a_hand_run_with_a_later_start_is_not_compared(collect: Collect) -> None:
    await collect(names(20), days=1)
    since = datetime.now(UTC) - timedelta(hours=2)
    assert "short" not in (await collect(["NEW"], kind=RunKind.MANUAL, since=since)).stats


async def test_a_backfill_is_neither_short_nor_a_measure(collect: Collect) -> None:
    window = (datetime.now(UTC).date(),) * 2
    backfill = await collect([], days=2, kind=RunKind.BACKFILL, window=window, route="all")
    assert "short" not in backfill.stats
    assert "listed" not in backfill.stats


async def test_a_held_run_keeps_its_mark_when_it_is_released(
    run_env: RunEnvironment, toy: RegisteredSource, collect: Collect
) -> None:
    first = await collect(names(20), days=1)
    held = await collect(names(12), text="Nieuwe tekst.")
    assert held.verdict is RunVerdict.HELD
    await release_run(run_env.session_factory, held.id)
    async with run_env.session_factory() as session:
        released = await session.get_one(Run, held.id)
    assert released.verdict is RunVerdict.PUBLISHABLE
    assert released.stats["short"]["back"] == 12
    assert await start(run_env, toy) == first.started_at - OVERLAP
