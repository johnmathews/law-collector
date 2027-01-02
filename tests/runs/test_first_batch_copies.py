"""The first batch of a source that kept daily copies before it had a reader (W8).

Its oldest copy is the history that nobody can collect again. So the batch is a part of that copy,
which does not count as read: after the release it is read whole, and then the next day's."""

import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import func, select, text

from lawc import cli
from lawc.collectors.registry import RegisteredSource, Registry
from lawc.db.models import ChangeEvent, Expression, Run, RunStatus, RunVerdict, Work
from lawc.pipeline import release_run
from lawc.pipeline.verdicts import DefaultVerdictProvider
from lawc.runs.batch_release import release_batch
from lawc.runs.close import close_run
from lawc.runs.collect_only import collect
from lawc.runs.copies import start_after_copies
from lawc.runs.read_copies import CopyRead, ReadRefusedError, read_copy
from lawc.runs.service import RunEnvironment

if TYPE_CHECKING:
    from tests.runs.conftest import ToyApi

BATCH = ["A", "B"]


def _edition(native_id: str, day: str, words: str) -> bytes:
    """A toy document as it reads from `day` on."""
    return json.dumps(
        {
            "schema": "toy-1",
            "id": native_id,
            "version": f"{native_id}@{day}",
            "language": "nl",
            "title": f"Wet {native_id}",
            "valid_from": day,
            "articles": [{"number": "1", "heading": None, "text": words}],
        }
    ).encode()


async def _days_ago(env: RunEnvironment, run_id: int, days: float) -> datetime:
    """Move a finished run and its answers back in time; when it started then."""
    async with env.session_factory.begin() as session:
        ago = {"run": run_id, "ago": timedelta(days=days)}
        await session.execute(
            text(
                "UPDATE run SET started_at = started_at - :ago, finished_at = finished_at - :ago, "
                "stats = CASE WHEN stats #> '{copies,began}' IS NULL THEN stats ELSE jsonb_set("
                "stats, '{copies,began}', to_jsonb((stats #>> '{copies,began}')::timestamptz "
                "- :ago)) END WHERE id = :run"
            ),
            ago,
        )
        await session.execute(
            text("UPDATE fetch_copy SET fetched_at = fetched_at - :ago WHERE run_id = :run"), ago
        )
        started: datetime | None = await session.scalar(
            select(Run.started_at).where(Run.id == run_id)
        )
    assert started is not None
    return started


@pytest.fixture(autouse=True)
def limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """Three documents in place of 200."""
    monkeypatch.setattr("lawc.pipeline.batch.MAX_FIRST_BATCH", 3)


@pytest.fixture
def source(toy: RegisteredSource) -> RegisteredSource:
    """It only keeps copies, and they may be read."""
    changes = {"collect_only": True, "read_copies": True}
    return replace(toy, config=toy.config.model_copy(update=changes))


@pytest.fixture
async def copies(
    run_env: RunEnvironment, source: RegisteredSource, toy_api: "ToyApi"
) -> tuple[int, int]:
    """Five documents on the first day; on the second, one of them reads otherwise."""
    made = []
    for ago, words in ((3, "Eerst."), (2, "Later.")):
        toy_api.items.clear()
        for name in "ABCDE":
            new = name == "A" and ago == 2
            day = "2026-02-01" if new else "2026-01-01"
            toy_api.add(name, _edition(name, day, words if new else "Eerst."))
        made.append((await collect(run_env, source)).run.run_id)
        await _days_ago(run_env, made[-1], ago)
    return made[0], made[1]


async def _read(env: RunEnvironment, source: RegisteredSource, **more: Any) -> CopyRead:
    return await read_copy(env, source, verdicts=DefaultVerdictProvider(), **more)


async def _release(env: RunEnvironment, source: RegisteredSource, read: CopyRead) -> None:
    run_id = read.outcome.run.run_id
    await release_batch(env.session_factory, source, run_id, by="Ann", why="compared")


async def _public(env: RunEnvironment) -> dict[str, int]:
    """The versions of each public document."""
    async with env.session_factory() as session:
        rows = await session.execute(
            select(Work.native_id, func.count())
            .join(Expression, Expression.work_id == Work.id)
            .group_by(Work.native_id)
            .order_by(Work.native_id)
        )
        return {name: versions for name, versions in rows}


async def _nothing_is_lost(env: RunEnvironment, days: list[date]) -> None:
    """Each text of both copies is public, seen on the day of its own copy, and told of once."""
    assert await _public(env) == {"A": 2, "B": 1, "C": 1, "D": 1, "E": 1}
    async with env.session_factory() as session:
        seen = await session.execute(select(Expression.native_id, Expression.observed_at))
        events = await session.scalars(
            select(ChangeEvent.work_id).where(ChangeEvent.details["scope"].astext == "work")
        )
        assert len(list(events)) == 5
    first, second = days
    assert {name: at.astimezone(UTC).date() for name, at in seen} == {
        **{f"{name}@2026-01-01": first for name in "ABCDE"},
        "A@2026-02-01": second,
    }


