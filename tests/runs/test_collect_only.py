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
from zoneinfo import ZoneInfo

import httpx2
import pytest
from procrastinate.jobs import Job
from prometheus_client import CollectorRegistry
from sqlalchemy import func, insert, select, text
from sqlalchemy.exc import IntegrityError

from lawc.blobstore import InMemoryBlobStore
from lawc.collectors.base import BaseCollector, DocRef, SourceHttp
from lawc.collectors.base import RawSnapshot as RawFile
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
    Work,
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
from lawc.runs.collect_only import CollectOnlyError, NextTurn, collect, next_turn
from lawc.runs.copies import answers_of, copies_of, last_answers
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


def copying(source: RegisteredSource, *, on: bool = True, read: bool = True) -> RegisteredSource:
    """The source while it only keeps copies. With `read` they may be read as well."""
    changes = {"collect_only": on, "read_copies": on and read}
    return replace(source, config=source.config.model_copy(update=changes))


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


async def test_what_the_collector_found_missing_makes_a_copy_incomplete(
    run_env: RunEnvironment,
    source: RegisteredSource,
    toy_api: "ToyApi",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every request had its answer, but the list was too short (`BaseCollector.gaps`)."""
    toy_api.add("A")
    discover = source.collector_class.discover
    missing = ["the list is too short"]

    async def short(self: Any, since: datetime, *, route: str | None = None) -> Any:
        async for ref in discover(self, since, route=route):
            yield ref
        self.gaps.extend(missing)

    monkeypatch.setattr(source.collector_class, "discover", short)
    first = await collect(run_env, source)
    assert (first.run.status, first.complete) == (RunStatus.SUCCEEDED, False)
    assert first.copies["why"] == ["the list is too short"]
    missing.clear()
    second = await collect(run_env, source)
    assert (second.complete, second.copies["goes_on_from"]) == (True, [first.run.run_id])


@pytest.mark.parametrize("ends", [True, False])
async def test_what_the_collector_counted_stands_in_the_runs_row(
    run_env: RunEnvironment,
    source: RegisteredSource,
    toy_api: "ToyApi",
    monkeypatch: pytest.MonkeyPatch,
    ends: bool,
) -> None:
    """Also of a run that failed (`BaseCollector.counted`)."""
    toy_api.add("A")
    discover = source.collector_class.discover

    async def counting(self: Any, since: datetime, *, route: str | None = None) -> Any:
        self.counted = {"pictures": 0}
        async for ref in discover(self, since, route=route):
            yield ref
            self.counted["pictures"] += 2
        if not ends:
            msg = "broke off"
            raise ValueError(msg)

    monkeypatch.setattr(source.collector_class, "discover", counting)
    outcome = await collect(run_env, source)
    assert outcome.complete is ends
    assert (await run_row(run_env, outcome.run.run_id)).stats["counted"] == {"pictures": 2}


async def test_a_collector_that_counts_nothing_says_nothing(
    run_env: RunEnvironment, source: RegisteredSource, toy_api: "ToyApi"
) -> None:
    toy_api.add("A")
    outcome = await collect(run_env, source)
    assert "counted" not in (await run_row(run_env, outcome.run.run_id)).stats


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


@pytest.mark.parametrize("status", NO_FILE)
async def test_a_bot_check_is_no_answer_whatever_its_status(
    run_env: RunEnvironment, source: RegisteredSource, toy_api: "ToyApi", status: int
) -> None:
    toy_api.add("A")
    toy_api.add("B")

    async def handle(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/docs/A.json":
            page = "<html><head><title>Even geduld</title></head></html>"
            return httpx2.Response(status, text=page, headers={"Content-Type": "text/html"})
        return await toy_api.handle(request)

    outcome = await collect(through(run_env, handle), source)
    run = await run_row(run_env, outcome.run.run_id)
    assert answers(await rows(run_env))["A.json"] == ("blocked", status)
    assert not outcome.complete
    assert (outcome.copies["failed"], outcome.copies["without_file"]) == (1, 0)
    assert run.status is RunStatus.FAILED
    assert run.stats["closed_host"] == "toy.example.test"  # as after every refusal
    assert "/docs/B.json" not in _asked(toy_api)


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


async def _ask_late(env: RunEnvironment, source: RegisteredSource) -> tuple[int, datetime]:
    """A complete copy of three days ago, and a run by hand today that starts too late: its id,
    and the start that is due."""
    first = await collect(env, source)
    due = await days_ago(env, first.run.run_id, 3) - OVERLAP
    late = await collect(env, source, since=datetime.now(UTC) - timedelta(hours=1))
    assert late.copies["why"] == ["its --since is later than the start that was due"]
    return late.run.run_id, due


async def test_a_first_run_that_a_person_starts_late_is_no_first_copy(
    run_env: RunEnvironment, source: RegisteredSource, toy_api: "ToyApi"
) -> None:
    """Somebody tries a new source with `--since`. The next run starts as if it was never there."""
    toy_api.add("A")
    days = timedelta(days=source.config.schedule.initial_lookback_days)
    late = await collect(run_env, source, since=datetime.now(UTC) - timedelta(hours=1))
    assert late.copies["why"] == ["its --since is later than the start that was due"]
    assert (await run_row(run_env, late.run.run_id)).stats["starts_late"] is True
    outcome = await collect(run_env, source)
    assert outcome.complete
    assert outcome.copies["goes_on_from"] == []
    assert outcome.run.since is not None
    assert abs(datetime.now(UTC) - days - outcome.run.since) < timedelta(minutes=1)


async def test_an_earlier_start_by_hand_holds_until_the_first_copy_is_complete(
    run_env: RunEnvironment, source: RegisteredSource, toy_api: "ToyApi"
) -> None:
    toy_api.add("A")
    toy_api.statuses["A"] = 400
    days = source.config.schedule.initial_lookback_days + 5
    early = datetime.now(UTC) - timedelta(days=days)
    first = await collect(run_env, source, since=early)
    assert not first.complete
    await days_ago(run_env, first.run.run_id, 1)  # the next run does not go on from it
    outcome = await collect(run_env, source)
    assert outcome.copies["goes_on_from"] == []
    assert outcome.run.since == early


@pytest.mark.parametrize(("quiet", "complete"), [(6.9, True), (7.1, False)])
async def test_a_list_that_knows_of_no_change_for_a_week_makes_a_copy_incomplete(
    run_env: RunEnvironment,
    source: RegisteredSource,
    toy_api: "ToyApi",
    monkeypatch: pytest.MonkeyPatch,
    quiet: float,
    complete: bool,
) -> None:
    """Only for a collector that says so. Its run keeps what it said."""
    toy_api.add("A")
    until = datetime.now(UTC) - timedelta(days=quiet)
    discover = source.collector_class.discover

    async def knowing(self: BaseCollector, since: datetime, **more: Any) -> AsyncIterator[DocRef]:
        self.knows_until = until
        async for ref in discover(self, since, **more):
            yield ref

    assert "knows_until" not in (await collect(run_env, source)).copies
    monkeypatch.setattr(source.collector_class, "discover", knowing)
    outcome = await collect(run_env, source)
    assert outcome.copies["knows_until"] == until.isoformat()
    day = until.astimezone(ZoneInfo(source.config.schedule.timezone)).date()
    why = [f"its list knows of no change after {day}, so it may stand still"]
    assert outcome.copies["why"] == ([] if complete else why)


async def test_a_run_knows_what_the_complete_copies_before_it_were_answered(
    run_env: RunEnvironment, source: RegisteredSource, toy_api: "ToyApi"
) -> None:
    """Not what a copy got that is not complete, and not a document that was not there. The same
    for a copy in two runs, and when it is read after later ones."""
    for name in "ABC":
        toy_api.add(name)
    toy_api.statuses["C"] = 404
    first = await collect(run_env, source)
    at = {row.request_key[-6:]: row.fetched_at for row in await rows(run_env, first.run.run_id)}
    await days_ago(run_env, first.run.run_id, 2)
    toy_api.add("D")
    toy_api.statuses["B"] = 400
    part = await collect(run_env, source)
    del toy_api.statuses["B"]
    whole = await collect(run_env, source)
    assert (part.complete, whole.complete) == (False, True)
    await collect(run_env, source)
    async with run_env.session_factory() as session:
        one, _, two, three = await copies_of(session, source)
    found = [
        await last_answers(run_env.session_factory, source, copy.runs) for copy in (one, two, three)
    ]
    documents = [
        {key[-6:]: when for key, when in each.items() if key.endswith(".json")} for each in found
    ]
    assert documents[0] == {}
    assert documents[1].keys() == {"A.json", "B.json"}
    assert abs(at["A.json"] - timedelta(days=2) - documents[1]["A.json"]) < timedelta(seconds=1)
    assert documents[2].keys() == {"A.json", "B.json", "D.json"}


async def test_no_run_goes_on_by_itself_from_one_that_started_too_late(
    run_env: RunEnvironment, source: RegisteredSource, toy_api: "ToyApi"
) -> None:
    """Otherwise every run of that day takes the late start over, and X is lost for good."""
    toy_api.add("A")
    changed = datetime.now(UTC) - timedelta(hours=20)

    async def handle(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/changes":
            listed = datetime.fromisoformat(request.url.params["since"]) <= changed
            toy_api.items[1:] = []
            if listed:
                toy_api.add("X")
        return await toy_api.handle(request)

    env = through(run_env, handle)
    _, due = await _ask_late(env, source)
    outcome = await collect(env, source)
    assert outcome.run.since == due
    assert outcome.copies["goes_on_from"] == []
    assert outcome.complete
    assert "X.json" in answers(await rows(run_env, outcome.run.run_id))


async def test_a_late_run_does_not_hide_the_first_copy_before_it(
    run_env: RunEnvironment, source: RegisteredSource, toy_api: "ToyApi"
) -> None:
    for name in "ABC":
        toy_api.add(name)
    dead = await _killed_after(run_env, source, toy_api, 2)
    await days_ago(run_env, dead, 2)
    start = datetime.fromisoformat((await run_row(run_env, dead)).stats["since"])
    toy_api.statuses["C"] = 400
    late = await collect(run_env, source, since=datetime.now(UTC))
    assert not late.complete
    toy_api.statuses.clear()
    toy_api.requests.clear()
    outcome = await collect(run_env, source)
    assert outcome.run.since == start
    assert outcome.copies["goes_on_from"] == [dead]
    assert _asked(toy_api) == ["/changes", "/docs/C.json"]
    assert outcome.complete


async def test_going_on_from_a_late_run_by_name_starts_where_it_was_due(
    run_env: RunEnvironment, source: RegisteredSource, toy_api: "ToyApi"
) -> None:
    toy_api.add("A")
    late, due = await _ask_late(run_env, source)
    toy_api.requests.clear()
    outcome = await collect(run_env, source, reuse_run=late)
    assert outcome.run.since == due
    assert (outcome.complete, _asked(toy_api)) == (True, ["/changes"])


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


def _whole(had: Any) -> bool:
    return had.body is not None and had.body.endswith(b"}")


def _asks_for_whole_answers(source: RegisteredSource, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fetch(self: BaseCollector, ref: DocRef) -> RawFile:
        return (await self.http.get(ref.url or "", usable=_whole)).snapshot(ref)

    monkeypatch.setattr(source.collector_class, "fetch", fetch)


async def test_an_answer_to_a_get_that_the_collector_cannot_use_is_asked_again(
    run_env: RunEnvironment,
    source: RegisteredSource,
    toy_api: "ToyApi",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """By the next try of the day (`SourceHttp.get(usable=...)`). The good ones are not."""
    _asks_for_whole_answers(source, monkeypatch)
    for name in "ABCD":
        toy_api.add(name)
    whole = toy_api.documents["A"]
    toy_api.documents["A"] = whole[:-1]
    toy_api.statuses["B"] = 404
    await _killed_after(run_env, source, toy_api, 3)
    toy_api.requests.clear()
    toy_api.documents["A"] = whole
    del toy_api.statuses["B"]
    outcome = await collect(run_env, source)
    assert _asked(toy_api) == ["/changes", "/docs/A.json", "/docs/B.json", "/docs/D.json"]
    assert (outcome.complete, outcome.copies["taken_over"]) == (True, 1)


async def test_a_bad_file_does_not_stay_because_the_portal_says_not_changed(
    run_env: RunEnvironment,
    source: RegisteredSource,
    toy_api: "ToyApi",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cut off on its way, it has the validators of the whole one. So it is asked for without."""
    _asks_for_whole_answers(source, monkeypatch)
    toy_api.add("A")
    toy_api.add("B")
    toy_api.etags |= {"A": '"1"', "B": '"1"'}
    whole = toy_api.documents["A"]
    toy_api.documents["A"] = whole[:-1]
    first = await collect(run_env, source)
    await days_ago(run_env, first.run.run_id, 1)
    toy_api.requests.clear()
    toy_api.documents["A"] = whole
    second = await collect(run_env, source)
    assert _asked(toy_api) == ["/changes", "/docs/A.json", "/docs/A.json", "/docs/B.json"]
    found = {row.request_key[-6:-5]: row for row in await rows(run_env, second.run.run_id)}
    assert await run_env.blobstore.get(found["A"].raw_sha256 or "") == whole
    assert (found["A"].status, found["B"].status) == (200, 304)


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


@pytest.mark.parametrize("first_copy", [False, True])
async def test_after_midnight_only_a_first_copy_takes_an_answer_of_the_day_before(
    run_env: RunEnvironment, source: RegisteredSource, toy_api: "ToyApi", first_copy: bool
) -> None:
    for name in "ABC":
        toy_api.add(name)
    if not first_copy:
        await days_ago(run_env, (await collect(run_env, source)).run.run_id, 3)
    over_midnight = await _killed_after(run_env, source, toy_api, 2)
    async with run_env.session_factory.begin() as session:  # A before midnight, B after it
        for change in (
            "UPDATE run SET started_at = started_at - interval '25 hours' WHERE id = :run",
            "UPDATE fetch_copy SET fetched_at = fetched_at - interval '25 hours' "
            "WHERE run_id = :run AND request_key LIKE '%A.json'",
        ):
            await session.execute(text(change), {"run": over_midnight})
    toy_api.documents["A"] = edition("A", "2026-02-01", "Van vandaag.")
    toy_api.requests.clear()
    outcome = await collect(run_env, source)
    assert outcome.copies["goes_on_from"] == [over_midnight]
    assert outcome.complete
    again = [] if first_copy else ["/docs/A.json"]
    assert _asked(toy_api) == ["/changes", *again, "/docs/C.json"]
    async with run_env.session_factory() as session:
        whole = await answers_of(session, (outcome.run.run_id, over_midnight))
    [file] = [row.raw_sha256 for row in whole if "A.json" in row.request_key]
    todays = await run_env.blobstore.get(file or "") == toy_api.documents["A"]
    assert todays is not first_copy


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
    if damaged:  # at the same size, so only reading it shows the damage
        blobstore.corrupt(file, b"?" * len(toy_api.documents["A"]))
    else:
        del blobstore._objects[blobstore.key_for(file)]
    toy_api.requests.clear()
    outcome = await collect(run_env, source)
    assert _asked(toy_api) == ["/changes", "/docs/A.json", "/docs/B.json"]
    assert outcome.copies["taken_over"] == 0
    assert outcome.complete
    assert await blobstore.get(file) == toy_api.documents["A"]


@pytest.mark.parametrize("etag", [True, False])
async def test_a_damaged_file_is_mended_by_the_next_copy(
    run_env: RunEnvironment,
    source: RegisteredSource,
    toy_api: "ToyApi",
    blobstore: InMemoryBlobStore,
    etag: bool,
) -> None:
    """A file is stored once, so each later copy names the same one. Behind a 304 the damage
    shows when the file is read. After a 200 only another size shows it."""
    toy_api.add("A")
    if etag:
        toy_api.etags["A"] = '"1"'
    first = await collect(run_env, source)
    await days_ago(run_env, first.run.run_id, 1)
    [file] = [row.raw_sha256 for row in await rows(run_env) if "A.json" in row.request_key]
    assert file is not None
    blobstore.corrupt(file, b"?" * (len(toy_api.documents["A"]) if etag else 1))
    toy_api.requests.clear()
    outcome = await collect(run_env, source)
    assert await blobstore.get(file) == toy_api.documents["A"]
    assert (outcome.complete, outcome.copies["why"]) == (True, [])
    asked = [r.headers.get("if-none-match") for r in toy_api.requests if "docs" in r.url.path]
    assert asked == (['"1"', None] if etag else [None])
    assert answers(await rows(run_env, outcome.run.run_id))["A.json"] == ("ok", 200)


async def test_a_person_can_name_the_run_to_go_on_from(
    run_env: RunEnvironment, toy: RegisteredSource, source: RegisteredSource, toy_api: "ToyApi"
) -> None:
    toy_api.add("A")
    toy_api.add("B")
    whole = await collect(run_env, source)
    yesterdays = await _killed_after(run_env, source, toy_api, 1)
    day = _day(source, await days_ago(run_env, yesterdays, 1))
    published = await run_pipeline(run_env, toy)
    dead = await _killed_after(run_env, source, toy_api, 1)
    for run_id, why in {
        999: "there is no run 999",
        whole.run.run_id: "its copy is complete",
        published.run.run_id: "kept no copies",
        # There is a complete copy, so this is no first one: none of these answers is today's.
        yesterdays: f"last answer is of {day}",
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


def _app(
    url: str, env: RunEnvironment, source: RegisteredSource, *, enabled: bool = True, cron: str = ""
) -> RunApp:
    """The worker's app with this one source. It queues nothing by the clock."""
    config = source.config.model_copy(update={"enabled": enabled})
    if cron:
        daily = config.schedule.model_copy(update={"cron": cron})
        config = config.model_copy(update={"schedule": daily})
    return create_app(
        conninfo=conninfo_from_url(url),
        registry=Registry([replace(source, config=config)]),
        environment=lambda: env,
        verdicts=HealthEvaluator(metrics=HealthMetrics(CollectorRegistry())),
        maintenance=Maintenance(settings=Settings(_env_file=None), sessions=env.session_factory),
        schedule_sources=False,  # its own schedule is due at 04:30, when a test may run
    )


@pytest.fixture
async def app(
    fresh_database_url: str, run_env: RunEnvironment, source: RegisteredSource
) -> AsyncIterator[RunApp]:
    app = _app(fresh_database_url, run_env, source)
    async with app.open_async():
        yield app


async def _work(app: RunApp, *queues: str) -> None:
    async with asyncio.timeout(60):  # a job that queues itself again without end fails the test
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
async def test_the_tries_after_a_late_run_by_hand_start_where_they_are_due(
    app: RunApp, run_env: RunEnvironment, source: RegisteredSource, toy_api: "ToyApi"
) -> None:
    toy_api.add("A")
    late, due = await _ask_late(run_env, source)
    toy_api.statuses["A"] = 400
    delays = await _tries(app, run_env)
    async with run_env.session_factory() as session:
        runs = list(await session.scalars(select(Run).where(Run.id > late).order_by(Run.id)))
    assert [run.stats["since"] for run in runs] == [due.isoformat()] * 4
    # The late run was no failed try of the worker's.
    assert [round(delay) for delay in delays] == [5, 10, 20]


@pytest.mark.usefixtures("at_noon")
@pytest.mark.parametrize("asked", ["since", "route"])
async def test_a_queued_run_that_can_never_be_complete_is_not_tried_again(
    app: RunApp, run_env: RunEnvironment, source: RegisteredSource, toy_api: "ToyApi", asked: str
) -> None:
    toy_api.add("A")
    await days_ago(run_env, (await collect(run_env, source)).run.run_id, 3)
    if asked == "since":
        await defer_run(app, "toy_source", since=datetime.now(UTC) - timedelta(hours=1))
    else:
        await defer_run(app, "toy_source", route="all")
    await _work(app, QUEUE)
    assert (await newest(run_env)).stats["copies"]["complete"] is False
    assert await _waiting(app) == []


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


@pytest.mark.usefixtures("at_noon")
@pytest.mark.parametrize(
    ("whole", "good", "minutes"),
    [(True, ["A", "B"], (30, 40)), (False, ["A", "B"], (30, 40)), (False, [], (90, 120))],
    ids=["the portal dies", "its documents die", "it never gave a document"],
)
async def test_a_copy_of_a_portal_that_falls_silent_is_gone_on_from(
    app: RunApp,
    run_env: RunEnvironment,
    toy_api: "ToyApi",
    whole: bool,
    monkeypatch: pytest.MonkeyPatch,
    good: list[str],
    minutes: tuple[int, int],
) -> None:
    """Issue #167: it ends in time for the other sources, keeps what it has, and is tried again.
    Also when the portal is not dead as a `whole`, and only its documents get no answer: its list
    says nothing of them, and the `good` ones that came before answer no more."""
    for name in (*good, *(f"D{number}" for number in range(100))):
        toy_api.add(name)
    monkeypatch.setattr(
        "lawc.runs.jobs.TURN", timedelta(hours=3)
    )  # else it gives way at 90 minutes
    clock = VirtualClock()
    dies, dead = True, False

    async def handle(request: httpx2.Request) -> httpx2.Response:
        nonlocal dead
        dead = dies and (dead or request.url.path.startswith("/docs/D"))
        if dead and (whole or request.url.path != "/changes"):
            clock.now += 60
            msg = "no answer"
            raise httpx2.ReadTimeout(msg)
        return await toy_api.handle(request)

    run_env.transport, run_env.clock = httpx2.MockTransport(handle), clock
    await defer_run(app, "toy_source", kind=RunKind.SCHEDULED)
    await _work(app, QUEUE)
    first = await newest(run_env)
    assert minutes[0] <= clock.now / 60 <= minutes[1]
    assert (first.status, first.verdict) == (RunStatus.FAILED, None)
    assert (first.stats["stopped"], first.stats["stopped_host"]) == (
        "no_answer",
        "toy.example.test",
    )
    assert first.error is not None and "requests in a row" in first.error
    assert first.stats["copies"]["complete"] is False
    kept = answers(await rows(run_env, first.id))
    assert [kept[f"{name}.json"] for name in good] == [("ok", 200)] * len(good)
    assert (
        len(kept) == 1 + len(good) + first.stats["stopped_requests"]
    )  # what was not sent has no row
    assert len(await _waiting(app)) == 1

    dies = False
    async with run_env.session_factory.begin() as session:
        await session.execute(text("UPDATE procrastinate_jobs SET scheduled_at = NULL"))
    await _work(app, QUEUE)
    assert await _waiting(app) == []
    second = await newest(run_env)
    assert second.stats["copies"]["complete"] is True
    assert second.stats["copies"]["goes_on_from"] == [first.id]
    assert _asked(toy_api).count("/docs/A.json") == len(good) / 2
    assert await count(run_env, Incident) == 0


async def test_good_documents_behind_a_row_of_broken_ones_are_asked(
    run_env: RunEnvironment, source: RegisteredSource, toy_api: "ToyApi"
) -> None:
    """A source that only keeps copies never gets them later. 40 broken documents in a row take
    two hours, and a document that answered before shows each half hour that the others can."""
    names = [
        f"{name}{n}" for name, many in (("A", 10), ("D", 40), ("LATER", 50)) for n in range(many)
    ]
    for name in names:
        toy_api.add(name)
    env, clock, asked = _silent_docs(run_env, toy_api)
    first = await collect(env, source)
    assert first.run.status == RunStatus.SUCCEEDED
    assert clock.now > 2 * 3600
    assert len([path for path in asked if "LATER" in path]) == 50
    assert asked.count("/changes") == 1 and len([p for p in asked if "/docs/A" in p]) == 10 + 4
    asked.clear()
    second = await collect(env, source)  # asks the 40 only, and a document that it took over
    assert second.run.status == RunStatus.SUCCEEDED
    assert second.copies["goes_on_from"] == [first.run.run_id]
    assert asked.count("/changes") == 1 and len(asked) == 1 + 40 * 3 + 3


async def test_a_copy_that_stopped_at_a_silent_portal_is_asked_anew_the_next_day(
    run_env: RunEnvironment, source: RegisteredSource, toy_api: "ToyApi"
) -> None:
    """Also before the first complete copy. Otherwise a source with broken documents goes on from
    the old answers for ever, and a changed text is never seen."""
    for name in ("A", "B", *(f"D{number}" for number in range(40))):
        toy_api.add(name)
    dead = False

    def dies(path: str) -> bool:
        nonlocal dead
        dead = dead or path.startswith("/docs/D")
        return dead

    env, _, _ = _silent_docs(run_env, toy_api, silent=dies)
    first = await collect(env, source)
    assert (await run_row(run_env, first.run.run_id)).stats["stopped"] == "no_answer"
    dead = False
    same_day = await collect(env, source)
    assert same_day.copies["goes_on_from"] == [first.run.run_id]
    for run_id in (first.run.run_id, same_day.run.run_id):
        await days_ago(run_env, run_id, 1)
    dead = False
    next_day = await collect(env, source)
    assert next_day.copies["goes_on_from"] == []
    assert next_day.copies["taken_over"] == 0


def _silent_docs(
    env: RunEnvironment,
    api: "ToyApi",
    *,
    silent: Callable[[str], bool] = lambda path: path.startswith("/docs/D"),
) -> tuple[RunEnvironment, VirtualClock, list[str]]:
    """A portal that never answers the `silent` paths, its clock, and every path it was asked."""
    clock, asked = VirtualClock(), list[str]()

    async def handle(request: httpx2.Request) -> httpx2.Response:
        asked.append(request.url.path)
        if silent(request.url.path):
            clock.now += 60
            msg = "no answer"
            raise httpx2.ReadTimeout(msg)
        return await api.handle(request)

    return replace(env, transport=httpx2.MockTransport(handle), clock=clock), clock, asked


def _scattered(
    env: RunEnvironment, api: "ToyApi", *, dead: Callable[[], bool] = lambda: False
) -> tuple[RunEnvironment, VirtualClock, list[str]]:
    """A portal that never answers 12 of its 60 documents, and nothing at all while it is `dead`."""
    for number in range(60):
        api.add(f"{'D' if number % 5 == 0 else 'GOOD'}{number}")
    return _silent_docs(env, api, silent=lambda path: path.startswith("/docs/D") or dead())


async def test_broken_documents_that_a_run_meets_in_a_row_when_it_goes_on_do_not_end_it(
    run_env: RunEnvironment, source: RegisteredSource, toy_api: "ToyApi"
) -> None:
    """It asks nothing again that has its answer, so the 12 follow each other: 36 minutes. An
    address that answered before is asked once more, and the portal is there."""
    env, _, asked = _scattered(run_env, toy_api)
    first = await collect(env, source)
    assert (first.run.status, first.copies["failed"]) == (RunStatus.SUCCEEDED, 12)
    assert len(asked) == 1 + 48 + 12 * 3, "a run that never comes to the limit asks nothing more"
    asked.clear()

    second = await collect(env, source)
    assert (second.run.status, second.copies["failed"]) == (RunStatus.SUCCEEDED, 12)
    assert second.copies["goes_on_from"] == [first.run.run_id]
    answered = [path for path in asked if not path.startswith("/docs/D")]
    assert answered == ["/changes", "/docs/GOOD9.json"], "the list, and the smallest document"
    # That question is nobody's document, and no answer of this copy.
    run = await run_row(run_env, second.run.run_id)
    assert (run.discovered_count, run.fetched_count, run.failed_count) == (60, 48, 12)
    assert run.stats["fetch_outcomes"] == {"ok": 1, "error": 12}
    assert "stopped" not in run.stats
    assert len(await rows(run_env, run.id)) == 1 + 12


async def test_a_portal_that_died_since_ends_the_run_that_goes_on(
    run_env: RunEnvironment, source: RegisteredSource, toy_api: "ToyApi"
) -> None:
    silent = False
    env, clock, asked = _scattered(run_env, toy_api, dead=lambda: silent)
    await collect(env, source)
    began = clock.now

    async def list_came(self: BaseCollector, ref: DocRef) -> RawFile:
        nonlocal silent
        silent = True  # right after the list
        return await fetch(self, ref)

    fetch = source.collector_class.fetch
    dying = type("Dying", (source.collector_class,), {"fetch": list_came})
    asked.clear()
    second = await collect(env, replace(source, collector_class=dying))
    assert second.run.status == RunStatus.FAILED
    assert (await run_row(run_env, second.run.run_id)).stats["stopped"] == "no_answer"
    assert clock.now - began <= 2400
    assert len([path for path in asked if "GOOD" in path]) == 1, "one try"


async def test_an_answer_that_was_taken_over_shows_which_address_to_ask(
    run_env: RunEnvironment, source: RegisteredSource, toy_api: "ToyApi"
) -> None:
    """The documents can have a host of their own, which answered nothing yet in this run."""
    files = "files.example.test"
    hosts = {**source.config.hosts, files: source.config.hosts["toy.example.test"]}
    source = replace(source, config=source.config.model_copy(update={"hosts": hosts}))
    env, _, asked = _scattered(run_env, toy_api)
    for item in toy_api.items:
        item["url"] = item["url"].replace("toy.example.test", files)
    assert (await collect(env, source)).run.status == RunStatus.SUCCEEDED
    asked.clear()
    second = await collect(env, source)
    assert second.run.status == RunStatus.SUCCEEDED
    assert len([path for path in asked if path.startswith("/docs/GOOD")]) == 1
    run = await run_row(run_env, second.run.run_id)
    assert (run.fetched_count, run.failed_count) == (48, 12)
    assert len(await rows(run_env, run.id)) == 1 + 12


async def test_an_answer_to_a_post_that_was_taken_over_shows_it_too(
    run_env: RunEnvironment, source: RegisteredSource, toy_api: "ToyApi"
) -> None:
    """A source whose documents are asked by POST is asked again with the same body."""
    files = "files.example.test"
    hosts = {**source.config.hosts, files: source.config.hosts["toy.example.test"]}

    async def post(self: BaseCollector, ref: DocRef) -> RawFile:
        assert ref.url is not None
        return (await self.http.post_json(ref.url, {"id": ref.native_id})).snapshot(ref)

    source = replace(
        source,
        config=source.config.model_copy(update={"hosts": hosts}),
        collector_class=type("Posting", (source.collector_class,), {"fetch": post}),
    )
    env, _, _ = _scattered(run_env, toy_api)
    for item in toy_api.items:
        item["url"] = item["url"].replace("toy.example.test", files)
    assert (await collect(env, source)).run.status == RunStatus.SUCCEEDED
    sent = {request.content: request for request in toy_api.requests if request.method == "POST"}
    assert len(sent) == 48
    toy_api.requests.clear()
    second = await collect(env, source)
    assert (second.run.status, second.copies["failed"]) == (RunStatus.SUCCEEDED, 12)
    [asked] = [request for request in toy_api.requests if request.method == "POST"]
    before = sent[asked.content]
    assert (asked.url, asked.headers) == (before.url, before.headers)
    assert len(await rows(run_env, second.run.run_id)) == 1 + 12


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
    app: RunApp, run_env: RunEnvironment, source: RegisteredSource, toy_api: "ToyApi"
) -> None:
    """A deploy: the next worker goes on, and the stopped run is no failed try. A turn still knows
    of which copy it is."""
    toy_api.add("A")
    toy_api.add("B")
    at_b = asyncio.Event()

    async def handle(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/docs/B.json":
            at_b.set()
            await asyncio.Event().wait()
        return await toy_api.handle(request)

    gave = (await collect(run_env, source, turn=timedelta(0))).run.run_id
    portal, run_env.transport = run_env.transport, httpx2.MockTransport(handle)
    await defer_run(app, "toy_source", kind=RunKind.SCHEDULED, again_after=gave)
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
    assert job.task_kwargs["again_after"] == gave
    run_env.transport = portal
    await _work(app, QUEUE)
    run = await newest(run_env)
    assert run.stats["copies"]["complete"] is True
    assert run.stats["copies"]["goes_on_from"] == [stopped.id, gave]
    assert _asked(toy_api).count("/docs/A.json") == 1


# --- a copy takes turns with the other runs ------------------------------------------------- #


def _slow(
    env: RunEnvironment, api: "ToyApi", *, minutes: float = 40, lists: float = 0
) -> VirtualClock:
    """A portal that needs so long for each document, and for each list."""
    clock = VirtualClock()

    async def handle(request: httpx2.Request) -> httpx2.Response:
        clock.now += 60 * (minutes if request.url.path.startswith("/docs/") else lists)
        return await api.handle(request)

    env.transport, env.clock = httpx2.MockTransport(handle), clock
    return clock


async def _all_runs(env: RunEnvironment) -> list[Run]:
    async with env.session_factory() as session:
        return list(await session.scalars(select(Run).order_by(Run.id)))


@pytest.mark.usefixtures("at_noon")
@pytest.mark.parametrize("first_copy", [True, False])
async def test_a_slow_copy_gives_way_after_90_minutes_and_goes_on_behind_what_waits(
    app: RunApp,
    run_env: RunEnvironment,
    source: RegisteredSource,
    toy_api: "ToyApi",
    first_copy: bool,
) -> None:
    if not first_copy:  # a whole copy on a later day, as after a week without a complete one
        before = (await collect(run_env, source)).run.run_id
        await days_ago(run_env, before, 8)
    names = [f"A{n}" for n in range(8)]
    for name in names:
        toy_api.add(name)
    others: list[int] = []

    @app.task(queue=QUEUE, name="another_run")
    async def another_run() -> None:
        others.append(len(await _all_runs(run_env)) - (not first_copy))

    _slow(run_env, toy_api)
    toy_api.requests.clear()
    await defer_run(app, "toy_source", kind=RunKind.SCHEDULED)
    await another_run.defer_async()
    await _work(app, QUEUE)
    runs = (await _all_runs(run_env))[0 if first_copy else 1 :]
    assert others == [1]  # it waited for one turn, and not for the copy
    cancelled = RunStatus.CANCELLED
    assert [run.status for run in runs] == [cancelled, cancelled, RunStatus.SUCCEEDED]
    gave_way = "it gave up its place to the other runs before it was done"
    assert [run.stats["copies"]["why"] for run in runs] == [[gave_way], [gave_way], []]
    assert [run.error for run in runs] == [gave_way, gave_way, None]
    assert [run.stats["copies"]["requests"] for run in runs] == [4, 4, 3]  # its list, and three
    assert sorted(path for path in _asked(toy_api) if path != "/changes") == [
        f"/docs/{name}.json" for name in names
    ]
    # Each turn is of the copy that the first one began: what is asked by the day goes by that.
    assert {run.stats["copies"]["began"] for run in runs} == {runs[0].started_at.isoformat()}
    assert runs[2].stats["copies"]["goes_on_from"] == [runs[1].id, runs[0].id]
    assert [run.stats.get("again_after") for run in runs] == [None, runs[0].id, runs[1].id]
    assert await _waiting(app) == []
    assert await count(run_env, Incident) == 0


@pytest.mark.usefixtures("at_noon")
async def test_every_turn_gets_a_document_however_long_the_list_takes(
    app: RunApp, run_env: RunEnvironment, toy_api: "ToyApi"
) -> None:
    for name in "ABC":
        toy_api.add(name)
    _slow(run_env, toy_api, minutes=100, lists=100)
    await defer_run(app, "toy_source", kind=RunKind.SCHEDULED)
    await _work(app, QUEUE)
    runs = await _all_runs(run_env)
    assert [run.stats["copies"]["complete"] for run in runs] == [False, False, True]


@pytest.mark.usefixtures("at_noon")
async def test_a_turn_is_no_failed_try(
    app: RunApp, run_env: RunEnvironment, toy_api: "ToyApi"
) -> None:
    for name in "ABCDEFGH":
        toy_api.add(name)
    toy_api.statuses["H"] = 400
    _slow(run_env, toy_api)
    assert [round(delay) for delay in await _tries(app, run_env)] == [5, 10, 20]
    assert await count(run_env, Run) == 2 + 4


@pytest.mark.usefixtures("at_noon")
async def test_broken_documents_do_not_fill_every_turn(
    app: RunApp, run_env: RunEnvironment, toy_api: "ToyApi"
) -> None:
    """Four broken ones at the start of the list take a turn and more. The good ones come after."""
    for name in "ABCDEF":
        toy_api.add(name)
    toy_api.statuses |= dict.fromkeys("ABCD", 400)
    _slow(run_env, toy_api)
    await defer_run(app, "toy_source", kind=RunKind.SCHEDULED)
    await _work(app, QUEUE)
    runs = await _all_runs(run_env)
    assert [run.status for run in runs] == [RunStatus.CANCELLED, RunStatus.SUCCEEDED]
    asked = [path for path in _asked(toy_api) if path != "/changes"]
    assert asked == [f"/docs/{n}.json" for n in "ABCDEF"]
    made = runs[1].stats["copies"]
    assert made["why"] == ["4 requests got no answer", "4 documents failed (fetch 4)"]
    # Its next try, after the usual pause, asks them again.
    [job] = await _waiting(app)
    assert job.scheduled_at is not None
    toy_api.statuses.clear()
    toy_api.requests.clear()
    async with run_env.session_factory.begin() as session:
        await session.execute(text("UPDATE procrastinate_jobs SET scheduled_at = NULL"))
    await _work(app, QUEUE)
    asked = [path for path in _asked(toy_api) if path != "/changes"]
    assert asked == [f"/docs/{n}.json" for n in "ABCD"]
    assert (await newest(run_env)).stats["copies"]["complete"] is True


async def test_a_document_that_failed_in_a_turn_does_not_show_that_the_portal_is_there(
    run_env: RunEnvironment, source: RegisteredSource, toy_api: "ToyApi"
) -> None:
    """A run that gets no answers asks an address that answered before (fetch layer §3.5)."""
    for name in ("A", *(f"D{number}" for number in range(20))):
        toy_api.add(name)
    toy_api.statuses["A"] = 400
    env, _, asked = _silent_docs(run_env, toy_api)
    first = await collect(env, source, turn=timedelta(0))
    assert first.gave_way and asked.count("/docs/A.json") == 1
    await collect(env, source, turn=timedelta(hours=9))
    assert asked.count("/docs/A.json") == 1


async def _a_turn_of_yesterday(env: RunEnvironment, source: RegisteredSource) -> int:
    """A complete copy of three days ago, and yesterday's, which gave way after one document."""
    await days_ago(env, (await collect(env, source)).run.run_id, 3)
    gave = await collect(env, source, turn=timedelta(0))
    assert gave.gave_way
    await days_ago(env, gave.run.run_id, 1)
    return gave.run.run_id


DUE = "0 0 * * *"
"""A schedule whose time of today has passed."""
NOT_YET = "59 23 * * *"


@pytest.mark.parametrize(("cron", "enabled"), [(NOT_YET, True), (DUE, False)])
async def test_no_turn_begins_on_the_next_day(
    fresh_database_url: str,
    run_env: RunEnvironment,
    source: RegisteredSource,
    toy_api: "ToyApi",
    cron: str,
    enabled: bool,
) -> None:
    """It waited behind the others until then, and does nothing."""
    for name in "AB":
        toy_api.add(name)
    gave = await _a_turn_of_yesterday(run_env, source)
    toy_api.requests.clear()
    app = _app(fresh_database_url, run_env, source, cron=cron, enabled=enabled)
    async with app.open_async():
        await defer_run(app, "toy_source", again_after=gave)
        await _work(app, QUEUE)
        assert await _waiting(app) == []
    assert (await newest(run_env)).id == gave
    assert toy_api.requests == []


@pytest.mark.parametrize("had", [False, True], ids=["it is missing", "a person made it"])
async def test_a_turn_of_yesterday_that_kept_the_daily_run_out_makes_todays_copy(
    fresh_database_url: str,
    run_env: RunEnvironment,
    source: RegisteredSource,
    toy_api: "ToyApi",
    had: bool,
) -> None:
    """The queue takes one waiting run of a source, so procrastinate dropped the daily one."""
    for name in "AB":
        toy_api.add(name)
    gave = await _a_turn_of_yesterday(run_env, source)
    if had:
        assert (await collect(run_env, source)).complete
    runs = await count(run_env, Run)
    app = _app(fresh_database_url, run_env, source, cron=DUE)
    async with app.open_async():
        late = datetime.now(UTC) - timedelta(minutes=5)
        await defer_run(app, "toy_source", route="all", since=late, again_after=gave)
        await _work(app, QUEUE)
        assert await _waiting(app) == []
    run = await newest(run_env)
    assert await count(run_env, Run) == runs + (not had)
    assert run.stats["copies"]["complete"] is True
    if not had:
        assert (run.kind, run.stats["copies"]["goes_on_from"]) == (RunKind.SCHEDULED, [])


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        ("2027-07-01T07:15+00:00", NextTurn.DAY_OVER),  # 09:15 in Amsterdam, in summer time
        ("2027-07-01T07:45+00:00", NextTurn.TODAYS_COPY),
        ("2027-06-30T22:15+00:00", NextTurn.DAY_OVER),  # 00:15: a new day there
    ],
)
async def test_the_time_of_the_daily_run_is_that_of_the_schedules_own_zone(
    run_env: RunEnvironment,
    source: RegisteredSource,
    toy_api: "ToyApi",
    monkeypatch: pytest.MonkeyPatch,
    now: str,
    expected: NextTurn,
) -> None:
    toy_api.add("A")
    toy_api.add("B")
    gave = (await collect(run_env, source, turn=timedelta(0))).run.run_id

    class Then(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> Any:
            return datetime.fromisoformat(now).astimezone(tz)

    monkeypatch.setattr("lawc.runs.collect_only.datetime", Then)
    daily = source.config.schedule.model_copy(update={"cron": "30 9 * * *"})
    config = source.config.model_copy(update={"schedule": daily, "enabled": True})
    there = replace(source, config=config)
    found = await next_turn(run_env, there, gave, kind=RunKind.SCHEDULED, route=None)
    assert found is expected


async def test_a_turn_ends_with_the_switch_of_its_source(
    fresh_database_url: str, run_env: RunEnvironment, source: RegisteredSource, toy_api: "ToyApi"
) -> None:
    """A run that a person queued goes on: a first copy is made while the source is off."""
    for name in "AB":
        toy_api.add(name)
    gave = (await collect(run_env, source, turn=timedelta(0))).run.run_id
    app = _app(fresh_database_url, run_env, source, enabled=False)
    async with app.open_async():
        await defer_run(app, "toy_source", kind=RunKind.SCHEDULED, again_after=gave)
        await _work(app, QUEUE)
        assert await count(run_env, Run) == 1
        await defer_run(app, "toy_source", kind=RunKind.MANUAL, again_after=gave)
        await _work(app, QUEUE)
    assert (await newest(run_env)).stats["copies"]["complete"] is True


@pytest.mark.parametrize("route", [None, "all"])
async def test_a_copy_that_a_person_completed_between_two_turns_is_not_made_again(
    app: RunApp,
    run_env: RunEnvironment,
    source: RegisteredSource,
    toy_api: "ToyApi",
    route: str | None,
) -> None:
    for name in "AB":
        toy_api.add(name)
    gave = (await collect(run_env, source, route=route, turn=timedelta(0))).run.run_id
    assert (await collect(run_env, source)).complete
    await defer_run(app, "toy_source", route=route, again_after=gave)
    await _work(app, QUEUE)
    # A turn of another route has documents of its own.
    assert await count(run_env, Run) == (2 if route is None else 3)


async def test_a_run_by_hand_between_two_turns_asks_what_failed(
    run_env: RunEnvironment, source: RegisteredSource, toy_api: "ToyApi"
) -> None:
    for name in "AB":
        toy_api.add(name)
    toy_api.statuses["A"] = 400
    assert (await collect(run_env, source, turn=timedelta(0))).gave_way
    toy_api.statuses.clear()
    assert (await collect(run_env, source)).complete


async def test_a_first_copy_asks_again_on_the_next_day_what_failed_in_a_turn(
    run_env: RunEnvironment, source: RegisteredSource, toy_api: "ToyApi"
) -> None:
    for name in "AB":
        toy_api.add(name)
    toy_api.statuses["A"] = 400
    gave = await collect(run_env, source, turn=timedelta(0))
    await days_ago(run_env, gave.run.run_id, 1)
    toy_api.statuses.clear()
    outcome = await collect(run_env, source, turn=timedelta(hours=1))
    assert outcome.complete and outcome.copies["goes_on_from"] == [gave.run.run_id]


async def test_an_answer_that_the_collector_cannot_use_is_not_asked_in_every_turn(
    run_env: RunEnvironment,
    source: RegisteredSource,
    toy_api: "ToyApi",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After the last turn it is asked again, as by any run that goes on."""
    for name in "AB":
        toy_api.add(name)
    get = SourceHttp.get

    async def picky(self: SourceHttp, url: str, **more: Any) -> Any:
        return await get(self, url, **more, usable=lambda had: False)

    monkeypatch.setattr(SourceHttp, "get", picky)
    assert (await collect(run_env, source, turn=timedelta(0))).gave_way
    toy_api.statuses["B"] = 400
    outcome = await collect(run_env, source, turn=timedelta(hours=1))
    docs = ["/docs/A.json", "/docs/B.json"]
    assert [path for path in _asked(toy_api) if path != "/changes"] == docs
    assert not outcome.gave_way and not outcome.complete
    await collect(run_env, source, turn=timedelta(hours=1))
    assert [path for path in _asked(toy_api) if path != "/changes"] == docs * 2


async def test_a_document_that_gave_no_use_and_then_failed_is_not_asked_in_every_turn(
    run_env: RunEnvironment,
    source: RegisteredSource,
    toy_api: "ToyApi",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its first answer, of a run before the turns, counts before the failure of a turn."""
    for name in "ABC":
        toy_api.add(name)
    toy_api.statuses["C"] = 400
    assert not (await collect(run_env, source)).complete
    get = SourceHttp.get

    async def picky(self: SourceHttp, url: str, **more: Any) -> Any:
        return await get(self, url, **more, usable=lambda had: False)

    monkeypatch.setattr(SourceHttp, "get", picky)
    toy_api.statuses["A"] = 400
    toy_api.requests.clear()
    while (await collect(run_env, source, turn=timedelta(0))).gave_way:
        assert _asked(toy_api).count("/docs/A.json") == 1
    assert sorted(path for path in _asked(toy_api) if path != "/changes") == [
        f"/docs/{name}.json" for name in "ABC"
    ]


async def test_a_failure_that_the_collector_bears_still_counts_after_a_turn(
    run_env: RunEnvironment, source: RegisteredSource, toy_api: "ToyApi"
) -> None:
    """A request that failed keeps a copy from being complete, also when its document has come."""
    for name in "AB":
        toy_api.add(name)
    toy_api.statuses["X"] = 400

    class WithExtra(source.collector_class):  # type: ignore[name-defined,misc]
        async def fetch(self, ref: DocRef) -> Any:
            if ref.native_id.startswith("A"):
                await self.http.get("https://toy.example.test/docs/X.json")
            return await super().fetch(ref)

    there = replace(source, collector_class=WithExtra)
    assert (await collect(run_env, there, turn=timedelta(0))).gave_way
    outcome = await collect(run_env, there, turn=timedelta(hours=1))
    assert outcome.copies["why"] == ["1 request got no answer"]


async def test_todays_copy_began_today_also_when_it_goes_on_from_one_over_midnight(
    run_env: RunEnvironment, source: RegisteredSource, toy_api: "ToyApi"
) -> None:
    """What is asked by the day goes by when the copy began."""
    await days_ago(run_env, (await collect(run_env, source)).run.run_id, 3)
    for name in "AB":
        toy_api.add(name)
    gave = (await collect(run_env, source, turn=timedelta(0))).run.run_id
    async with run_env.session_factory.begin() as session:  # its answers stay of today
        await session.execute(
            text(
                "UPDATE run SET started_at = started_at - interval '1 day', stats = jsonb_set("
                "stats, '{copies,began}', to_jsonb((stats #>> '{copies,began}')::timestamptz - "
                "interval '1 day')) WHERE id = :run"
            ),
            {"run": gave},
        )
    outcome = await collect(run_env, source)
    assert outcome.complete and outcome.copies["goes_on_from"] == [gave]
    zone = ZoneInfo(source.config.schedule.timezone)
    midnight = datetime.now(zone).replace(hour=0, minute=0, second=0, microsecond=0)
    assert datetime.fromisoformat(outcome.copies["began"]) == midnight


async def test_a_copy_by_hand_keeps_its_place(
    run_env: RunEnvironment, source: RegisteredSource, toy_api: "ToyApi"
) -> None:
    for name in "ABCD":
        toy_api.add(name)
    clock = _slow(run_env, toy_api)
    assert (await collect(run_env, source)).complete
    assert clock.now >= 160 * 60


async def test_a_run_that_starts_too_late_gets_no_turns(
    app: RunApp, run_env: RunEnvironment, source: RegisteredSource, toy_api: "ToyApi"
) -> None:
    """Nothing goes on from it, so each turn would ask the same again."""
    await days_ago(run_env, (await collect(run_env, source)).run.run_id, 3)
    for name in "ABCD":
        toy_api.add(name)
    _slow(run_env, toy_api)
    await defer_run(app, "toy_source", since=datetime.now(UTC) - timedelta(hours=1))
    await _work(app, QUEUE)
    run = await newest(run_env)
    assert run.status is RunStatus.SUCCEEDED
    assert await count(run_env, Run) == 2


async def test_a_source_that_publishes_never_gives_way(
    fresh_database_url: str, run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    for name in "ABCDEFGH":
        toy_api.add(name)
    clock = _slow(run_env, toy_api)
    app = create_app(
        conninfo=conninfo_from_url(fresh_database_url),
        registry=Registry([toy]),
        environment=lambda: run_env,
        verdicts=HealthEvaluator(metrics=HealthMetrics(CollectorRegistry())),
        schedule_sources=False,
    )
    async with app.open_async():
        await defer_run(app, "toy_source", kind=RunKind.SCHEDULED)
        await _work(app, QUEUE)
        assert await _waiting(app) == []
    [run] = await _all_runs(run_env)
    assert (run.status, run.discovered_count) == (RunStatus.SUCCEEDED, 8)
    assert clock.now >= 320 * 60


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


async def test_a_copy_is_read_with_the_files_of_types_that_it_was_made_with(
    run_env: RunEnvironment,
    source: RegisteredSource,
    toy_api: "ToyApi",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The setting can name more types by then, and the copy does not have their files."""

    def naming(*types: str) -> RegisteredSource:
        return replace(source, config=source.config.model_copy(update={"files_of": types}))

    toy_api.add("A")
    for named in ((), ("act",), ("act", "notice")):
        outcome = await collect(run_env, naming(*named))
        assert outcome.copies.get("files_of") == (list(named) or None)
    read: list[tuple[str, ...]] = []
    toy_discover = source.collector_class.discover

    def discover(
        self: BaseCollector, since: datetime, *, route: str | None = None
    ) -> AsyncIterator[DocRef]:
        read.append(self.config.files_of)
        return toy_discover(self, since, route=route)

    monkeypatch.setattr(source.collector_class, "discover", discover)
    for _ in range(3):
        await read_copy(run_env, naming("act", "notice", "order"))
    assert read == [(), ("act",), ("act", "notice")]


async def test_reading_a_copy_publishes_no_more_than_the_first_batch(
    run_env: RunEnvironment, source: RegisteredSource, toy_api: "ToyApi", batch_of_two: str
) -> None:
    """A run that reads a copy wraps the source, and takes its limit along."""
    for name in "ABC":
        toy_api.add(name)
    copied = await collect(run_env, source)
    await days_ago(run_env, copied.run.run_id, 1)
    read = await read_copy(run_env, source)
    assert read.outcome.publish.verdict is RunVerdict.HELD
    assert read.outcome.publish.reason.startswith(batch_of_two)
    assert await count(run_env, Expression) == 0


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


FORMS = ("", "nl", "en", "fr")
"""How one address is asked: as the host's settings say, and in three forms of its own."""


class Forms:
    """A source whose document W has a file of its own for each value of one request header."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.asked: list[str] = []
        self.dies_at: str | None = None

    def sent(self, form: str) -> dict[str, str] | None:
        value = f"application/json;l={form}" if self.name == "Accept" else form
        return {self.name: value} if form else None

    async def discover(
        self, collector: BaseCollector, since: datetime, *, route: str | None = None
    ) -> AsyncIterator[DocRef]:
        await collector.http.get("https://toy.example.test/changes")
        for form in FORMS:
            name = f"W.{form or 'eigen'}"
            yield DocRef(
                native_id="W", url="https://toy.example.test/docs/W.json", expression_native_id=name
            )

    async def fetch(self, collector: BaseCollector, ref: DocRef) -> RawFile:
        form = (ref.expression_native_id or "").removeprefix("W.").replace("eigen", "")
        return (await collector.http.get(ref.url or "", headers=self.sent(form))).snapshot(ref)

    async def handle(self, request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/changes":
            return httpx2.Response(200, json={"items": []})
        value = request.headers.get(self.name, "")
        form = value[-2:] if value[-2:] in FORMS else ""
        if form == self.dies_at:
            raise KilledError
        self.asked.append(form)
        if "if-modified-since" in request.headers:  # a portal that compares only the time
            return httpx2.Response(304)
        body = json.loads(edition("W", "2026-01-01", f"Tekst {form}"))
        body |= {"language": form or "de", "version": f"W.{form or 'eigen'}"}
        headers = {"Last-Modified": "Thu, 01 Jan 2026 00:00:00 GMT"}
        return httpx2.Response(200, json=body, headers=headers)


@pytest.fixture(params=["Accept", "Accept-Language"])
def forms(
    request: pytest.FixtureRequest, source: RegisteredSource, monkeypatch: pytest.MonkeyPatch
) -> Forms:
    forms = Forms(request.param)

    def discover(self: BaseCollector, since: datetime, **more: Any) -> AsyncIterator[DocRef]:
        return forms.discover(self, since, **more)

    async def fetch(self: BaseCollector, ref: DocRef) -> RawFile:
        return await forms.fetch(self, ref)

    monkeypatch.setattr(source.collector_class, "discover", discover)
    monkeypatch.setattr(source.collector_class, "fetch", fetch)
    return forms


async def test_each_form_of_one_address_has_its_own_answer(
    run_env: RunEnvironment, source: RegisteredSource, forms: Forms
) -> None:
    env = through(run_env, forms.handle)
    forms.dies_at = "fr"
    with pytest.raises(KilledError):
        await collect(env, source)
    assert forms.asked == ["", "nl", "en"]
    forms.dies_at = None
    forms.asked.clear()
    outcome = await collect(env, source)
    assert forms.asked == ["fr"]
    assert (outcome.complete, outcome.copies["taken_over"]) == (True, 3)

    forms.asked.clear()
    read = await read_copy(run_env, source)
    assert forms.asked == []
    assert read.outcome.publish.verdict is RunVerdict.PUBLISHABLE
    async with run_env.session_factory() as session:
        found = await session.execute(select(Expression.native_id, Expression.language))
    assert {(name, language) for name, language in found} == {
        ("W.eigen", "de"),
        ("W.nl", "nl"),
        ("W.en", "en"),
        ("W.fr", "fr"),
    }


async def test_a_copy_is_read_with_the_types_and_the_answers_of_its_own_day(
    run_env: RunEnvironment,
    source: RegisteredSource,
    toy_api: "ToyApi",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The types are in the address of the list, and the collector asks only what it never had, or
    what had no good answer in the copy before. A setting that changes later would leave every older
    copy without its list. And each reading knows when its copy began."""
    site = "https://toy.example.test"
    began: list[datetime | None] = []
    toy_api.add("A")

    async def discover(self: BaseCollector, since: datetime, **more: Any) -> AsyncIterator[DocRef]:
        types = ",".join(self.config.document_types)
        await self.http.get(f"{site}/changes?since=0&types={types}")
        began.append(self.http.copy_began)
        had, again = await self.http.last_answers(), await self.http.to_ask_again()
        self.ask_again = {} if "two" in self.config.document_types else {"A": "no good"}
        for name in ("A", *(["B"] if "two" in self.config.document_types else [])):
            if (url := f"{site}/docs/{name}.json") not in had or again.get(name) == "no good":
                yield DocRef(native_id=name, url=url)

    async def handle(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/changes":
            return httpx2.Response(200, json={})
        name = request.url.path[-6]
        return httpx2.Response(200, content=edition(name, "2026-01-01", f"Tekst {name}"))

    monkeypatch.setattr(source.collector_class, "discover", discover)

    def asking(**types: int) -> RegisteredSource:
        return replace(source, config=source.config.model_copy(update={"document_types": types}))

    env = through(run_env, handle)
    for types in ({"zero": 0, "one": 5}, {"zero": 0, "one": 5, "two": 1}):
        copied = await collect(env, asking(**types))
        assert copied.complete
        assert copied.copies["document_types"] == list(types)
    async with run_env.session_factory.begin() as session:  # one that went on from an older run
        run = await session.get_one(Run, copied.run.run_id)
        earlier = (run.started_at - timedelta(hours=1)).isoformat()
        run.stats = {**run.stats, "copies": {**run.stats["copies"], "began": earlier}}
    reads = [(await read_copy(run_env, asking(two=9))).outcome.run for _ in range(2)]
    assert [(read.status, read.error, read.discovered) for read in reads] == [
        ("succeeded", None, 1),
        ("succeeded", None, 2),
    ]
    first, second = began[:2]
    assert first is not None and second is not None and first < second
    assert began[2:] == [first, datetime.fromisoformat(earlier)]
    async with run_env.session_factory() as session:
        assert set(await session.scalars(select(Work.native_id))) == {"A", "B"}


async def test_not_changed_is_never_said_of_another_form(
    run_env: RunEnvironment, source: RegisteredSource, forms: Forms
) -> None:
    """The validators of an address are those of the form that was asked last."""
    env = through(run_env, forms.handle)
    first = await collect(env, source)
    await days_ago(run_env, first.run.run_id, 1)
    second = await collect(env, source)
    before, after = [
        {row.request_key: row.raw_sha256 for row in await rows(run_env, run.run.run_id)}
        for run in (first, second)
    ]
    assert len(before) == len(set(before.values())) == 5  # the list and four forms
    assert after == before


async def test_a_document_listed_in_two_formats_is_kept_in_both(
    run_env: RunEnvironment,
    source: RegisteredSource,
    toy_api: "ToyApi",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run that publishes takes the first. A copy without the second would seem complete."""
    formats = ("application/json", "application/pdf")

    async def discover(self: BaseCollector, since: datetime, **more: Any) -> AsyncIterator[DocRef]:
        for accept in (*formats, formats[0]):
            yield DocRef(native_id="A", url="https://toy.example.test/docs/A.json", accept=accept)

    async def handle(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, text=request.headers["accept"])

    monkeypatch.setattr(source.collector_class, "discover", discover)
    outcome = await collect(through(run_env, handle), source)
    files = [row.raw_sha256 or "" for row in await rows(run_env)]
    assert {(await run_env.blobstore.get(file)).decode() for file in files} == set(formats)
    assert outcome.copies["requests"] == 2


async def test_the_hosts_own_form_asked_by_name_is_the_same_request(
    run_env: RunEnvironment,
    source: RegisteredSource,
    toy_api: "ToyApi",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """So a reference that names the usual `accept` stays conditional, under its address."""
    toy_api.add("A")
    toy_api.etags["A"] = '"1"'

    async def fetch(self: BaseCollector, ref: DocRef) -> RawFile:
        return await self.http.snapshot(ref.model_copy(update={"accept": "application/json"}))

    monkeypatch.setattr(source.collector_class, "fetch", fetch)
    await days_ago(run_env, (await collect(run_env, source)).run.run_id, 1)
    again = await rows(run_env, (await collect(run_env, source)).run.run_id)
    assert answers(again)["A.json"] == ("not_modified", 304)
    assert "https://toy.example.test/docs/A.json" in {row.request_key for row in again}


@pytest.mark.parametrize(
    ("name", "address"),
    [
        ("A wet", "https://toy.example.test/docs/A wet.json"),
        ("Né", "https://toy.example.test/docs/Né.json"),
        ("C", "https://TOY.example.test:443/docs/oud/../C.json"),
    ],
)
async def test_an_address_is_found_however_the_collector_writes_it(
    run_env: RunEnvironment, source: RegisteredSource, toy_api: "ToyApi", name: str, address: str
) -> None:
    """A reading sees the address as it goes out, and not the collector's text."""
    toy_api.add(name)
    toy_api.items[0]["url"] = address
    toy_api.add("B")
    await _killed_after(run_env, source, toy_api, 1)
    outcome = await collect(run_env, source)
    assert (outcome.complete, outcome.copies["taken_over"]) == (True, 1)
    read = await read_copy(run_env, source)
    run = await run_row(run_env, read.outcome.run.run_id)
    assert run.stats.get("failed_documents", []) == []
    assert set(await _versions(run_env)) == {f"{name}@2026-01-01", "B@2026-01-01"}


async def test_a_redirect_ends_where_it_ended_on_that_day(
    run_env: RunEnvironment,
    source: RegisteredSource,
    toy_api: "ToyApi",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Collectors decide by the final address, and it is the `source_url` that is published."""
    for number in range(12):
        toy_api.add(f"D{number}")
    seen: list[str] = []
    dies = [True]

    async def handle(request: httpx2.Request) -> httpx2.Response:
        path = request.url.path
        if path == "/docs/D4.json" and dies.pop():
            raise KilledError
        if path in {"/docs/D0.json", "/docs/D1.json"}:
            to = path.replace("/docs/", "/v/2027-01-01/")
            return httpx2.Response(302, headers={"Location": to})
        if path == "/v/2027-01-01/D0.json":
            return httpx2.Response(200, content=toy_api.documents["D0"])
        return await toy_api.handle(request)  # 404 for D1

    async def fetch(self: BaseCollector, ref: DocRef) -> RawFile:
        fetched = await self.http.get(ref.url or "")
        seen.append(fetched.result.final_url)
        return fetched.snapshot(ref)

    monkeypatch.setattr(source.collector_class, "fetch", fetch)
    with pytest.raises(KilledError):
        await collect(through(run_env, handle), source)
    live, seen[:] = seen[:3], []
    dies.append(False)
    outcome = await collect(through(run_env, handle), source)
    assert outcome.copies["taken_over"] == 4
    taken_over, seen[:] = seen[:3], []
    await read_copy(run_env, source)
    ended = [f"https://toy.example.test/v/2027-01-01/D{number}.json" for number in (0, 1)]
    expected = [*ended, "https://toy.example.test/docs/D2.json"]
    assert (live, taken_over, seen[:3]) == (expected, expected, expected)
    async with run_env.session_factory() as session:
        urls = select(Expression.source_url).where(Expression.native_id == "D0@2026-01-01")
        assert await session.scalar(urls) == ended[0]
    named = {row.final_url for row in await rows(run_env)}
    assert named == {*ended, None}  # only where it is another address


async def test_a_run_that_was_gone_on_from_is_read_too_and_one_cut_short_never(
    run_env: RunEnvironment, source: RegisteredSource, toy_api: "ToyApi"
) -> None:
    """This test said the opposite once: that the later run holds all of the earlier one. It holds
    its answers, but a reading asks only for what the later list names. X was listed once."""
    for name in ["X", *(f"D{number}" for number in range(11))]:
        toy_api.add(name)
    toy_api.statuses["D0"] = 400
    broken = await collect(run_env, source)
    toy_api.statuses.clear()
    del toy_api.items[0]
    whole = await collect(run_env, source)
    assert whole.copies["goes_on_from"] == [broken.run.run_id]
    cut = await _killed_after(run_env, source, toy_api, 1)
    reads = [await read_copy(run_env, source) for _ in range(2)]
    assert [read.copy.run_id for read in reads] == [broken.run.run_id, whole.run.run_id]
    assert [read.left for read in reads] == [1, 0]
    assert {"X@2026-01-01", "D0@2026-01-01"} <= set(await _versions(run_env))
    assert all(cut not in read.copy.runs for read in reads)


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


async def test_no_copy_is_read_while_clients_do_not_see_the_source(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    """A reading publishes documents, events and webhooks of it."""
    hidden = copying(toy, read=False)
    toy_api.add("A")
    await collect(run_env, hidden)
    runs = await count(run_env, Run)
    with pytest.raises(ReadRefusedError, match=r"read_copies = true.*collect_only = true"):
        await read_copy(run_env, hidden)
    assert await count(run_env, Run) == runs
    assert await count(run_env, Expression) == await count(run_env, ChangeEvent) == 0
    assert (await read_copy(run_env, copying(toy))).outcome.publish.published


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


async def _three_copies(env: RunEnvironment, source: RegisteredSource, api: "ToyApi") -> list[int]:
    """Copies of three days; on the second day every text is another one."""
    made = []
    for ago, words in ((3, "Eerst."), (2, "Anders."), (1, "Anders.")):
        api.items.clear()
        for number in range(4):
            name = f"D{number}"
            api.add(name, edition(name, "2026-01-01" if ago == 3 else "2026-02-01", words))
        made.append((await collect(env, source)).run.run_id)
        await days_ago(env, made[-1], ago)
    return made


async def test_closing_a_held_reading_gives_its_copy_up(
    run_env: RunEnvironment, source: RegisteredSource, toy_api: "ToyApi"
) -> None:
    _, second, third = await _three_copies(run_env, source, toy_api)
    await read_copy(run_env, source)
    held = await read_copy(run_env, source)
    assert (held.copy.run_id, held.outcome.publish.verdict) == (second, RunVerdict.HELD)
    run_id = held.outcome.run.run_id
    await close_run(run_env.engine, run_env.session_factory, run_id, reason="not this day")
    read = await read_copy(run_env, source)
    assert (read.copy.run_id, read.left) == (third, 0)
    day = held.copy.day.isoformat()
    assert read.summary()["given_up"] == [{"run": second, "day": day}]


async def test_a_quarantined_reading_is_made_again_until_it_is_closed(
    run_env: RunEnvironment,
    source: RegisteredSource,
    toy_api: "ToyApi",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, second, _ = await _three_copies(run_env, source, toy_api)

    def broken(self: object, raw: Any) -> None:
        msg = "the reader is not right yet"
        raise ValueError(msg)

    with monkeypatch.context() as patch:
        patch.setattr(source.collector_class, "parse", broken)
        reads = [await read_copy(run_env, source) for _ in range(2)]
    assert [read.copy.run_id for read in reads] == [first, first]
    assert {read.outcome.publish.verdict for read in reads} == {RunVerdict.QUARANTINED}
    run_id = reads[-1].outcome.run.run_id
    await close_run(run_env.engine, run_env.session_factory, run_id, reason="left out")
    # A person can still ask for that day, as long as nothing newer is published.
    day = reads[0].copy.day
    again = await read_copy(run_env, source, day=day)
    assert (again.copy.run_id, again.left, again.given_up) == (first, 2, ())
    assert (await read_copy(run_env, source)).copy.run_id == second


async def test_a_copy_that_was_given_up_is_named_when_all_others_are_read(
    run_env: RunEnvironment, source: RegisteredSource, toy_api: "ToyApi"
) -> None:
    _, second, _ = await _three_copies(run_env, source, toy_api)
    await read_copy(run_env, source)
    held = await read_copy(run_env, source)
    run_id = held.outcome.run.run_id
    await close_run(run_env.engine, run_env.session_factory, run_id, reason="not this day")
    last = await read_copy(run_env, source)
    await release_run(run_env.session_factory, last.outcome.run.run_id)
    with pytest.raises(ReadRefusedError, match=f"{held.copy.day} were given up") as refused:
        await read_copy(run_env, source)
    assert "would come after newer ones" not in str(refused.value)
    with pytest.raises(ReadRefusedError, match="after newer ones"):
        await read_copy(run_env, source, day=held.copy.day)
    assert held.copy.run_id == second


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
