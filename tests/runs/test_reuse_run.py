"""`rerun_reusing` (W48, `lawc backfill --reuse-run N`): a backfill that died, run again
with the files it stored.

On a private Postgres database with the toy source, whose references carry a modified time
and an Accept header here. Run N is a backfill whose process died: its documents wait in
`staged_item`, its row still says `running` and its stats are empty. The rerun discovers
for real, takes the file of every unmodified document from storage and parses it again.
"""

import json
import logging
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx2
import pytest
from sqlalchemy import func, select, update

from lawc.blobstore import BlobStoreError, InMemoryBlobStore, sha256_hex
from lawc.collectors.base import (
    DocRef,
    DocRefKind,
    ParseError,
    RawSnapshot,
)
from lawc.collectors.registry import RegisteredSource, load_source_package
from lawc.db.models import Expression, Run, RunKind, RunStatus, RunVerdict
from lawc.db.models.staging import StagedItem
from lawc.fetch import ManualClock
from lawc.pipeline.service import run_pipeline
from lawc.pipeline.staging import StagingSink
from lawc.runs import reuse, service
from lawc.runs.jobs import prune_staged_items
from lawc.runs.locking import SourceBusyError, source_lock
from lawc.runs.reparse import ReparseRefusedError, refuse_later_runs, reparse_run
from lawc.runs.reuse import ReuseRefusedError, rerun_reusing
from lawc.runs.service import RunEnvironment, run_source

if TYPE_CHECKING:
    from tests.runs.conftest import ToyApi

WINDOW = (date(2026, 1, 1), date(2026, 1, 1))
MONDAY, TUESDAY = "2026-01-05T10:00:00+00:00", "2026-01-06T10:00:00+00:00"
JSON, XML = "application/json", "application/xml"
A, B, C = "A@2026-01-01", "B@2026-01-01", "C@2026-01-01"
EU_PACKAGE = Path(__file__).resolve().parents[2] / "src/lawc/collectors/eu_cellar"


@pytest.fixture
def dated(toy: RegisteredSource, toy_api: "ToyApi") -> RegisteredSource:
    """The toy source, its references dated and with an Accept header from the feed's items."""
    toy_class: Any = toy.collector_class

    class Dated(toy_class):  # type: ignore[misc]
        async def _feed(self, url: str, route: str) -> AsyncIterator[DocRef]:
            items = {item["id"]: item for item in toy_api.items}
            async for ref in super()._feed(url, route):
                item = items[ref.native_id]
                modified = item.get("modified")
                yield ref.model_copy(
                    update={
                        "source_modified": datetime.fromisoformat(modified) if modified else None,
                        "accept": item.get("accept"),
                        "size": item.get("size"),
                    }
                )

    return replace(toy, collector_class=Dated)


@pytest.fixture
def silent(dated: RegisteredSource) -> RegisteredSource:
    """The dated toy source, declaring that it never emits a withdrawal."""

    class Silent(dated.collector_class):  # type: ignore[misc,name-defined]
        emits_withdrawals = False

    return replace(dated, collector_class=Silent)


def _add(api: "ToyApi", name: str, **item: Any) -> None:
    api.add(name, version=f"{name}@2026-01-01", **{"modified": MONDAY, "accept": JSON, **item})


def _change(api: "ToyApi", name: str, **item: Any) -> None:
    next(entry for entry in api.items if entry["id"] == name).update(item)


def _refuse_to_parse(self: Any, raw: RawSnapshot) -> Any:
    msg = f"a parser bug on {raw.ref.native_id}"
    raise ParseError(msg)


async def _dead_run(env: RunEnvironment, source: RegisteredSource) -> int:
    """Run N, as a process killed before the end leaves it."""
    outcome = await run_source(
        env,
        source,
        kind=RunKind.BACKFILL,
        window=WINDOW,
        route="all",
        sink=StagingSink(env.session_factory),
    )
    await _set(env, outcome.run_id, status=RunStatus.RUNNING, finished_at=None, stats={})
    return outcome.run_id