async def _days(env: RunEnvironment, copies: tuple[int, int]) -> list[date]:
    async with env.session_factory() as session:
        runs = [await session.get_one(Run, run_id) for run_id in copies]
        return [run.started_at.astimezone(UTC).date() for run in runs]


@pytest.mark.parametrize("whole_first", [False, True])
async def test_the_batch_comes_from_the_oldest_copy_and_nothing_is_lost(
    run_env: RunEnvironment,
    source: RegisteredSource,
    copies: tuple[int, int],
    whole_first: bool,
) -> None:
    """All the way, also when somebody read the whole copy first and that run is held."""
    held = await _read(run_env, source) if whole_first else None
    if held is not None:
        assert held.outcome.publish.verdict is RunVerdict.HELD and await _public(run_env) == {}
    batch = await _read(run_env, source, works=[*BATCH, "A"])
    assert batch.outcome.publish.verdict is RunVerdict.PUBLISHABLE
    assert (batch.copy.run_id, batch.left, batch.works) == (copies[0], 2, ("A", "B"))
    assert await _public(run_env) == {"A": 1, "B": 1}
    await _release(run_env, source, batch)
    if held is not None:
        with pytest.raises(ReadRefusedError, match=f"lawc release {held.outcome.run.run_id}"):
            await _read(run_env, source)
        await release_run(run_env.session_factory, held.outcome.run.run_id)
    else:
        whole = await _read(run_env, source)
        assert (whole.copy.run_id, whole.left, whole.works) == (copies[0], 1, None)
        assert whole.outcome.publish.verdict is RunVerdict.PUBLISHABLE
    last = await _read(run_env, source)
    assert (last.copy.run_id, last.left) == (copies[1], 0)
    assert last.outcome.publish.verdict is RunVerdict.PUBLISHABLE
    await _nothing_is_lost(run_env, await _days(run_env, copies))
    with pytest.raises(ReadRefusedError, match="every copy of toy_source is read"):
        await _read(run_env, source, works=BATCH)


async def test_a_part_that_is_too_large_is_held_and_closing_it_keeps_the_copy(
    run_env: RunEnvironment, source: RegisteredSource, copies: tuple[int, int]
) -> None:
    large = await _read(run_env, source, works=list("ABCD"))
    assert large.outcome.publish.verdict is RunVerdict.HELD
    run_id = large.outcome.run.run_id
    for more in ({}, {"works": BATCH}):
        with pytest.raises(ReadRefusedError, match=f"lawc runs close {run_id}.*read again"):
            await _read(run_env, source, **more)
    await close_run(run_env.engine, run_env.session_factory, run_id, reason="four, not three")
    batch = await _read(run_env, source, works=BATCH)
    assert (batch.copy.run_id, batch.given_up) == (copies[0], ())
    await _release(run_env, source, batch)
    assert (await _read(run_env, source)).copy.run_id == copies[0]


async def test_beside_a_held_reading_only_a_part_of_the_same_copy_is_read(
    run_env: RunEnvironment, source: RegisteredSource, copies: tuple[int, int]
) -> None:
    held = await _read(run_env, source)
    second = (await _days(run_env, copies))[1]
    with pytest.raises(ReadRefusedError, match=f"lawc release {held.outcome.run.run_id}"):
        await _read(run_env, source, works=BATCH, day=second, skip_earlier=True)
    batch = await _read(run_env, source, works=BATCH, day=held.copy.day)
    assert batch.outcome.publish.verdict is RunVerdict.PUBLISHABLE


async def test_beside_a_held_reading_a_second_part_waits_for_the_first(
    run_env: RunEnvironment, source: RegisteredSource, copies: tuple[int, int]
) -> None:
    await _read(run_env, source)
    large = await _read(run_env, source, works=list("ABCD"))
    run_id = large.outcome.run.run_id
    with pytest.raises(ReadRefusedError, match=f"run {run_id}, which read a part"):
        await _read(run_env, source, works=BATCH)
    await close_run(run_env.engine, run_env.session_factory, run_id, reason="four, not three")
    batch = await _read(run_env, source, works=BATCH)
    assert batch.outcome.publish.verdict is RunVerdict.PUBLISHABLE


async def test_a_reading_that_waits_for_its_publish_lets_no_part_by(
    run_env: RunEnvironment, source: RegisteredSource, copies: tuple[int, int]
) -> None:
    """Its verdict can still come, and then both would be published."""
    held = await _read(run_env, source)
    async with run_env.session_factory.begin() as session:
        run = await session.get_one(Run, held.outcome.run.run_id)
        run.verdict, run.verdict_reason = None, None
    with pytest.raises(ReadRefusedError, match="waits for its verdict"):
        await _read(run_env, source, works=BATCH)


