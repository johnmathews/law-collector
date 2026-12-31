"""W77: a run that got too little is published, and the next run reads its days again.

A run reads `overlap_hours` that the run before read too, so the documents which that run
listed there must come back. When 20 or more are due and under 80% come back, or when a run
finds nothing at all, the run is `short`: `discovery_start` leaves it out. The runs here go
through the whole pipeline with the real health rules.
"""

from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from datetime import UTC, datetime, time, timedelta
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select, update

from lawc.collectors.base import DocRef
from lawc.collectors.registry import RegisteredSource
from lawc.db.models import Run, RunKind, RunStatus, RunVerdict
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
    The run then started `days` ago, or at `begun`."""

    async def go(
        documents: Iterable[str],
        *,
        days: float = 0,
        begun: datetime | None = None,
        old: Iterable[str] = (),
        old_days: int = 9,
        text: str = "Tekst.",
        **arguments: Any,
    ) -> Run:
        now, old = datetime.now(UTC), set(old)
        toy_api.items.clear()
        for name in documents:
            changed = now - (timedelta(days=old_days) if name in old else timedelta(hours=1))
            body = toy_api.document(name, text=text)
            toy_api.add(name, body, version=name, modified=changed.isoformat())
        arguments = {"kind": RunKind.SCHEDULED, "verdicts": HealthEvaluator(), **arguments}
        outcome = await run_pipeline(run_env, toy, **arguments)
        async with run_env.session_factory.begin() as session:
            begun = begun or now - timedelta(days=days)
            await session.execute(
                update(Run)
                .where(Run.id == outcome.run.run_id)
                .values(started_at=begun, finished_at=begun + timedelta(minutes=5))
            )
        async with run_env.session_factory() as session:
            return (await session.scalars(select(Run).where(Run.id == outcome.run.run_id))).one()

    return go


def _local(days: int, at: time) -> datetime:
    """A time of day so many days ago, in the toy source's timezone."""
    zone = ZoneInfo("Europe/Amsterdam")
    return datetime.combine(datetime.now(zone).date() - timedelta(days=days), at, tzinfo=zone)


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
    month = datetime.now(UTC) - timedelta(days=30)
    await collect(names(40), days=1, old=names(30), since=month)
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


async def short_runs(collect: Collect, *days: int, at: time = time(12)) -> None:
    for day in days:
        await collect(names(12), begun=_local(day, at))


async def test_after_seven_short_days_a_run_that_read_documents_moves_the_start(
    run_env: RunEnvironment, toy: RegisteredSource, collect: Collect
) -> None:
    await collect(names(20), days=9)
    await short_runs(collect, 7, 6, 5, 4, 3, 2, 1, at=time(23, 59))
    last = await collect(names(10))
    assert "short" not in last.stats
    moved = last.stats["start_moved"]
    assert (moved["days"], moved["count"]) == (7, 10)
    assert moved["missing"] == sorted(names(10, start=10))
    assert await start(run_env, toy) == last.started_at - OVERLAP


async def test_the_seven_days_are_calendar_days_in_the_sources_timezone(
    run_env: RunEnvironment, toy: RegisteredSource, collect: Collect
) -> None:
    """Two runs of one day count once, and those of the day itself not at all."""
    first = await collect(names(20), days=9)
    await short_runs(collect, 6, 6, 5, 4, 3, 2, 1, 0, at=time(0, 0))
    assert "short" in (await collect(names(10))).stats
    assert await start(run_env, toy) == first.started_at - OVERLAP


@pytest.mark.parametrize("between", ["quarantined", "empty", "nothing", "released"])
async def test_two_short_lists_a_week_apart_do_not_move_the_start(
    run_env: RunEnvironment, toy: RegisteredSource, collect: Collect, between: str
) -> None:
    """The source had two chances to bring the documents back, not seven. `released`: the
    first one was held, and a person released it only now."""
    first = await collect(names(20), days=11)
    text = "Nieuwe tekst." if between == "released" else "Tekst."
    earlier = await collect(names(12), days=10, text=text)
    if between == "released":
        assert earlier.verdict is RunVerdict.HELD
        await release_run(run_env.session_factory, earlier.id)
    for day in range(9, 0, -1) if between in ("quarantined", "empty") else ():
        run = await collect([] if between == "empty" else names(12), days=day)
        if between == "quarantined":
            async with run_env.session_factory.begin() as session:
                await session.execute(
                    update(Run).where(Run.id == run.id).values(verdict=RunVerdict.QUARANTINED)
                )
    last = await collect(names(10))
    assert last.stats["short"]["back"] == 10
    assert await start(run_env, toy) == first.started_at - OVERLAP


