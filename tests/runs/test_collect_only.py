"""A source that only keeps daily copies, and the reading of them later (W4).

docs/collectors.md §6.6 and §6.7. The portal serves only today's text, so a change between two
copies is lost for good. The copies are kept now, and the reader comes weeks later.
"""

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Callable, Coroutine
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any

import httpx2
import pytest
from procrastinate.jobs import Job
from prometheus_client import CollectorRegistry
from sqlalchemy import func, insert, select, text
from sqlalchemy.exc import IntegrityError

from lawc.blobstore import InMemoryBlobStore
from lawc.collectors.registry import RegisteredSource, Registry
from lawc.config import Settings
from lawc.db.models import (
    ChangeEvent,
    Expression,
    FetchState,
    RawSnapshot,
    Run,
    RunKind,
    RunStatus,
    RunVerdict,
    Tombstone,
)
from lawc.db.models.copies import FetchCopy
from lawc.db.models.healer import Incident
from lawc.db.models.staging import StagedItem, StagedItemKind
from lawc.health import HealthEvaluator, HealthMetrics
from lawc.pipeline import release_run, run_pipeline
from lawc.pipeline.errors import ReleaseRefusedError
from lawc.pipeline.service import republish_run
from lawc.pipeline.verdicts import default_verdict_provider
from lawc.runs.cancel import CancelRefusedError, cancel_run
from lawc.runs.close import CloseRefusedError, close_run
from lawc.runs.collect_only import CollectOnlyError, collect
from lawc.runs.copies import answers_of, copies_of
from lawc.runs.jobs import (
    QUEUE,
    RUN_TASK,
    STALLED_TASK,
    TRIAGE_QUEUE,
    Maintenance,
    RunApp,
    conninfo_from_url,
    create_app,
    defer_publish,
    defer_run,
    find_dead_publishes,
)
from lawc.runs.read_copies import CopyRead, ReadRefusedError, read_copy
from lawc.runs.reparse import ReparseRefusedError, VirtualClock, reparse_run
from lawc.runs.service import RunEnvironment, ensure_source, run_source

if TYPE_CHECKING:
    from tests.runs.conftest import ToyApi

OVERLAP = timedelta(hours=48)
Handler = Callable[[httpx2.Request], Coroutine[None, None, httpx2.Response]]


class KilledError(BaseException):
    """Ends a run as a killed process does: no `except` of the run sees it, so its row stays
    `running`, without counts."""


def copying(source: RegisteredSource, *, on: bool = True) -> RegisteredSource:
    return replace(source, config=source.config.model_copy(update={"collect_only": on}))


def through(env: RunEnvironment, handler: Handler) -> RunEnvironment:
    """The environment with `handler` as the portal, and a clock that makes a wait cost nothing."""
    return replace(env, transport=httpx2.MockTransport(handler), clock=VirtualClock())


def edition(native_id: str, day: str, words: str) -> bytes:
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


async def rows(env: RunEnvironment, run_id: int | None = None) -> list[FetchCopy]:
    query = select(FetchCopy).order_by(FetchCopy.run_id, FetchCopy.request_key)
    if run_id is not None:
        query = query.where(FetchCopy.run_id == run_id)
    async with env.session_factory() as session:
        return list(await session.scalars(query))


def answers(found: list[FetchCopy]) -> dict[str, tuple[str, int | None]]:
    """The last part of each request's address, with its outcome and status."""
    return {
        row.request_key.split("?")[0].rsplit("/", 1)[-1]: (row.outcome.value, row.status)
        for row in found
    }


async def run_row(env: RunEnvironment, run_id: int) -> Run:
    async with env.session_factory() as session:
        return await session.get_one(Run, run_id)


async def newest(env: RunEnvironment) -> Run:
    async with env.session_factory() as session:
        run = await session.scalar(select(Run).order_by(Run.id.desc()).limit(1))
    assert run is not None
    return run


async def count(env: RunEnvironment, model: Any) -> int:
    async with env.session_factory() as session:
        return await session.scalar(select(func.count()).select_from(model)) or 0


async def days_ago(env: RunEnvironment, run_id: int, days: float) -> datetime:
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


@pytest.fixture
def source(toy: RegisteredSource) -> RegisteredSource:
    return copying(toy)


# --- one run ------------------------------------------------------------------------- #