async def test_a_copy_before_one_that_was_read_in_part_comes_too_late(
    run_env: RunEnvironment, source: RegisteredSource, copies: tuple[int, int]
) -> None:
    first, second = await _days(run_env, copies)
    with pytest.raises(ReadRefusedError, match="not read yet"):
        await _read(run_env, source, works=BATCH, day=second)
    await _read(run_env, source, works=BATCH, day=second, skip_earlier=True)
    with pytest.raises(ReadRefusedError, match="after newer ones"):
        await _read(run_env, source, day=first)
    assert await _public(run_env) == {"A": 1, "B": 1}


@pytest.mark.parametrize("closed", [1, 2])
async def test_a_batch_never_passes_over_a_copy_that_was_given_up(
    run_env: RunEnvironment, source: RegisteredSource, copies: tuple[int, int], closed: int
) -> None:
    """Somebody closed the held reading of the oldest copy, or of both."""
    for _ in range(closed):
        held = await _read(run_env, source)
        run_id = held.outcome.run.run_id
        await close_run(run_env.engine, run_env.session_factory, run_id, reason="too many")
    first, second = await _days(run_env, copies)
    with pytest.raises(ReadRefusedError, match=f"{first} was given up.*--day {first}"):
        await _read(run_env, source, works=BATCH)
    batch = await _read(run_env, source, works=BATCH, day=first)
    await _release(run_env, source, batch)
    for day in (first, second):
        whole = await _read(run_env, source, day=day)
        assert whole.outcome.publish.verdict is RunVerdict.PUBLISHABLE
    await _nothing_is_lost(run_env, [first, second])


async def test_a_held_reading_names_the_way_that_keeps_the_copy_first(
    run_env: RunEnvironment, source: RegisteredSource, copies: tuple[int, int]
) -> None:
    await _read(run_env, source)
    with pytest.raises(ReadRefusedError, match=r"--works ID \.\.\..*lawc runs close"):
        await _read(run_env, source)


async def test_a_document_that_the_copy_does_not_list_ends_the_run(
    run_env: RunEnvironment, source: RegisteredSource, copies: tuple[int, int]
) -> None:
    read = await _read(run_env, source, works=["A", "Z"])
    run_id = read.outcome.run.run_id
    async with run_env.session_factory() as session:
        run = await session.get_one(Run, run_id)
        assert run.status is RunStatus.FAILED
        assert "does not list 1 of the 2 named documents: Z." in (run.error or "")
        assert "name the document it is attached to as well" in (run.error or "")
    assert await _public(run_env) == {}
    assert (await _read(run_env, source, works=BATCH)).copy.run_id == copies[0]


@pytest.mark.parametrize("works", [[], ["A", ""]])
async def test_no_document_is_no_part(
    run_env: RunEnvironment,
    source: RegisteredSource,
    copies: tuple[int, int],
    works: list[str],
) -> None:
    with pytest.raises(ReadRefusedError, match="--works has no document"):
        await _read(run_env, source, works=works)


async def test_the_first_daily_run_does_not_start_after_a_part(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    source: RegisteredSource,
    copies: tuple[int, int],
) -> None:
    """It starts where the discovery of that copy did, or the other documents would be missed."""
    batch = await _read(run_env, source, works=BATCH)
    async with run_env.session_factory() as session:
        began, start = await start_after_copies(session, toy)
    assert (began, start) == (None, batch.copy.since)
    await _release(run_env, source, batch)
    await _read(run_env, source)
    async with run_env.session_factory() as session:
        assert (await start_after_copies(session, toy))[0] == batch.copy.began


async def test_the_command_reads_a_part_and_says_what_comes_next(
    run_env: RunEnvironment,
    source: RegisteredSource,
    copies: tuple[int, int],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    registry = Registry([source, *Registry.discover()])
    monkeypatch.setattr(cli, "load_registry", lambda: registry)
    monkeypatch.setattr(cli, "open_environment", lambda settings: run_env)
    assert await cli.main_async(["read-copies", "toy_source"]) == 0
    said = capsys.readouterr()
    assert "`lawc read-copies toy_source --works ID ...` publishes some documents" in said.err
    assert await cli.main_async(["read-copies", "toy_source", "--works", *BATCH]) == 0
    printed = capsys.readouterr()
    found = json.loads(printed.out)
    assert found["read_copies"]["works"] == BATCH and found["left"] == 2
    assert "--works" not in printed.err
    assert await cli.main_async(["batch", "show", "toy_source", "--json"]) == 0
    shown = json.loads(capsys.readouterr().out)
    await close_run(
        run_env.engine, run_env.session_factory, json.loads(said.out)["run_id"], reason="again"
    )
    day = (await _days(run_env, copies))[0].isoformat()
    assert await cli.main_async(["read-copies", "toy_source", "--day", day]) == 0
    full = capsys.readouterr().err
    assert "batch release toy_source" in full and "--works" not in full, "there is a batch now"
    assert shown["published_by"] == [{"run": found["run_id"], "documents": 2}]
    assert [d["name"] for d in shown["documents"]] == ["Wet A", "Wet B"]