async def test_days_without_a_good_run_do_not_use_up_the_seven_days(
    run_env: RunEnvironment, toy: RegisteredSource, collect: Collect
) -> None:
    """After a week of quarantined and empty runs the first cut list would have moved the start
    at once, past documents that nobody read."""
    first = await collect(names(20), days=8)
    for day in range(7, 0, -1):
        await collect([], days=day)
    async with run_env.session_factory.begin() as session:
        await session.execute(
            update(Run)
            .where(Run.id != first.id, Run.id % 2 == 0)
            .values(verdict=RunVerdict.QUARANTINED)
        )
    cut = await collect(["W0"])
    assert cut.stats["short"]["back"] == 1
    assert await start(run_env, toy) == first.started_at - OVERLAP


async def judged(env: RunEnvironment, run: Run, verdict: RunVerdict) -> None:
    async with env.session_factory.begin() as session:
        await session.execute(update(Run).where(Run.id == run.id).values(verdict=verdict))


@pytest.mark.parametrize("verdict", [RunVerdict.QUARANTINED, RunVerdict.HELD])
async def test_what_only_unpublished_runs_listed_is_named_when_it_does_not_come_back(
    run_env: RunEnvironment, toy: RegisteredSource, collect: Collect, verdict: RunVerdict
) -> None:
    """Nobody has it, so not one of them is lost without a word. But the lists of those runs can
    be wrong, so they do not keep the start where it is."""
    await collect(names(20), days=3)
    for day, count in ((2, 50), (1, 80)):
        await judged(run_env, await collect(names(count), days=day), verdict)
    lacks_some = await collect(names(70), days=0.5)
    assert "short" not in lacks_some.stats
    gone = sorted(names(10, start=70))
    assert lacks_some.stats["unpublished"] == {"count": 10, "missing": gone}
    assert "; 10 documents that an unpublished run had listed did not come back" in (
        lacks_some.verdict_reason or ""
    )
    assert await start(run_env, toy) == lacks_some.started_at - OVERLAP
    after = await collect(names(70))
    assert not {"short", "unpublished"} & set(after.stats)