async def _set(env: RunEnvironment, run_id: int, **values: Any) -> None:
    if values.get("status", RunStatus.RUNNING) is not RunStatus.RUNNING:
        values = {"finished_at": datetime.now(UTC), **values}  # the table requires it
    async with env.session_factory.begin() as session:
        await session.execute(update(Run).where(Run.id == run_id).values(**values))


async def _run(env: RunEnvironment, run_id: int) -> Run:
    async with env.session_factory() as session:
        run = await session.get(Run, run_id)
    assert run is not None
    return run


async def _staged(env: RunEnvironment, run_id: int) -> dict[str, StagedItem]:
    async with env.session_factory() as session:
        rows = await session.scalars(select(StagedItem).where(StagedItem.run_id == run_id))
        return {row.expression_native_id or "": row for row in rows}


async def _count_runs(env: RunEnvironment) -> int:
    async with env.session_factory() as session:
        return int(await session.scalar(select(func.count()).select_from(Run)) or 0)


def _asked(api: "ToyApi") -> list[str]:
    """The documents requested, by id."""
    paths = [request.url.path for request in api.requests]
    return [path[6:-5] for path in paths if path.startswith("/docs/")]


# --- what is reused --------------------------------------------------------------------- #


async def test_an_unmodified_document_makes_no_request_and_is_parsed_again(
    run_env: RunEnvironment, dated: RegisteredSource, toy_api: "ToyApi"
) -> None:
    for name in ("A", "B"):
        _add(toy_api, name)
    dead = await _dead_run(run_env, dated)
    before = await _staged(run_env, dead)
    # What run N parsed must not matter: make its staged text wrong.
    parsed = before[A].document
    assert parsed is not None
    wrong = {**parsed}
    wrong["provisions"] = [{**wrong["provisions"][0], "text": "What the old reader made of it."}]
    async with run_env.session_factory.begin() as session:
        await session.execute(
            update(StagedItem).where(StagedItem.id == before[A].id).values(document=wrong)
        )
    _add(toy_api, "C")  # never reached by run N
    toy_api.requests.clear()

    outcome, stats = await rerun_reusing(run_env, dated, dead, window=WINDOW, route="all")

    assert _asked(toy_api) == ["C"]
    assert (outcome.run.discovered, outcome.run.fetched, outcome.run.parsed) == (3, 3, 3)
    assert outcome.publish.verdict is RunVerdict.PUBLISHABLE, outcome.publish.reason
    after = await _staged(run_env, outcome.run.run_id)
    reread = after[A].document
    assert reread is not None and [p["text"] for p in reread["provisions"]] == ["Tekst."]
    expected = {
        "of_run": dead,
        "staged": 2,
        "reused": 2,
        "fetched": {"not_staged": 1},
    }
    assert stats == expected
    assert (await _run(run_env, outcome.run.run_id)).stats["reuse"] == expected
    assert (await _run(run_env, outcome.run.run_id)).stats["fetch_outcomes"] == {"ok": 2}


async def test_a_reused_document_is_staged_as_a_fetched_one_with_its_own_provenance(
    run_env: RunEnvironment, dated: RegisteredSource, toy_api: "ToyApi"
) -> None:
    _add(toy_api, "A")
    dead = await _dead_run(run_env, dated)
    first = (await _staged(run_env, dead))[A]
    toy_api.requests.clear()

    outcome, _ = await rerun_reusing(run_env, dated, dead, window=WINDOW, route="all")

    assert _asked(toy_api) == []
    again = (await _staged(run_env, outcome.run.run_id))[A]
    assert (again.ref, again.document, again.raw_sha256) == (
        first.ref,
        first.document,  # retrieved_at and source_url included: the file's own
        first.raw_sha256,
    )
    async with run_env.session_factory() as session:
        published = await session.scalar(select(Expression).where(Expression.native_id == A))
    assert published is not None and first.document is not None
    assert published.retrieved_at == datetime.fromisoformat(
        first.document["expression"]["retrieved_at"]
    )