async def test_a_run_keeps_each_answer_and_publishes_nothing(
    run_env: RunEnvironment,
    source: RegisteredSource,
    toy_api: "ToyApi",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read: list[str] = []

    def parse(self: object, raw: Any) -> None:
        read.append(raw.ref.native_id)

    monkeypatch.setattr(source.collector_class, "parse", parse)
    toy_api.add("A")
    toy_api.add("B")
    toy_api.statuses["B"] = 410
    toy_api.withdraw("C")

    outcome = await collect(run_env, source)

    run = await run_row(run_env, outcome.run.run_id)
    found = await rows(run_env)
    assert answers(found) == {
        "changes": ("ok", 200),
        "A.json": ("ok", 200),
        "B.json": ("gone", 410),
    }
    files = {row.request_key.rsplit("/")[-1]: row.raw_sha256 for row in found}
    assert files["B.json"] is None
    assert files["A.json"] is not None
    assert await run_env.blobstore.get(files["A.json"]) == toy_api.documents["A"]
    assert {row.media_type for row in found} == {"application/json", None}
    assert {row.run_id for row in found} == {run.id}

    assert outcome.complete
    assert (run.status, run.verdict, run.parsed_count) == (RunStatus.SUCCEEDED, None, 0)
    copies = run.stats["copies"]
    assert copies["complete"] is True
    assert copies["why"] == []
    assert (copies["requests"], copies["failed"], copies["without_file"]) == (3, 0, 1)
    assert copies["new_files"] == 2
    feed = await run_env.blobstore.get(files[next(key for key in files if "changes" in key)] or "")
    assert copies["new_bytes"] == len(feed) + len(toy_api.documents["A"])
    assert read == []
    for model in (StagedItem, Incident):
        assert await count(run_env, model) == 0


async def test_an_answer_that_did_not_change_has_a_row_too(
    run_env: RunEnvironment, source: RegisteredSource, toy_api: "ToyApi"
) -> None:
    toy_api.add("A")  # answers 304 the second time
    toy_api.etags["A"] = '"1"'
    toy_api.add("B")  # sends the same bytes again
    first = await collect(run_env, source)
    await days_ago(run_env, first.run.run_id, 1)
    second = await collect(run_env, source)

    before = {row.request_key: row for row in await rows(run_env, first.run.run_id)}
    again = {row.request_key: row for row in await rows(run_env, second.run.run_id)}
    a, b = (f"https://toy.example.test/docs/{name}.json" for name in "AB")
    assert (again[a].outcome.value, again[a].status) == ("not_modified", 304)
    assert (again[b].outcome.value, again[b].status) == ("ok", 200)
    assert again[a].raw_sha256 == before[a].raw_sha256
    assert again[b].raw_sha256 == before[b].raw_sha256
    assert second.copies["requests"] == 3
    # Only the list is new, as its address is another one and its bytes are the same: none is.
    assert (second.copies["new_files"], second.copies["new_bytes"]) == (0, 0)


@pytest.mark.parametrize(
    ("statuses", "kept"),
    [([200, 410], ("gone", 410)), ([200, 500], ("ok", 200)), ([500, 200], ("ok", 200))],
)
async def test_the_same_request_twice_has_one_row(
    run_env: RunEnvironment,
    source: RegisteredSource,
    toy_api: "ToyApi",
    statuses: list[int],
    kept: tuple[str, int],
) -> None:
    """The later answer counts, but a failed try never replaces an answer."""
    toy_api.add("A", version="A@1")
    toy_api.add("A", version="A@2")
    asked = 0

    async def handle(request: httpx2.Request) -> httpx2.Response:
        nonlocal asked
        if request.url.path == "/changes":
            return await toy_api.handle(request)
        status = statuses[min(asked // (1 if statuses[0] == 200 else 99), 1)]
        asked += 1
        if status == 500 and statuses[0] == 500 and asked > 3:
            status = 200
        return httpx2.Response(status, content=b"{}")

    outcome = await collect(through(run_env, handle), source)
    assert answers(await rows(run_env))["A.json"] == kept
    assert len(await rows(run_env)) == 2
    assert outcome.copies["failed"] == 0


# --- a complete copy -------------------------------------------------------------------- #

NO_FILE = [404, 406, 410]
FAILED = [500, 503, 400, 429, 401, 402, 403]


@pytest.mark.parametrize("status", [*NO_FILE, *FAILED])
async def test_which_answers_make_a_copy_complete(
    run_env: RunEnvironment, source: RegisteredSource, toy_api: "ToyApi", status: int
) -> None:
    toy_api.add("A")
    toy_api.statuses["A"] = status
    toy_api.add("B")
    outcome = await collect(through(run_env, toy_api.handle), source)
    assert outcome.complete is (status in NO_FILE)
    assert outcome.copies["failed"] == (0 if status in NO_FILE else 1)
    assert outcome.copies["without_file"] == (1 if status in NO_FILE else 0)
    assert bool(outcome.copies["why"]) is (status not in NO_FILE)
    assert answers(await rows(run_env))["A.json"][1] == status


async def test_no_answer_and_a_web_page_make_a_copy_incomplete(
    run_env: RunEnvironment, source: RegisteredSource, toy_api: "ToyApi"
) -> None:
    toy_api.add("A")
    toy_api.add("B")

    async def handle(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/docs/A.json":
            msg = "connection reset"
            raise httpx2.ConnectError(msg)
        if request.url.path == "/docs/B.json":
            page = (
                "<!doctype html><html><head><title>Maintenance</title></head><body>x</body></html>"
            )
            return httpx2.Response(200, text=page, headers={"Content-Type": "text/html"})
        return await toy_api.handle(request)

    outcome = await collect(through(run_env, handle), source)
    found = answers(await rows(run_env))
    assert found["A.json"] == ("error", None)
    assert found["B.json"][0] == "error"
    assert not outcome.complete
    assert outcome.copies["failed"] == 2
    assert "2 requests got no answer" in " ".join(outcome.copies["why"])


async def test_a_file_that_is_not_the_declared_one_makes_a_copy_incomplete(
    run_env: RunEnvironment, source: RegisteredSource, toy_api: "ToyApi"
) -> None:
    toy_api.add("A", sha256="0" * 64)
    outcome = await collect(run_env, source)
    assert not outcome.complete
    assert outcome.copies["failed"] == 0
    assert "1 document failed (hash_mismatch 1)" in " ".join(outcome.copies["why"])


async def test_a_list_without_an_answer_makes_a_copy_incomplete(
    run_env: RunEnvironment, source: RegisteredSource, toy_api: "ToyApi"
) -> None:
    toy_api.feed_status = 500
    outcome = await collect(through(run_env, toy_api.handle), source)
    assert outcome.run.status == "failed"
    assert not outcome.complete
    assert "did not reach its end" in " ".join(outcome.copies["why"])


async def test_a_later_start_or_another_route_makes_a_copy_incomplete(
    run_env: RunEnvironment, source: RegisteredSource, toy_api: "ToyApi"
) -> None:
    toy_api.add("A")
    other = await collect(run_env, source, route="all")
    assert not other.complete
    assert "route" in " ".join(other.copies["why"])
    first = await collect(run_env, source)
    assert first.complete
    late = await collect(run_env, source, since=datetime.now(UTC))
    assert not late.complete
    assert "--since" in " ".join(late.copies["why"])
    early = await collect(run_env, source, since=datetime.now(UTC) - timedelta(days=9))
    assert early.complete


async def test_a_stopped_and_a_killed_run_are_not_complete(
    run_env: RunEnvironment, source: RegisteredSource, toy_api: "ToyApi"
) -> None:
    toy_api.add("A")
    for stop in (asyncio.CancelledError, KilledError):

        async def handle(
            request: httpx2.Request, stop: type[BaseException] = stop
        ) -> httpx2.Response:
            if request.url.path == "/docs/A.json":
                raise stop
            return await toy_api.handle(request)

        with pytest.raises(stop):
            await collect(through(run_env, handle), source)
        run = await newest(run_env)
        expected = RunStatus.CANCELLED if stop is asyncio.CancelledError else RunStatus.RUNNING
        assert run.status is expected
        assert "copies" in run.stats  # from its first moment on
        assert run.stats["copies"].get("complete") is not True
    async with run_env.session_factory() as session:
        assert not any(copy.complete for copy in await copies_of(session, source))


# --- where the next run starts -------------------------------------------------------------- #


async def _since(env: RunEnvironment, source: RegisteredSource) -> datetime:
    outcome = await collect(env, source)
    assert outcome.run.since is not None
    return outcome.run.since


async def test_the_next_run_starts_at_the_last_complete_copy(
    run_env: RunEnvironment, source: RegisteredSource, toy_api: "ToyApi"
) -> None:
    toy_api.add("A")
    first = await collect(run_env, source)
    began = await days_ago(run_env, first.run.run_id, 9)
    toy_api.statuses["A"] = 410
    toy_api.add("B")
    toy_api.statuses["B"] = 404
    assert await _since(run_env, source) == began - OVERLAP


async def test_a_copy_that_is_not_complete_does_not_move_the_start(
    run_env: RunEnvironment, source: RegisteredSource, toy_api: "ToyApi"
) -> None:
    toy_api.add("A")
    first = await collect(run_env, source)
    began = await days_ago(run_env, first.run.run_id, 9)
    toy_api.statuses["A"] = 400
    failed = await collect(run_env, source)
    assert not failed.complete
    await days_ago(run_env, failed.run.run_id, 5)
    assert await _since(run_env, source) == began - OVERLAP


async def test_a_switch_from_publishing_to_copying_and_back_leaves_no_gap(
    run_env: RunEnvironment, toy: RegisteredSource, source: RegisteredSource, toy_api: "ToyApi"
) -> None:
    toy_api.add("A")
    published = await run_pipeline(run_env, toy)
    began = await days_ago(run_env, published.run.run_id, 9)
    assert await count(run_env, FetchCopy) == 0
    copied = await collect(run_env, source)
    assert copied.run.since == began - OVERLAP
    assert copied.complete
    await days_ago(run_env, copied.run.run_id, 4)

    # Nobody read the copies, so publishing goes on from what was published.
    back = await run_pipeline(run_env, toy)
    assert back.run.since == began - OVERLAP
    later = await days_ago(run_env, back.run.run_id, 2)
    assert await _since(run_env, source) == later - OVERLAP


# --- going on with a run that died ------------------------------------------------------------ #


async def _killed_after(
    env: RunEnvironment, source: RegisteredSource, toy_api: "ToyApi", documents: int, **more: Any
) -> int:
    """A run whose process dies when it has asked for `documents` of them."""
    asked = 0

    async def handle(request: httpx2.Request) -> httpx2.Response:
        nonlocal asked
        if request.url.path.startswith("/docs/"):
            if asked == documents:
                raise KilledError
            asked += 1
        return await toy_api.handle(request)

    with pytest.raises(KilledError):
        await collect(through(env, handle), source, **more)
    return (await newest(env)).id


def _asked(toy_api: "ToyApi") -> list[str]:
    return [request.url.path for request in toy_api.requests]


async def test_a_run_goes_on_from_one_that_died_and_asks_nothing_again(
    run_env: RunEnvironment, source: RegisteredSource, toy_api: "ToyApi"
) -> None:
    for name in "ABCD":
        toy_api.add(name)
    toy_api.statuses["A"] = 410
    first = await _killed_after(run_env, source, toy_api, 1)
    second = await _killed_after(run_env, source, toy_api, 1)
    toy_api.requests.clear()
    outcome = await collect(run_env, source)

    assert _asked(toy_api) == ["/changes", "/docs/C.json", "/docs/D.json"]
    assert outcome.complete
    assert outcome.copies["goes_on_from"] == [second, first]
    assert (outcome.copies["taken_over"], outcome.copies["without_file"]) == (2, 1)
    assert outcome.copies["requests"] == 3  # its own
    dead = await run_row(run_env, first)
    assert outcome.copies["began"] == dead.started_at.isoformat()
    assert dead.status is RunStatus.FAILED
    async with run_env.session_factory() as session:
        [*_, copy] = await copies_of(session, source)
        whole = await answers_of(session, copy.runs)
    assert copy.complete
    assert set(answers(whole)) == {"changes", "A.json", "B.json", "C.json", "D.json"}
    assert len(whole) == 5


async def test_the_start_after_a_copy_in_parts_is_that_of_its_first_part(
    run_env: RunEnvironment, source: RegisteredSource, toy_api: "ToyApi"
) -> None:
    """A first copy of days: what changed on its first day, after it was asked, is found."""
    toy_api.add("A")
    toy_api.add("B")
    dead = await _killed_after(run_env, source, toy_api, 1)
    began = await days_ago(run_env, dead, 4)
    whole = await collect(run_env, source)
    assert whole.copies["goes_on_from"] == [dead]
    assert whole.run.since == datetime.fromisoformat(
        (await run_row(run_env, dead)).stats["since"]
    )  # the same questions as the dead run's
    assert await _since(run_env, source) == began - OVERLAP


async def test_an_answer_of_yesterday_is_not_todays(
    run_env: RunEnvironment, source: RegisteredSource, toy_api: "ToyApi"
) -> None:
    toy_api.add("A")
    toy_api.add("B")
    assert (await collect(run_env, source)).complete
    dead = await _killed_after(run_env, source, toy_api, 1)
    await days_ago(run_env, dead, 1)
    outcome = await collect(run_env, source)
    assert outcome.copies["goes_on_from"] == []
    assert outcome.copies["requests"] == 3


async def test_a_first_copy_that_reached_its_end_is_asked_anew_the_next_day(
    run_env: RunEnvironment, source: RegisteredSource, toy_api: "ToyApi"
) -> None:
    """Otherwise one document that always fails would keep the others' old answers for ever."""
    toy_api.add("A")
    toy_api.add("B")
    toy_api.statuses["B"] = 400
    first = await collect(run_env, source)
    same_day = await collect(run_env, source)
    assert same_day.copies["goes_on_from"] == [first.run.run_id]
    assert (same_day.copies["taken_over"], same_day.copies["requests"]) == (1, 2)
    for run_id in (first.run.run_id, same_day.run.run_id):
        await days_ago(run_env, run_id, 1)
    next_day = await collect(run_env, source)
    assert next_day.copies["goes_on_from"] == []
    assert next_day.copies["requests"] == 3


@pytest.mark.parametrize("damaged", [False, True])
async def test_a_file_that_the_store_lost_is_asked_for_again(
    run_env: RunEnvironment,
    source: RegisteredSource,
    toy_api: "ToyApi",
    blobstore: InMemoryBlobStore,
    damaged: bool,
) -> None:
    toy_api.add("A")
    toy_api.add("B")
    dead = await _killed_after(run_env, source, toy_api, 1)
    [file] = [row.raw_sha256 for row in await rows(run_env, dead) if "A.json" in row.request_key]
    assert file is not None
    if damaged:
        blobstore.corrupt(file, b"?")
    else:
        del blobstore._objects[blobstore.key_for(file)]
    toy_api.requests.clear()
    outcome = await collect(run_env, source)
    assert _asked(toy_api) == ["/changes", "/docs/A.json", "/docs/B.json"]
    assert outcome.copies["taken_over"] == 0
    assert outcome.complete


async def test_a_person_can_name_the_run_to_go_on_from(
    run_env: RunEnvironment, toy: RegisteredSource, source: RegisteredSource, toy_api: "ToyApi"
) -> None:
    toy_api.add("A")
    toy_api.add("B")
    whole = await collect(run_env, source)
    dead = await _killed_after(run_env, source, toy_api, 1)
    await days_ago(run_env, dead, 1)
    published = await run_pipeline(run_env, toy)
    for run_id, why in {
        999: "there is no run 999",
        whole.run.run_id: "its copy is complete",
        published.run.run_id: "kept no copies",
    }.items():
        with pytest.raises(CollectOnlyError, match=why):
            await collect(run_env, source, reuse_run=run_id)
    with pytest.raises(CollectOnlyError, match="route changes"):
        await collect(run_env, source, reuse_run=dead, route="all")
    outcome = await collect(run_env, source, reuse_run=dead)
    assert outcome.copies["goes_on_from"] == [dead]
    assert outcome.copies["taken_over"] == 1


# --- refusals ---------------------------------------------------------------------------- #


async def test_the_pipeline_refuses_the_source_and_copying_refuses_any_other(
    run_env: RunEnvironment, toy: RegisteredSource, source: RegisteredSource
) -> None:
    with pytest.raises(ValueError, match="only keeps daily copies"):
        await run_pipeline(run_env, source)
    with pytest.raises(CollectOnlyError, match="collect_only"):
        await collect(run_env, toy)
    assert await count(run_env, Run) == 0


async def test_what_publishes_or_judges_a_run_refuses_one_that_kept_copies(
    run_env: RunEnvironment, source: RegisteredSource, toy_api: "ToyApi"
) -> None:
    toy_api.add("A")
    run_id = (await collect(run_env, source)).run.run_id
    sessions = run_env.session_factory
    with pytest.raises(ReleaseRefusedError, match=r"kept daily copies.*lawc read-copies"):
        await release_run(sessions, run_id)
    with pytest.raises(ReparseRefusedError, match=r"kept daily copies.*lawc read-copies"):
        await reparse_run(run_env, source, run_id)
    with pytest.raises(CancelRefusedError, match="kept daily copies"):
        await cancel_run(run_env.engine, sessions, run_id)
    with pytest.raises(CloseRefusedError, match="copy is complete"):
        await close_run(run_env.engine, sessions, run_id, reason="x")
    assert (await run_row(run_env, run_id)).status is RunStatus.SUCCEEDED

    toy_api.statuses["A"] = 400
    broken = (await collect(run_env, source)).run.run_id
    await close_run(run_env.engine, sessions, broken, reason="seen")
    assert (await run_row(run_env, broken)).stats["closed"]["reason"] == "seen"


async def test_a_file_that_a_copy_names_keeps_its_row(
    run_env: RunEnvironment, source: RegisteredSource, toy_api: "ToyApi"
) -> None:
    await collect(run_env, source)
    with pytest.raises(IntegrityError, match="fk_fetch_copy"):
        async with run_env.session_factory.begin() as session:
            await session.execute(text("DELETE FROM fetch_state"))
            await session.execute(text("DELETE FROM raw_snapshot"))


async def test_runs_that_publish_write_no_copies(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    toy_api.add("A")
    outcome = await run_pipeline(run_env, toy)
    assert outcome.publish.published
    await run_source(run_env, toy, kind=RunKind.BACKFILL, window=(date(2026, 1, 1),) * 2)
    assert await count(run_env, FetchCopy) == 0
    assert await count(run_env, RawSnapshot) > 0
    assert "copies" not in (await run_row(run_env, outcome.run.run_id)).stats


# --- the worker -------------------------------------------------------------------------- #


@pytest.fixture
async def app(
    fresh_database_url: str, run_env: RunEnvironment, source: RegisteredSource
) -> AsyncIterator[RunApp]:
    enabled = source.config.model_copy(update={"enabled": True})
    app = create_app(
        conninfo=conninfo_from_url(fresh_database_url),
        registry=Registry([replace(source, config=enabled)]),
        environment=lambda: run_env,
        verdicts=HealthEvaluator(metrics=HealthMetrics(CollectorRegistry())),
        maintenance=Maintenance(
            settings=Settings(_env_file=None), sessions=run_env.session_factory
        ),
    )
    async with app.open_async():
        yield app


async def _work(app: RunApp, *queues: str) -> None:
    await app.run_worker_async(
        queues=list(queues), wait=False, install_signal_handlers=False, listen_notify=False
    )


async def _waiting(app: RunApp) -> list[Job]:
    jobs = await app.job_manager.list_jobs_async(status="todo")
    return [job for job in jobs if job.task_name == RUN_TASK]


async def test_the_worker_copies_and_nothing_publishes_the_run_afterwards(
    app: RunApp, run_env: RunEnvironment, toy_api: "ToyApi"
) -> None:
    toy_api.add("A")
    await defer_run(app, "toy_source", kind=RunKind.SCHEDULED)
    await _work(app, QUEUE)
    run = await newest(run_env)
    assert run.kind is RunKind.SCHEDULED
    assert run.stats["copies"]["complete"] is True
    assert await _waiting(app) == []

    # Even with a staged item, which the sweep looks for, and with a job queued by hand.
    async with run_env.session_factory.begin() as session:
        await session.execute(
            insert(StagedItem).values(
                run_id=run.id, kind=StagedItemKind.WITHDRAWAL, native_id="x", ref={}
            )
        )
    found = await find_dead_publishes(
        run_env.session_factory, stalled_after=300, retention=timedelta(days=3)
    )
    assert found == []
    await app.tasks[STALLED_TASK].defer_async(timestamp=1_800_000_000)
    await _work(app, TRIAGE_QUEUE)
    await defer_publish(app, "toy_source", run.id)
    await _work(app, QUEUE)
    result = await republish_run(
        run_env,
        app.registry.get("toy_source"),
        run.id,
        provider=default_verdict_provider(),
        retention=timedelta(days=3),
    )
    assert result.status == "not_pending"
    after = await run_row(run_env, run.id)
    assert (after.verdict, after.status) == (None, RunStatus.SUCCEEDED)
    assert "publish_recoveries" not in after.stats
    assert await count(run_env, Incident) == 0


async def _tries(app: RunApp, env: RunEnvironment) -> list[float]:
    """Run the source until nothing waits; the delay before each new try, in minutes."""
    delays: list[float] = []
    await defer_run(app, "toy_source", kind=RunKind.SCHEDULED)
    for _ in range(9):
        await _work(app, QUEUE)
        waiting = await _waiting(app)
        if not waiting:
            return delays
        [job] = waiting
        assert job.scheduled_at is not None
        delays.append((job.scheduled_at - datetime.now(UTC)).total_seconds() / 60)
        async with env.session_factory.begin() as session:
            await session.execute(text("UPDATE procrastinate_jobs SET scheduled_at = NULL"))
    msg = "it never stops"
    raise AssertionError(msg)


@pytest.fixture
def at_noon(monkeypatch: pytest.MonkeyPatch) -> None:
    """The tries of a day do not depend on when the test runs."""
    monkeypatch.setattr(
        "lawc.runs.collect_only.same_day", lambda source, now, later: True, raising=True
    )


@pytest.mark.usefixtures("at_noon")
async def test_an_incomplete_copy_is_tried_again_three_times_and_opens_no_incident(
    app: RunApp, run_env: RunEnvironment, toy_api: "ToyApi"
) -> None:
    toy_api.add("A")
    toy_api.add("B")
    toy_api.statuses["A"] = 400
    delays = await _tries(app, run_env)
    assert [round(delay) for delay in delays] == [5, 10, 20]
    assert await count(run_env, Run) == 4
    assert _asked(toy_api).count("/docs/B.json") == 1  # each try goes on from the one before
    assert _asked(toy_api).count("/docs/A.json") == 4
    assert await count(run_env, Incident) == 0
    runs = await count(run_env, Run)
    toy_api.statuses.clear()
    assert await _tries(app, run_env) == []
    assert (await newest(run_env)).stats["copies"]["complete"] is True
    assert await count(run_env, Run) == runs + 1


@pytest.mark.usefixtures("at_noon")
async def test_after_a_refusal_nothing_is_tried_again(
    app: RunApp, run_env: RunEnvironment, toy_api: "ToyApi"
) -> None:
    toy_api.add("A")
    toy_api.statuses["A"] = 403
    assert await _tries(app, run_env) == []
    run = await newest(run_env)
    assert run.status is RunStatus.FAILED
    assert run.stats["closed_host"] == "toy.example.test"
    # And while the portal is closed a run asks nothing.
    toy_api.requests.clear()
    assert await _tries(app, run_env) == []
    assert toy_api.requests == []
    assert await count(run_env, Incident) == 0


@pytest.mark.parametrize(
    ("now", "later", "same"),
    [
        ("2026-12-29T22:40+00:00", "2026-12-29T22:59+00:00", True),
        ("2026-12-29T22:40+00:00", "2026-12-29T23:00+00:00", False),  # 00:00 in Amsterdam
    ],
)
def test_a_try_is_made_on_the_same_day_of_the_source(
    source: RegisteredSource, now: str, later: str, same: bool
) -> None:
    from lawc.runs.collect_only import same_day

    times = (datetime.fromisoformat(now), datetime.fromisoformat(later))
    assert same_day(source, *times) is same


async def test_a_stopping_worker_queues_the_copy_again(
    app: RunApp, run_env: RunEnvironment, toy_api: "ToyApi"
) -> None:
    """A deploy: the next worker goes on, and the stopped run is no failed try."""
    toy_api.add("A")
    toy_api.add("B")
    at_b = asyncio.Event()

    async def handle(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/docs/B.json":
            at_b.set()
            await asyncio.Event().wait()
        return await toy_api.handle(request)

    portal, run_env.transport = run_env.transport, httpx2.MockTransport(handle)
    await defer_run(app, "toy_source", kind=RunKind.SCHEDULED)
    worker = asyncio.create_task(
        app.run_worker_async(
            queues=[QUEUE],
            wait=False,
            install_signal_handlers=False,
            listen_notify=False,
            shutdown_graceful_timeout=0,
        )
    )
    await asyncio.wait_for(at_b.wait(), 10)
    worker.cancel()
    with pytest.raises(asyncio.CancelledError):
        await worker
    stopped = await newest(run_env)
    assert stopped.status is RunStatus.CANCELLED
    [job] = await _waiting(app)
    assert job.scheduled_at is None
    run_env.transport = portal
    await _work(app, QUEUE)
    run = await newest(run_env)
    assert run.stats["copies"]["complete"] is True
    assert run.stats["copies"]["goes_on_from"] == [stopped.id]
    assert _asked(toy_api).count("/docs/A.json") == 1


async def test_a_backfill_of_such_a_source_is_refused(
    app: RunApp, run_env: RunEnvironment, source: RegisteredSource, toy_api: "ToyApi"
) -> None:
    window = (date(2026, 1, 1), date(2026, 1, 2))
    await defer_run(app, "toy_source", kind=RunKind.BACKFILL, window=window)
    await _work(app, QUEUE)
    assert await count(run_env, Run) == 0
    with pytest.raises(CollectOnlyError, match="a backfill"):
        await collect(run_env, source, kind=RunKind.BACKFILL)


async def test_the_verdict_of_an_earlier_publishing_run_stays(
    run_env: RunEnvironment, toy: RegisteredSource, source: RegisteredSource, toy_api: "ToyApi"
) -> None:
    """A switch to copying leaves what was published, and no judged run changes."""
    toy_api.add("A")
    published = await run_pipeline(run_env, toy)
    await collect(run_env, source)
    async with run_env.session_factory() as session:
        judged = list(await session.scalars(select(Run.id).where(Run.verdict.is_not(None))))
    assert judged == [published.run.run_id]
    assert published.publish.verdict is RunVerdict.PUBLISHABLE


async def test_the_log_says_why_a_copy_is_not_complete(
    run_env: RunEnvironment,
    source: RegisteredSource,
    toy_api: "ToyApi",
    caplog: pytest.LogCaptureFixture,
) -> None:
    await ensure_source(run_env, source)
    toy_api.add("A")
    toy_api.statuses["A"] = 400
    with caplog.at_level(logging.WARNING, logger="lawc.runs"):
        outcome = await collect(run_env, source)
    [line] = [r.getMessage() for r in caplog.records if "copy" in r.getMessage()]
    assert f"run {outcome.run.run_id}" in line
    assert "1 request got no answer" in line


# --- reading the copies later --------------------------------------------------------------- #


@pytest.fixture
async def two_days(
    run_env: RunEnvironment, source: RegisteredSource, toy_api: "ToyApi"
) -> tuple[int, int]:
    """The copies of two days: on the second, A reads differently and B is unchanged."""
    toy_api.add("A", edition("A", "2026-01-01", "Eerst."))
    toy_api.add("B")
    first = await collect(run_env, source)
    await days_ago(run_env, first.run.run_id, 2)
    toy_api.documents["A"] = edition("A", "2026-02-01", "Later.")
    second = await collect(run_env, source)
    await days_ago(run_env, second.run.run_id, 1)
    toy_api.requests.clear()
    return first.run.run_id, second.run.run_id


def _day(source: RegisteredSource, at: datetime) -> date:
    from zoneinfo import ZoneInfo

    return at.astimezone(ZoneInfo(source.config.schedule.timezone)).date()


async def _versions(env: RunEnvironment) -> dict[str | None, datetime]:
    """When each version was first seen."""
    async with env.session_factory() as session:
        found = await session.execute(select(Expression.native_id, Expression.observed_at))
        return {name: at for name, at in found}


async def test_the_copies_of_two_days_become_two_versions_without_a_request(
    run_env: RunEnvironment,
    source: RegisteredSource,
    toy_api: "ToyApi",
    two_days: tuple[int, int],
    real_network: list[httpx2.Request],
) -> None:
    states = await count(run_env, FetchState)
    files, kept = await count(run_env, RawSnapshot), await count(run_env, FetchCopy)
    first, second = [await read_copy(run_env, source) for _ in range(2)]

    assert [read.copy.run_id for read in (first, second)] == list(two_days)
    assert [read.left for read in (first, second)] == [1, 0]
    for read, run_id in zip((first, second), two_days, strict=True):
        assert read.outcome.publish.verdict is RunVerdict.PUBLISHABLE
        run = await run_row(run_env, read.outcome.run.run_id)
        began = (await run_row(run_env, run_id)).started_at
        assert run.stats["read_copies"]["run"] == run_id
        assert run.stats["read_copies"]["day"] == _day(source, began).isoformat()
        assert read.copy.day == _day(source, began)
    asked = {
        row.request_key.rsplit("/")[-1]: row.fetched_at for row in await rows(run_env, two_days[0])
    }
    again = {
        row.request_key.rsplit("/")[-1]: row.fetched_at for row in await rows(run_env, two_days[1])
    }
    seen = await _versions(run_env)
    assert set(seen) == {"A@2026-01-01", "A@2026-02-01", "B@2026-01-01"}
    assert seen["A@2026-01-01"] == asked["A.json"]
    assert seen["A@2026-02-01"] == again["A.json"]
    assert seen["B@2026-01-01"] == asked["B.json"]  # the second copy has the same text
    async with run_env.session_factory() as session:
        events = list(await session.scalars(select(ChangeEvent).order_by(ChangeEvent.id)))
    assert [event.kind.value for event in events] == ["added", "added", "modified"]
    assert (toy_api.requests, real_network) == ([], [])
    assert await count(run_env, FetchState) == states
    assert (await count(run_env, RawSnapshot), await count(run_env, FetchCopy)) == (files, kept)
    with pytest.raises(ReadRefusedError, match="every copy of toy_source is read"):
        await read_copy(run_env, source)


async def test_day_two_is_not_read_before_day_one(
    run_env: RunEnvironment, source: RegisteredSource, two_days: tuple[int, int]
) -> None:
    days = [_day(source, (await run_row(run_env, run_id)).started_at) for run_id in two_days]
    runs = await count(run_env, Run)
    with pytest.raises(ReadRefusedError, match=f"{days[0]}.*--skip-earlier"):
        await read_copy(run_env, source, day=days[1])
    assert await count(run_env, Run) == runs
    assert await count(run_env, Expression) == 0

    read = await read_copy(run_env, source, day=days[1], skip_earlier=True)
    assert read.copy.run_id == two_days[1]
    with pytest.raises(ReadRefusedError, match="after newer ones"):
        await read_copy(run_env, source, day=days[0])
    assert set(await _versions(run_env)) == {"A@2026-02-01", "B@2026-01-01"}


async def test_two_copies_of_one_day_are_both_read(
    run_env: RunEnvironment, source: RegisteredSource, toy_api: "ToyApi"
) -> None:
    """The second run of a day can list other documents than the first."""
    toy_api.add("A")
    first = await collect(run_env, source)
    toy_api.items.clear()
    toy_api.add("B")
    second = await collect(run_env, source)
    for run_id in (first.run.run_id, second.run.run_id):
        began = await days_ago(run_env, run_id, 1)
    day = _day(source, began)
    reads = [await read_copy(run_env, source, day=day) for _ in range(2)]
    assert [read.copy.run_id for read in reads] == [first.run.run_id, second.run.run_id]
    assert set(await _versions(run_env)) == {"A@2026-01-01", "B@2026-01-01"}


async def test_a_copy_in_parts_is_read_as_one(
    run_env: RunEnvironment, source: RegisteredSource, toy_api: "ToyApi"
) -> None:
    for name in "ABC":
        toy_api.add(name)
    dead = await _killed_after(run_env, source, toy_api, 1)
    began = await days_ago(run_env, dead, 2)
    whole = await collect(run_env, source)
    toy_api.requests.clear()
    read = await read_copy(run_env, source)
    assert (read.copy.run_id, read.left) == (whole.run.run_id, 0)
    assert read.copy.runs == (whole.run.run_id, dead)
    seen = await _versions(run_env)
    assert set(seen) == {"A@2026-01-01", "B@2026-01-01", "C@2026-01-01"}
    assert seen["A@2026-01-01"] < began + timedelta(days=1) < seen["B@2026-01-01"]
    assert toy_api.requests == []


async def test_a_run_that_was_gone_on_from_is_not_read_twice_and_one_cut_short_never(
    run_env: RunEnvironment, source: RegisteredSource, toy_api: "ToyApi"
) -> None:
    toy_api.add("A")
    toy_api.add("B")
    toy_api.statuses["B"] = 400
    broken = await collect(run_env, source)
    toy_api.statuses.clear()
    whole = await collect(run_env, source)
    assert whole.copies["goes_on_from"] == [broken.run.run_id]
    cut = await _killed_after(run_env, source, toy_api, 1)
    read = await read_copy(run_env, source)
    assert (read.copy.run_id, read.left) == (whole.run.run_id, 0)
    assert cut not in read.copy.runs


async def test_a_copy_with_a_failed_document_can_be_read(
    run_env: RunEnvironment, source: RegisteredSource, toy_api: "ToyApi"
) -> None:
    """Otherwise one document that fails every day would make every day unreadable."""
    for number in range(12):
        toy_api.add(f"D{number}")
    toy_api.statuses["D0"] = 400
    toy_api.statuses["D1"] = 410
    assert not (await collect(run_env, source)).complete
    read = await read_copy(run_env, source)
    run = await run_row(run_env, read.outcome.run.run_id)
    assert (run.verdict, run.parsed_count, run.failed_count) == (RunVerdict.PUBLISHABLE, 10, 2)
    assert {entry["native_id"] for entry in run.stats["failed_documents"]} == {"D0", "D1"}


@pytest.mark.parametrize("what", ["document", "list"])
async def test_a_file_missing_from_the_store_is_a_named_failure(
    run_env: RunEnvironment,
    source: RegisteredSource,
    toy_api: "ToyApi",
    blobstore: InMemoryBlobStore,
    what: str,
) -> None:
    for number in range(12):
        toy_api.add(f"D{number}")
    outcome = await collect(run_env, source)
    wanted = "D3.json" if what == "document" else "/changes"
    [file] = [r.raw_sha256 for r in await rows(run_env) if wanted in r.request_key]
    assert file is not None
    del blobstore._objects[blobstore.key_for(file)]
    toy_api.requests.clear()
    read = await read_copy(run_env, source)
    assert toy_api.requests == []
    run = await run_row(run_env, read.outcome.run.run_id)
    if what == "document":
        [failed] = run.stats["failed_documents"]
        assert failed["native_id"] == "D3"
        assert file in failed["reason"]
        assert run.verdict is RunVerdict.PUBLISHABLE
    else:
        assert run.status is RunStatus.FAILED
        assert file in str(run.error)
        assert await count(run_env, Expression) == 0
        with pytest.raises(ReadRefusedError, match="--skip-earlier"):
            await _next_after(run_env, source, outcome.run.run_id)


async def _next_after(env: RunEnvironment, source: RegisteredSource, run_id: int) -> CopyRead:
    """Read the copy of today, after moving the one of `run_id` to yesterday."""
    await days_ago(env, run_id, 1)
    later = await collect(env, source)
    day = _day(source, (await run_row(env, later.run.run_id)).started_at)
    return await read_copy(env, source, day=day)


async def test_a_withdrawal_was_seen_when_the_copy_was_made(
    run_env: RunEnvironment, source: RegisteredSource, toy_api: "ToyApi"
) -> None:
    for name in "ABC":
        toy_api.add(name)
    first = await collect(run_env, source)
    await days_ago(run_env, first.run.run_id, 5)
    del toy_api.items[0]
    toy_api.withdraw("A")
    second = await collect(run_env, source)
    began = await days_ago(run_env, second.run.run_id, 3)
    for _ in range(2):
        await read_copy(run_env, source)
    async with run_env.session_factory() as session:
        [gone] = await session.scalars(select(Tombstone))
        events = list(await session.scalars(select(ChangeEvent).order_by(ChangeEvent.id)))
    assert abs(gone.withdrawn_at - began) < timedelta(minutes=5)
    assert [event.kind.value for event in events] == ["added"] * 3 + ["withdrawn"]


async def test_what_cannot_be_read_is_refused_with_the_reason(
    run_env: RunEnvironment, source: RegisteredSource, toy_api: "ToyApi"
) -> None:
    with pytest.raises(ReadRefusedError, match="toy_source has no copy"):
        await read_copy(run_env, source)
    toy_api.add("A")
    copied = await collect(run_env, source)
    day = _day(source, await days_ago(run_env, copied.run.run_id, 1))
    with pytest.raises(ReadRefusedError, match=f"no copy of 2026-01-05.*{day}"):
        await read_copy(run_env, source, day=date(2026, 1, 5))


async def test_a_held_reading_waits_for_a_person(
    run_env: RunEnvironment, source: RegisteredSource, toy_api: "ToyApi"
) -> None:
    for number in range(4):
        toy_api.add(f"D{number}", edition(f"D{number}", "2026-01-01", "Eerst."))
    first = await collect(run_env, source)
    await days_ago(run_env, first.run.run_id, 3)
    for number in range(4):
        toy_api.documents[f"D{number}"] = edition(f"D{number}", "2026-02-01", "Anders.")
    second = await collect(run_env, source)
    await days_ago(run_env, second.run.run_id, 2)
    await collect(run_env, source)
    await read_copy(run_env, source)
    held = await read_copy(run_env, source)
    assert held.outcome.publish.verdict is RunVerdict.HELD
    run_id = held.outcome.run.run_id
    with pytest.raises(ReadRefusedError, match=f"lawc release {run_id}"):
        await read_copy(run_env, source, skip_earlier=True)
    await release_run(run_env.session_factory, run_id)
    assert (await read_copy(run_env, source)).left == 0


async def test_publishing_goes_on_from_the_last_copy_read_and_ends_the_reading(
    run_env: RunEnvironment, toy: RegisteredSource, source: RegisteredSource, toy_api: "ToyApi"
) -> None:
    toy_api.add("A")
    first = await collect(run_env, source)
    began = await days_ago(run_env, first.run.run_id, 9)
    second = await collect(run_env, source)
    await days_ago(run_env, second.run.run_id, 8)
    await read_copy(run_env, source)
    published = await run_pipeline(run_env, toy)
    assert published.run.since == began - OVERLAP
    assert published.publish.published
    with pytest.raises(ReadRefusedError, match="after newer ones"):
        await read_copy(run_env, source, day=_day(source, second_began(second, 8)))


def second_began(outcome: Any, days: int) -> datetime:
    return datetime.fromisoformat(outcome.copies["began"]) - timedelta(days=days)


async def test_a_reading_is_a_run_like_any_other_for_the_sweep(
    run_env: RunEnvironment, source: RegisteredSource, toy_api: "ToyApi"
) -> None:
    """Its publish can die too, and then it has to be published again."""
    toy_api.add("A")
    await collect(run_env, source)
    read = await read_copy(run_env, source)
    run_id = read.outcome.run.run_id
    async with run_env.session_factory.begin() as session:
        await session.execute(text("UPDATE run SET verdict = NULL WHERE id = :id"), {"id": run_id})
    dead = await find_dead_publishes(
        run_env.session_factory, stalled_after=300, retention=timedelta(days=3)
    )
    assert [found.run_id for found in dead] == [run_id]
    with pytest.raises(ReadRefusedError, match=f"lawc publish {run_id}"):
        await read_copy(run_env, source)
    with pytest.raises(ReparseRefusedError, match="lawc read-copies"):
        await reparse_run(run_env, source, run_id)