async def test_what_a_run_listed_before_it_broke_off_is_named_too(
    collect: Collect, toy: RegisteredSource, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Discovery fails after the documents: the run is quarantined, and nothing of it published."""
    toy_class: Any = toy.collector_class
    whole = toy_class.discover

    async def breaks_off(self: Any, *arguments: Any, **options: Any) -> AsyncIterator[DocRef]:
        async for ref in whole(self, *arguments, **options):
            yield ref
        raise ConnectionError

    await collect(names(20), days=3)
    with monkeypatch.context() as patched:
        patched.setattr(toy_class, "discover", breaks_off)
        for day, count in ((2, 60), (1, 80)):
            broken = await collect(names(count), days=day)
            assert broken.status is RunStatus.FAILED
            assert broken.verdict is not RunVerdict.PUBLISHABLE
    last = await collect(names(70))
    assert last.stats["unpublished"] == {"count": 10, "missing": sorted(names(10, start=70))}


@pytest.mark.parametrize(
    ("status", "listed", "named"),
    [
        (RunStatus.CANCELLED, True, 10),
        (RunStatus.CANCELLED, False, 0),
        (RunStatus.RUNNING, False, 0),  # its row says what it listed only when it ends
    ],
)
async def test_a_cancelled_run_and_one_still_going_break_nothing(
    run_env: RunEnvironment, collect: Collect, status: RunStatus, listed: bool, named: int
) -> None:
    await collect(names(20), days=2)
    other = await collect(names(80), days=1)
    async with run_env.session_factory.begin() as session:
        run = await session.get_one(Run, other.id)
        run.status, run.verdict = status, None
        run.finished_at = None if status is RunStatus.RUNNING else run.finished_at
        run.stats = run.stats if listed else {}
    last = await collect(names(70))
    assert last.verdict is RunVerdict.PUBLISHABLE and "short" not in last.stats
    assert last.stats.get("unpublished", {}).get("count", 0) == named


async def test_a_published_document_that_an_unpublished_run_listed_again_is_named(
    run_env: RunEnvironment, collect: Collect
) -> None:
    """It may have changed again, and then the old text stands. A published run that lists it
    has its text, whatever the runs before that listed."""
    await collect(names(30), days=4)
    await judged(run_env, await collect(names(30), days=3), RunVerdict.QUARANTINED)
    lacks_three = await collect(names(27), days=2)
    assert "short" not in lacks_three.stats
    assert lacks_three.stats["unpublished"]["missing"] == ["W27", "W28", "W29"]
    await judged(run_env, await collect(names(30), days=1.5), RunVerdict.QUARANTINED)
    assert "unpublished" not in (await collect(names(30), days=1)).stats
    assert "unpublished" not in (await collect(names(27))).stats


async def test_what_a_published_run_listed_too_stays_due(
    run_env: RunEnvironment, toy: RegisteredSource, collect: Collect
) -> None:
    first = await collect(names(20), days=2)
    wrong = await collect(names(20) + names(150, start=500), days=1)
    await judged(run_env, wrong, RunVerdict.QUARANTINED)
    last = await collect(names(10))
    mark = last.stats["short"]
    assert (mark["due"], mark["back"], mark["missing"]) == (20, 10, sorted(names(10, start=10)))
    assert last.stats["unpublished"]["count"] == 160  # the ten may have changed again, too
    assert await start(run_env, toy) == first.started_at - OVERLAP


@pytest.mark.parametrize("since_days", [1, 5])
async def test_after_a_first_run_that_found_nothing_the_next_reads_the_same_days(
    run_env: RunEnvironment, toy: RegisteredSource, collect: Collect, since_days: int
) -> None:
    since = datetime.now(UTC) - timedelta(days=since_days)
    empty = await collect([], kind=RunKind.MANUAL, since=since)
    assert empty.stats["short"]["why"] == "empty"
    assert await start(run_env, toy) == since


async def test_a_list_is_compared_also_when_the_first_run_found_nothing(
    run_env: RunEnvironment, toy: RegisteredSource, collect: Collect
) -> None:
    since = datetime.now(UTC) - timedelta(days=5)
    await collect([], days=3, kind=RunKind.MANUAL, since=since)
    held = await collect(names(40), days=2, since=since)
    await judged(run_env, held, RunVerdict.HELD)
    last = await collect(names(20), days=1, since=since)
    assert last.stats["unpublished"]["count"] == 20


async def test_a_list_too_long_to_compare_does_not_move_a_start_that_stands_still(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    collect: Collect,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("lawc.runs.service.MAX_LISTED", 20)
    first = await collect(names(20), days=3)
    ordinary = await collect(names(21, start=50), days=2)
    assert "short" not in ordinary.stats  # a big day alone says nothing
    await collect(names(5), days=1)
    long = await collect(names(21, start=200))
    assert "short" in long.stats
    assert await start(run_env, toy) == ordinary.started_at - OVERLAP != first.started_at


async def test_a_long_list_after_an_empty_run_is_not_called_short(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    collect: Collect,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its row does not hold all that it listed, so what lacks there says nothing."""
    monkeypatch.setattr("lawc.runs.service.MAX_LISTED", 20)
    await collect(names(20), days=3)
    assert (await collect([], days=1)).stats["short"]["why"] == "missing"
    long = await collect([*names(20, start=200), *names(20)])
    assert "short" not in long.stats
    assert await start(run_env, toy) == long.started_at - OVERLAP


async def test_all_that_a_short_run_listed_is_due_in_the_next_run(collect: Collect) -> None:
    """Both read from the same start, so also what changed before the last two days."""
    await collect(names(20), days=3)
    longer = names(30, start=50)
    await collect(names(10) + longer, old=longer, old_days=4, days=1)
    third = await collect(names(20))
    assert (third.stats["short"]["due"], third.stats["short"]["back"]) == (50, 20)


async def test_a_run_on_another_route_is_not_compared(collect: Collect) -> None:
    """It reads less by design, and never moves the start."""
    await collect(names(20), days=1)
    assert "short" not in (await collect(["NEW"], route="all")).stats


async def test_a_run_with_a_later_start_never_moves_the_start(
    run_env: RunEnvironment, toy: RegisteredSource, collect: Collect
) -> None:
    """Nobody read the days before its `since`. What it listed is due in the next run."""
    first = await collect(names(20), days=1)
    since = datetime.now(UTC) - timedelta(hours=2)
    by_hand = await collect(names(9, start=50), kind=RunKind.MANUAL, since=since)
    assert by_hand.verdict is RunVerdict.PUBLISHABLE
    assert by_hand.stats["short"]["why"] == "late"
    assert "started later" in (by_hand.verdict_reason or "")
    assert await start(run_env, toy) == first.started_at - OVERLAP
    assert (await collect(names(20))).stats["short"]["due"] == 29


async def test_a_sources_first_run_is_never_late(
    run_env: RunEnvironment, toy: RegisteredSource, collect: Collect
) -> None:
    """After a backfill the first run gets the backfill's last day as its `since`
    (docs/sources/README.md §5), and the first daily run goes on from there."""
    window = (datetime.now(UTC).date(),) * 2
    await collect(["OLD"], days=7, kind=RunKind.BACKFILL, window=window, route="all")
    since = datetime.now(UTC) - timedelta(hours=1)
    assert since > await start(run_env, toy)  # later than `initial_lookback_days` ago
    by_hand = await collect(["NEW"], days=6, kind=RunKind.MANUAL, since=since)
    assert not {"short", "starts_late"} & set(by_hand.stats)
    assert await start(run_env, toy) == by_hand.started_at - OVERLAP


async def test_a_run_with_an_earlier_start_is_an_ordinary_run(
    run_env: RunEnvironment, toy: RegisteredSource, collect: Collect
) -> None:
    await collect(names(20), days=1)
    since = datetime.now(UTC) - timedelta(days=5)
    by_hand = await collect(names(20), kind=RunKind.MANUAL, since=since)
    assert "short" not in by_hand.stats
    assert await start(run_env, toy) == by_hand.started_at - OVERLAP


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