async def test_going_on_from_a_dead_run_publishes_no_more_than_the_first_batch(
    run_env: RunEnvironment, dated: RegisteredSource, toy_api: "ToyApi", batch_of_two: str
) -> None:
    for name in "ABC":
        _add(toy_api, name)
    dead = await _dead_run(run_env, dated)
    outcome, _ = await rerun_reusing(run_env, dated, dead, window=WINDOW, route="all")
    assert outcome.publish.verdict is RunVerdict.HELD
    assert outcome.publish.reason.startswith(batch_of_two)


@pytest.mark.parametrize(
    ("before", "now", "why"),
    [
        ({}, {"modified": TUESDAY}, "changed"),
        ({}, {"url": "https://toy.example.test/docs/A.json?copy=2"}, "changed"),
        ({}, {"modified": None}, "undated"),
        ({"modified": None}, {}, "undated"),
        ({"modified": None}, {"modified": None}, "undated"),
        ({}, {"accept": XML}, "other_format"),
    ],
    ids=["modified", "moved", "undated-now", "undated-then", "undated-both", "format"],
)
async def test_a_document_that_may_differ_is_fetched(
    run_env: RunEnvironment,
    dated: RegisteredSource,
    toy_api: "ToyApi",
    before: dict[str, Any],
    now: dict[str, Any],
    why: str,
) -> None:
    _add(toy_api, "A", **before)
    dead = await _dead_run(run_env, dated)
    _change(toy_api, "A", **{"modified": MONDAY, **now})
    toy_api.documents["A"] = toy_api.document("A", text="Nieuwe tekst.")
    toy_api.requests.clear()

    outcome, stats = await rerun_reusing(run_env, dated, dead, window=WINDOW, route="all")

    assert _asked(toy_api) == ["A"]
    assert (stats["reused"], stats["fetched"]) == (0, {why: 1})
    document = (await _staged(run_env, outcome.run.run_id))[A].document
    assert document is not None and document["provisions"][0]["text"] == "Nieuwe tekst."


@pytest.mark.parametrize("damage", ["missing", "damaged"])
async def test_a_missing_or_damaged_file_is_fetched(
    run_env: RunEnvironment,
    dated: RegisteredSource,
    toy_api: "ToyApi",
    blobstore: InMemoryBlobStore,
    damage: str,
) -> None:
    _add(toy_api, "A")
    dead = await _dead_run(run_env, dated)
    sha = (await _staged(run_env, dead))[A].raw_sha256
    assert sha is not None
    if damage == "missing":
        del blobstore._objects[blobstore.key_for(sha)]
    else:
        blobstore._objects[blobstore.key_for(sha)].data = b"other bytes"
    toy_api.requests.clear()

    outcome, stats = await rerun_reusing(run_env, dated, dead, window=WINDOW, route="all")

    assert _asked(toy_api) == ["A"]
    assert (stats["reused"], stats["fetched"]) == (0, {damage: 1})
    assert (outcome.run.parsed, outcome.run.failed) == (1, 0)


async def test_a_file_the_store_cannot_read_is_fetched(
    run_env: RunEnvironment,
    dated: RegisteredSource,
    toy_api: "ToyApi",
    blobstore: InMemoryBlobStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _add(toy_api, "A")
    dead = await _dead_run(run_env, dated)

    async def get(sha256: str) -> bytes:
        msg = f"get {sha256} failed: InternalError"
        raise BlobStoreError(msg)

    monkeypatch.setattr(blobstore, "get", get)
    toy_api.requests.clear()

    outcome, stats = await rerun_reusing(run_env, dated, dead, window=WINDOW, route="all")

    assert _asked(toy_api) == ["A"]
    assert (stats["reused"], stats["fetched"]) == (0, {"storage_error": 1})
    assert (outcome.run.parsed, outcome.run.failed) == (1, 0)


async def test_the_index_reads_every_batch(
    run_env: RunEnvironment,
    dated: RegisteredSource,
    toy_api: "ToyApi",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(reuse, "INDEX_BATCH", 2)
    for name in "ABCDE":
        _add(toy_api, name)
    dead = await _dead_run(run_env, dated)
    toy_api.requests.clear()

    _, stats = await rerun_reusing(run_env, dated, dead, window=WINDOW, route="all")

    assert _asked(toy_api) == []
    assert (stats["staged"], stats["reused"], stats["fetched"]) == (5, 5, {})


@pytest.mark.parametrize("sized", [False, True], ids=["hash", "hash-and-size"])
async def test_a_file_that_fails_the_hash_now_declared_is_fetched(
    run_env: RunEnvironment, dated: RegisteredSource, toy_api: "ToyApi", sized: bool
) -> None:
    """With the size declared too, a fetch would keep such bytes as `unverified`: they are
    what the source serves now. A stored file is not, so it is never reused."""
    _add(toy_api, "A")
    dead = await _dead_run(run_env, dated)
    new = toy_api.document("A", text="Nieuwe tekst.")
    toy_api.documents["A"] = new
    declared = {"size": len(new)} if sized else {}
    _change(toy_api, "A", sha256=sha256_hex(new), **declared)  # the date did not move
    toy_api.requests.clear()

    outcome, stats = await rerun_reusing(run_env, dated, dead, window=WINDOW, route="all")

    assert _asked(toy_api) == ["A"]
    assert (stats["reused"], stats["fetched"]) == (0, {"hash_mismatch": 1})
    assert (outcome.run.parsed, outcome.run.failed) == (1, 0)


# --- judged as any run -------------------------------------------------------------------- #


async def test_a_rerun_with_too_many_parse_failures_is_quarantined(
    run_env: RunEnvironment,
    dated: RegisteredSource,
    toy_api: "ToyApi",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in ("A", "B", "C"):
        _add(toy_api, name)
    dead = await _dead_run(run_env, dated)
    real = dated.collector_class.parse

    def parse(self: Any, raw: RawSnapshot) -> Any:
        if raw.ref.native_id == "B":
            msg = "today's reader refuses it"
            raise ParseError(msg)
        return real(self, raw)

    monkeypatch.setattr(dated.collector_class, "parse", parse)

    outcome, stats = await rerun_reusing(run_env, dated, dead, window=WINDOW, route="all")

    assert outcome.publish.verdict is RunVerdict.QUARANTINED, outcome.publish.reason
    assert (stats["reused"], outcome.run.parsed, outcome.run.failed) == (3, 2, 1)
    async with run_env.session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(Expression)) == 0


# --- run N's rows --------------------------------------------------------------------------- #


async def test_the_rows_of_the_reused_run_are_not_pruned_while_the_rerun_goes(
    run_env: RunEnvironment,
    dated: RegisteredSource,
    toy_api: "ToyApi",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _add(toy_api, "A")
    dead = await _dead_run(run_env, dated)
    later = datetime.now(UTC) + timedelta(days=30)
    pruned: list[int] = []

    async def prune() -> int:
        done = await prune_staged_items(
            run_env.session_factory, older_than=timedelta(days=3), now=later
        )
        return done.deleted

    original = StagingSink.document

    async def document(self: StagingSink, *args: Any) -> None:
        assert (await _run(run_env, dead)).status is RunStatus.FAILED  # closed by the rerun
        pruned.append(await prune())
        await original(self, *args)

    monkeypatch.setattr(StagingSink, "document", document)

    await rerun_reusing(run_env, dated, dead, window=WINDOW, route="all")

    assert pruned == [0]
    assert await prune() == 1  # the lock is free: run N's one row goes, the published run's stays
    assert await _staged(run_env, dead) == {}


async def test_a_second_rerun_can_reuse_the_same_run_again(
    run_env: RunEnvironment, dated: RegisteredSource, toy_api: "ToyApi"
) -> None:
    _add(toy_api, "A")
    dead = await _dead_run(run_env, dated)
    first, _ = await rerun_reusing(run_env, dated, dead, window=WINDOW, route="all")
    await _set(
        run_env, first.run.run_id, status=RunStatus.RUNNING, finished_at=None, verdict=None
    )  # the rerun died too
    toy_api.requests.clear()

    for run_id in (dead, first.run.run_id):  # either serves; the one with more rows is best
        _, stats = await rerun_reusing(run_env, dated, run_id, window=WINDOW, route="all")
        assert stats["reused"] == 1
    assert _asked(toy_api) == []


# --- refusals, before anything is written ------------------------------------------------ #


async def test_a_run_that_cannot_be_reused_is_refused_and_nothing_is_written(
    run_env: RunEnvironment, dated: RegisteredSource, toy_api: "ToyApi"
) -> None:
    _add(toy_api, "A")
    dead = await _dead_run(run_env, dated)
    other = replace(dated, key="other_source")

    async def refused(match: str, source: RegisteredSource = dated, run_id: int = dead) -> None:
        runs = await _count_runs(run_env)
        with pytest.raises(ReuseRefusedError, match=match):
            await rerun_reusing(run_env, source, run_id, window=WINDOW, route="all")
        assert await _count_runs(run_env) == runs

    await refused("there is no run 999", run_id=999)
    await refused("is a run of toy_source, not of other_source", source=other)
    await _set(run_env, dead, status=RunStatus.SUCCEEDED)
    await refused(f"lawc publish {dead}")
    await _set(run_env, dead, verdict=RunVerdict.QUARANTINED)
    await refused("is quarantined")
    await refused(f"`lawc reparse toy_source --run {dead} --all`")
    await _set(run_env, dead, verdict=RunVerdict.BLOCKED)
    await refused("is blocked")
    await _set(run_env, dead, status=RunStatus.FAILED, verdict=None)
    async with run_env.session_factory.begin() as session:
        await session.execute(
            update(StagedItem)
            .where(StagedItem.run_id == dead)
            .values(ref=StagedItem.ref.op("||")(func.jsonb_build_object("route", "changes")))
        )
    await refused("collected through route changes, not all")
    async with run_env.session_factory.begin() as session:
        await session.execute(StagedItem.__table__.delete())  # type: ignore[attr-defined]
    await refused("has no staged documents")


@pytest.mark.parametrize(
    ("status", "verdict"),
    [
        (RunStatus.FAILED, RunVerdict.QUARANTINED),
        (RunStatus.FAILED, RunVerdict.BLOCKED),
        (RunStatus.CANCELLED, None),
        (RunStatus.CANCELLED, RunVerdict.QUARANTINED),
    ],
    ids=["failed", "failed-and-blocked", "cancelled", "cancelled-and-judged"],
)
async def test_a_run_that_did_not_finish_is_reused(
    run_env: RunEnvironment,
    dated: RegisteredSource,
    toy_api: "ToyApi",
    status: RunStatus,
    verdict: RunVerdict | None,
) -> None:
    """A failed run that met one 403 is `blocked`, like run 10 of eu_cellar."""
    _add(toy_api, "A")
    dead = await _dead_run(run_env, dated)
    await _set(run_env, dead, status=status, verdict=verdict)

    outcome, stats = await rerun_reusing(run_env, dated, dead, window=WINDOW, route="all")

    assert (outcome.run.status, stats["reused"]) == ("succeeded", 1)


async def test_a_run_that_failed_is_reused_and_a_rerun_that_failed_too(
    run_env: RunEnvironment, silent: RegisteredSource, toy_api: "ToyApi"
) -> None:
    """W54: a run that ends by an error is always judged. Run 1 stages A and fails, run 2
    reuses it, adds B and fails, and run 3 reuses run 2, which holds both."""

    async def fails_after(*names: str, reuse: int | None) -> tuple[int, dict[str, Any]]:
        toy_api.items.clear()
        for name in names:
            _add(toy_api, name)
        toy_api.withdraw("X")  # discovery breaks off: this source declares no withdrawals
        toy_api.requests.clear()
        stats: dict[str, Any] = {}
        if reuse is None:
            outcome = await run_pipeline(
                run_env, silent, kind=RunKind.BACKFILL, window=WINDOW, route="all"
            )
        else:
            outcome, stats = await rerun_reusing(run_env, silent, reuse, window=WINDOW, route="all")
        row = await _run(run_env, outcome.run.run_id)
        assert (row.status, row.verdict) == (RunStatus.FAILED, RunVerdict.QUARANTINED)
        return row.id, stats

    first, _ = await fails_after("A", reuse=None)
    second, stats = await fails_after("A", "B", reuse=first)
    assert (stats["reused"], _asked(toy_api)) == (1, ["B"])
    toy_api.items.pop()
    _add(toy_api, "C")
    toy_api.requests.clear()

    third, stats = await rerun_reusing(run_env, silent, second, window=WINDOW, route="all")

    assert (stats["of_run"], stats["reused"], _asked(toy_api)) == (second, 2, ["C"])
    assert third.publish.verdict is RunVerdict.PUBLISHABLE, third.publish.reason
    assert set(await _staged(run_env, third.run.run_id)) == {A, B, C}
    assert set(await _staged(run_env, first)) == {A}  # an older run's rows stay


async def test_after_a_rerun_that_failed_the_first_run_is_reused_again(
    run_env: RunEnvironment, silent: RegisteredSource, toy_api: "ToyApi"
) -> None:
    _add(toy_api, "A")
    dead = await _dead_run(run_env, silent)
    toy_api.withdraw("B")  # discovery breaks off: this source declares no withdrawals
    failed, _ = await rerun_reusing(run_env, silent, dead, window=WINDOW, route="all")
    assert (failed.run.status, failed.publish.verdict) == ("failed", RunVerdict.QUARANTINED)
    toy_api.items.pop()

    outcome, stats = await rerun_reusing(run_env, silent, dead, window=WINDOW, route="all")

    assert outcome.publish.verdict is RunVerdict.PUBLISHABLE, outcome.publish.reason
    assert (stats["of_run"], stats["reused"], stats["fetched"]) == (dead, 1, {})


async def test_a_run_still_alive_is_refused_by_its_lock(
    run_env: RunEnvironment, dated: RegisteredSource, toy_api: "ToyApi"
) -> None:
    _add(toy_api, "A")
    dead = await _dead_run(run_env, dated)
    source_id = (await _run(run_env, dead)).source_id
    async with source_lock(run_env.engine, source_id, "toy_source"):
        with pytest.raises(ReuseRefusedError, match="is still going"):
            await rerun_reusing(run_env, dated, dead, window=WINDOW, route="all")
        await _set(run_env, dead, status=RunStatus.FAILED)  # another run of the source goes
        with pytest.raises(SourceBusyError):
            await rerun_reusing(run_env, dated, dead, window=WINDOW, route="all")
    assert await _count_runs(run_env) == 1


async def test_a_source_whose_fetch_reads_companion_files_is_refused(
    run_env: RunEnvironment, dated: RegisteredSource, toy_api: "ToyApi"
) -> None:
    _add(toy_api, "A")
    dead = await _dead_run(run_env, dated)

    class Companion(dated.collector_class):  # type: ignore[misc,name-defined]
        async def fetch(self, ref: DocRef) -> RawSnapshot:  # nl_op's shape
            raw: RawSnapshot = await super().fetch(ref)
            return raw

    with pytest.raises(ReuseRefusedError, match="reads more than the document"):
        await rerun_reusing(
            run_env,
            replace(dated, collector_class=Companion),
            dead,
            window=WINDOW,
            route="all",
        )


async def test_a_run_judged_after_the_first_check_fails_the_rerun(
    run_env: RunEnvironment,
    dated: RegisteredSource,
    toy_api: "ToyApi",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _add(toy_api, "A")
    dead = await _dead_run(run_env, dated)
    load = reuse.load_reuse

    async def load_then_judge(*args: Any, **kwargs: Any) -> Any:
        plan = await load(*args, **kwargs)
        await _set(run_env, dead, status=RunStatus.SUCCEEDED, verdict=RunVerdict.PUBLISHABLE)
        return plan

    monkeypatch.setattr(reuse, "load_reuse", load_then_judge)

    outcome, _ = await rerun_reusing(run_env, dated, dead, window=WINDOW, route="all")

    assert outcome.run.status == RunStatus.FAILED.value
    assert "is publishable" in (outcome.run.error or "")


# --- a source that never emits a withdrawal ------------------------------------------------ #


async def test_an_abandoned_later_run_blocks_a_reparse_unless_the_source_never_withdraws(
    run_env: RunEnvironment, silent: RegisteredSource, dated: RegisteredSource, toy_api: "ToyApi"
) -> None:
    _add(toy_api, "A")
    past = await _dead_run(run_env, dated)  # run 7
    later = await _dead_run(run_env, dated)  # run 16
    source_id = (await _run(run_env, past)).source_id
    days = ("2026-01-01", "2026-01-01")
    args = (run_env, "toy_source", past, source_id, days)
    waiting = rf"later run\(s\) {later} .*still running or recorded no"

    with pytest.raises(ReparseRefusedError, match=waiting):  # it may still be going
        await refuse_later_runs(*args, emits_withdrawals=False)
    await _set(run_env, later, status=RunStatus.FAILED, finished_at=datetime.now(UTC))
    await refuse_later_runs(*args, emits_withdrawals=False)
    with pytest.raises(ReparseRefusedError, match=waiting):
        await refuse_later_runs(*args)
    await _set(run_env, later, stats={"withdrawn": 1})  # the declaration was untrue
    with pytest.raises(ReparseRefusedError, match="withdrew works"):
        await refuse_later_runs(*args, emits_withdrawals=False)


async def test_a_failed_document_is_reparsed_after_a_later_run_of_such_a_source_died(
    run_env: RunEnvironment,
    silent: RegisteredSource,
    dated: RegisteredSource,
    toy_api: "ToyApi",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """eu_cellar's run 7, after run 16: through both checks, before and under the lock."""
    _add(toy_api, "A")
    with monkeypatch.context() as patch:
        patch.setattr(silent.collector_class, "parse", _refuse_to_parse)
        past = (
            await run_pipeline(run_env, silent, kind=RunKind.BACKFILL, window=WINDOW, route="all")
        ).run
    assert (past.status, past.parsed, past.failed) == ("succeeded", 0, 1)
    later = await _dead_run(run_env, silent)
    await _set(run_env, later, status=RunStatus.FAILED, finished_at=datetime.now(UTC))

    with pytest.raises(ReparseRefusedError, match="still running or recorded no"):
        await reparse_run(run_env, dated, past.run_id)
    outcome = await reparse_run(run_env, silent, past.run_id)

    assert (outcome.run.status, outcome.run.error) == ("succeeded", None)
    assert (outcome.run.parsed, outcome.run.failed) == (1, 0)


async def test_a_withdrawal_from_a_source_that_declares_none_fails_the_run(
    run_env: RunEnvironment, silent: RegisteredSource, toy_api: "ToyApi"
) -> None:
    _add(toy_api, "A")
    toy_api.withdraw("B")

    outcome = await run_source(
        run_env,
        silent,
        kind=RunKind.BACKFILL,
        window=WINDOW,
        route="all",
        sink=StagingSink(run_env.session_factory),
    )

    assert outcome.status == RunStatus.FAILED.value
    assert "toy_source declares that it never withdraws" in (outcome.error or "")
    assert outcome.withdrawn == 1  # counted, so a later re-parse still refuses
    assert list(await _staged(run_env, outcome.run_id)) == [A]


def test_which_sources_declare_that_they_never_withdraw() -> None:
    declared = {
        path.name: load_source_package(path).collector_class.emits_withdrawals
        for path in sorted(EU_PACKAGE.parent.iterdir())
        if (path / "source.toml").is_file() and not path.name.startswith("_")
    }
    assert declared == {
        "eu_cellar": False,
        "nl_bwb": True,
        "nl_op": True,
        "uk_fca_handbook": False,
        "uk_govuk": False,
    }


# --- progress --------------------------------------------------------------------------------- #


async def test_a_line_says_how_far_the_run_is(
    run_env: RunEnvironment,
    dated: RegisteredSource,
    toy_api: "ToyApi",
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    for name in ("A", "B"):
        _add(toy_api, name)
    dead = await _dead_run(run_env, dated)
    for name in ("C", "D", "E"):
        _add(toy_api, name)
    toy_api.statuses["C"] = 404
    toy_api.items.insert(2, toy_api.items[1])  # B twice: one line, not two
    monkeypatch.setattr(service, "PROGRESS_EVERY", 2)
    caplog.set_level(logging.INFO, logger="lawc.runs")

    outcome, _ = await rerun_reusing(run_env, dated, dead, window=WINDOW, route="all")

    lines = [r for r in caplog.records if r.getMessage().startswith("progress:")]
    assert [r.getMessage() for r in lines] == [
        "progress: 2 discovered, 2 files (2 reused), 2 parsed, 0 failed",
        "progress: 4 discovered, 3 files (2 reused), 3 parsed, 1 failed (fetch 1)",
    ]
    assert {vars(r)["run_id"] for r in lines} == {outcome.run.run_id}


# --- eu_cellar's own references ---------------------------------------------------------------- #

NOTICE = "642e787c-f503-11f1-a9c0-01aa75ed71a1"
FMX, XHTML = "application/zip;mtype=fmx4", "application/xhtml+xml"


def _listing(source: RegisteredSource, ref: DocRef) -> RegisteredSource:
    """The source with a scripted backfill: this one reference, whatever the window."""

    class Listed(source.collector_class):  # type: ignore[misc,name-defined]
        async def backfill(
            self, start: date, end: date, *, route: str | None = None
        ) -> AsyncIterator[DocRef]:
            yield ref

    return replace(source, collector_class=Listed)


def _eu_ref(formats: tuple[str, ...]) -> DocRef:
    meta = json.loads((EU_PACKAGE / "fixtures/oj_c_notice_en.meta.json").read_text("utf-8"))["ref"]
    hints = {**meta["hints"], "format": formats[0], "formats": list(formats)}
    return DocRef.model_validate(
        {
            **meta,
            "accept": FMX if formats[0] == "fmx4" else XHTML,
            "route": "sparql-acts-in-force",
            "source_modified": MONDAY,
            "hints": hints,
        }
    )


@pytest.mark.parametrize(
    ("formats", "served", "reused"),
    [
        (("fmx4", "xhtml"), "fmx4", True),
        (("xhtml",), "xhtml", True),
        (("fmx4", "xhtml"), "xhtml", False),  # run N fell back: ask for Formex again
    ],
    ids=["formex", "xhtml", "fell-back"],
)
async def test_an_eu_document_reused_is_staged_as_one_fetched(
    run_env: RunEnvironment, formats: tuple[str, ...], served: str, reused: bool
) -> None:
    names = {"fmx4": "oj_c_notice_en.raw.zip", "xhtml": "oj_c_notice_xhtml.raw.xhtml"}
    body = (EU_PACKAGE / "fixtures" / names[served]).read_bytes()
    wanted = FMX if served == "fmx4" else XHTML
    asked: list[str] = []

    def answer(request: httpx2.Request) -> httpx2.Response:
        asked.append(request.headers["accept"])
        if request.headers["accept"] != wanted:
            return httpx2.Response(404)
        return httpx2.Response(200, content=body, headers={"Content-Type": wanted})

    run_env.transport, run_env.clock = httpx2.MockTransport(answer), ManualClock()
    source = _listing(load_source_package(EU_PACKAGE), _eu_ref(formats))
    expression = f"{NOTICE}.en"
    dead = (
        await run_source(
            run_env,
            source,
            kind=RunKind.BACKFILL,
            window=WINDOW,
            route="sparql-acts-in-force",
            sink=StagingSink(run_env.session_factory),
        )
    ).run_id
    await _set(run_env, dead, status=RunStatus.RUNNING, finished_at=None, stats={})
    first = (await _staged(run_env, dead))[expression]
    asked.clear()

    outcome, stats = await rerun_reusing(
        run_env, source, dead, window=WINDOW, route="sparql-acts-in-force"
    )

    again = (await _staged(run_env, outcome.run.run_id))[expression]
    if reused:
        assert (asked, stats["reused"], stats["fetched"]) == ([], 1, {})
        assert again.document == first.document
    else:
        assert asked == [FMX, XHTML]
        assert (stats["reused"], stats["fetched"]) == (0, {"other_format": 1})
        assert again.document is not None and first.document is not None
        for document in (again.document, first.document):
            document["expression"].pop("retrieved_at")
        assert again.document == first.document
    assert again.ref == first.ref
    assert DocRef.model_validate(again.ref).kind is DocRefKind.DOCUMENT
