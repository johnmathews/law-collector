"""W71: a daily run looks back, and collects what an earlier run could not.

The EU's answers lack a work's text formats or its CELEX number for a time, and its
modification date does not move when they return. So after its normal documents a run
reads the works changed in the last `look_back_days` again and collects each document that
has no row. The toy source is given such a look-back here: `Older` says what its batches hold.
"""

import contextlib
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any

import httpx2
import pytest
from sqlalchemy import func, select, update
from sqlalchemy.exc import OperationalError

from lawc.collectors.base import DocRef, Listed, LookBackBatch
from lawc.collectors.marks import Decision
from lawc.collectors.registry import RegisteredSource
from lawc.db.models import ChangeEvent, Expression, Run, RunKind, RunStatus, RunVerdict, Work
from lawc.digest.collect import collect as read_facts
from lawc.digest.facts import Alerts, Why
from lawc.digest.render import text
from lawc.digest.view import build
from lawc.fetch import ManualClock
from lawc.fetch.errors import (
    CallerReplacedError,
    HostClosedError,
    NoAnswerError,
    PaceUnavailableError,
    PauseTooLongError,
)
from lawc.health import HealthEvaluator
from lawc.pipeline import release_run, takedown
from lawc.pipeline.service import PipelineOutcome, run_pipeline
from lawc.pipeline.verdicts import RunReview, Verdict
from lawc.runs import look_back
from lawc.runs.cancel import RunCancelledError
from lawc.runs.failures import made_from
from lawc.runs.service import RunEnvironment

if TYPE_CHECKING:
    from tests.runs.conftest import ToyApi

HOST = "toy.example.test"
DAYS = 14


@dataclass
class Older:
    """The look-back of the toy source: ids per batch, and the status of a batch's request."""

    batches: list[list[str]] = field(default_factory=list)
    statuses: dict[int, int] = field(default_factory=dict)
    headers: dict[str, str] = field(default_factory=dict)
    since: list[datetime] = field(default_factory=list)
    skipped: dict[str, int] = field(default_factory=dict)
    broken: Exception | None = None
    unlisted: str | None = None
    """What the look-back says of the source's lists that failed."""
    between: Exception | None = None
    """What ends it after that, before its first batch."""
    asked: list[bool] = field(default_factory=list)
    """What the collector heard when it asked before each batch whether there is time."""
    paused: str | None = None
    """The document whose download is answered with 503 and `headers`."""
    seconds: float = 0
    """How long each download takes on the test's clock."""
    hints: dict[str, dict[str, Any]] = field(default_factory=dict)
    """How the source describes a document now."""
    renamed: dict[str, str] = field(default_factory=dict)
    """Documents that the source now puts under another work."""


@pytest.fixture
def older() -> Older:
    return Older()


@pytest.fixture
def source(toy: RegisteredSource, older: Older) -> RegisteredSource:
    toy_class: Any = toy.collector_class

    class LooksBackToo(toy_class):  # type: ignore[misc]
        def __init__(self, *arguments: Any) -> None:
            super().__init__(*arguments)
            self.skipped: Counter[str] = Counter()

        async def look_back(
            self, since: datetime, may_go_on: Callable[[], bool], listed: Listed
        ) -> AsyncIterator[LookBackBatch]:
            older.since.append(since)
            left = sum(map(len, older.batches))
            listed(left, older.unlisted)
            if older.between is not None:
                raise older.between
            for number, batch in enumerate(older.batches):
                older.asked.append(may_go_on())
                fetched = await self.http.get(f"https://{HOST}/older/{number}", conditional=False)
                fetched.require_body()
                if older.broken is not None:
                    raise older.broken
                left -= len(batch)
                self.skipped.update(older.skipped)
                refs = [
                    ref(name).model_copy(
                        update={
                            "native_id": older.renamed.get(name, name),
                            "hints": older.hints.get(name, {}),
                        }
                    )
                    for name in batch
                ]
                aliases = {f"{name}@2026-01-01": ("toy", name) for name in batch}
                yield LookBackBatch(len(batch), left, refs, aliases)

    schedule = toy.config.schedule.model_copy(update={"look_back_days": DAYS})
    config = toy.config.model_copy(update={"schedule": schedule})
    return replace(toy, collector_class=LooksBackToo, config=config)


def ref(name: str) -> DocRef:
    return DocRef(
        native_id=name,
        expression_native_id=f"{name}@2026-01-01",
        language="nl",
        url=f"https://{HOST}/docs/{name}.json",
        route="changes",
    )


Collect = Callable[..., Awaitable[PipelineOutcome]]


@pytest.fixture
def env(run_env: RunEnvironment, toy_api: "ToyApi", older: Older) -> RunEnvironment:
    clock = ManualClock()

    async def handle(request: httpx2.Request) -> httpx2.Response:
        if request.url.path.startswith("/docs/"):
            clock.now += older.seconds
        if request.url.path.startswith("/older/"):
            toy_api.requests.append(request)
            status = older.statuses.get(int(request.url.path.rpartition("/")[2]), 200)
            return httpx2.Response(status, json={}, headers=older.headers if status != 200 else {})
        if request.url.path == f"/docs/{older.paused}.json":
            toy_api.requests.append(request)
            return httpx2.Response(503, headers=older.headers)
        return await toy_api.handle(request)

    return replace(run_env, clock=clock, transport=httpx2.MockTransport(handle))


@pytest.fixture
def collect(env: RunEnvironment, source: RegisteredSource) -> Collect:
    """One whole run, judged by the real health rules and published when it is healthy."""

    async def run(**arguments: Any) -> PipelineOutcome:
        return await run_pipeline(env, source, verdicts=HealthEvaluator(), **arguments)

    return run


def offer(api: "ToyApi", *names: str) -> None:
    """The documents can be downloaded; the daily feed does not name them."""
    for name in names:
        api.documents[name] = api.document(name)


def downloads(api: "ToyApi") -> list[str]:
    paths = [request.url.path for request in api.requests]
    return [p.removeprefix("/docs/").removesuffix(".json") for p in paths if "/docs/" in p]


async def row(env: RunEnvironment, outcome: PipelineOutcome) -> Run:
    async with env.session_factory() as session:
        return await session.get_one(Run, outcome.run.run_id)


async def looked(env: RunEnvironment, outcome: PipelineOutcome) -> dict[str, Any]:
    stats: dict[str, Any] = (await row(env, outcome)).stats["look_back"]
    return stats


async def published(env: RunEnvironment) -> list[str]:
    async with env.session_factory() as session:
        rows = await session.scalars(select(Expression.native_id).order_by(Expression.native_id))
        return [str(name).partition("@")[0] for name in rows]


async def events(env: RunEnvironment) -> int:
    async with env.session_factory() as session:
        return await session.scalar(select(func.count()).select_from(ChangeEvent)) or 0


async def age(env: RunEnvironment, outcome: PipelineOutcome, days: float) -> None:
    """The run started so many days ago."""
    then = datetime.now(UTC) - timedelta(days=days)
    async with env.session_factory.begin() as session:
        await session.execute(
            update(Run)
            .where(Run.id == outcome.run.run_id)
            .values(started_at=then, finished_at=then + timedelta(minutes=1))
        )


# --- what is collected ----------------------------------------------------------------- #


async def test_a_document_without_a_row_is_collected_after_the_normal_ones(
    env: RunEnvironment, toy_api: "ToyApi", older: Older, collect: Collect
) -> None:
    toy_api.add("NEW")
    offer(toy_api, "LATE")
    older.batches = [["LATE"]]
    outcome = await collect()
    assert outcome.publish.verdict is RunVerdict.PUBLISHABLE
    assert downloads(toy_api) == ["NEW", "LATE"]
    assert await published(env) == ["LATE", "NEW"]
    assert await looked(env, outcome) == {
        "since": older.since[0].date().isoformat(),
        "works": 1,
        "skipped": {},
        "found": 1,
        "texts_again": 0,
        "collected": 1,
        "failed": 0,
        "failures": {},
        "refused_before": 0,
        "other_work": 0,
        "other_work_documents": [],
        "documents_waiting": 0,
        "works_waiting": 0,
        "fetch_outcomes": {"ok": 2},
        "failed_documents": [],
        "failed_snapshots": [],
        "failed_expressions": [],
        "failed_versions": [],
    }


async def test_it_starts_at_the_beginning_of_the_day_so_many_days_ago(
    older: Older, collect: Collect
) -> None:
    before = datetime.now(UTC).date()
    await collect()
    [since] = older.since
    assert since.date() in {
        before - timedelta(days=DAYS),
        datetime.now(UTC).date() - timedelta(days=DAYS),
    }
    assert (since.hour, since.minute, since.tzinfo) == (0, 0, UTC)


async def test_a_published_document_is_not_downloaded_or_published_again(
    env: RunEnvironment, toy_api: "ToyApi", older: Older, collect: Collect
) -> None:
    offer(toy_api, "A")
    older.batches = [["A"]]
    await collect()
    seen, before = downloads(toy_api), await events(env)
    outcome = await collect()
    assert downloads(toy_api) == seen == ["A"]
    assert await events(env) == before
    assert (await looked(env, outcome))["found"] == 0


async def test_a_document_of_the_normal_part_is_not_collected_twice(
    env: RunEnvironment, toy_api: "ToyApi", older: Older, collect: Collect
) -> None:
    toy_api.add("A", version="A@2026-01-01")
    older.batches = [["A"]]
    outcome = await collect()
    assert downloads(toy_api) == ["A"]
    assert (await looked(env, outcome))["found"] == 0


async def test_a_document_that_failed_in_the_normal_part_waits_for_the_next_run(
    env: RunEnvironment, toy_api: "ToyApi", older: Older, collect: Collect
) -> None:
    toy_api.add("GOOD")
    toy_api.add("A", version="A@2026-01-01")
    toy_api.statuses["A"] = 404
    older.batches = [["A"]]
    outcome = await collect()
    assert downloads(toy_api) == ["GOOD", "A"]
    assert (await looked(env, outcome))["found"] == 0


async def test_only_the_missing_document_of_a_known_work_is_collected(
    env: RunEnvironment,
    source: RegisteredSource,
    toy_api: "ToyApi",
    older: Older,
    collect: Collect,
) -> None:
    """A language that the EU offers later: the work has a row, this document has none."""
    offer(toy_api, "A")
    older.batches = [["A"]]
    await collect()
    async with env.session_factory.begin() as session:
        await session.execute(update(Expression).values(native_id="A@another"))
    outcome = await collect()
    assert (await looked(env, outcome))["found"] == 1
    assert downloads(toy_api) == ["A", "A"]


@pytest.mark.parametrize("whole_work", [True, False])
async def test_a_document_that_was_taken_down_is_not_downloaded(
    whole_work: bool, env: RunEnvironment, toy_api: "ToyApi", older: Older, collect: Collect
) -> None:
    offer(toy_api, "A")
    older.batches = [["A"]]
    await collect()
    async with env.session_factory.begin() as session:
        work = (await session.scalars(select(Work.id))).one()
        expression = (await session.scalars(select(Expression.id))).one()
        if whole_work:
            assert await takedown(session, work_id=work)
            # Another document of the work, which has no row of its own.
            await session.execute(update(Expression).values(native_id="A@another"))
        else:
            assert await takedown(session, expression_id=expression)
    outcome = await collect()
    assert downloads(toy_api) == ["A"]
    assert (await looked(env, outcome))["found"] == 0


# --- what an earlier run refused --------------------------------------------------------- #


async def test_a_document_the_reader_refused_is_not_downloaded_again(
    env: RunEnvironment, toy_api: "ToyApi", older: Older, collect: Collect
) -> None:
    toy_api.documents["BAD"] = b"not JSON"
    older.batches = [["BAD"]]
    first = await looked(env, await collect())
    assert (first["found"], first["failed"], first["failures"]) == (1, 1, {"parse": 1})
    second = await looked(env, await collect())
    assert downloads(toy_api) == ["BAD"]
    assert (second["found"], second["failed"], second["refused_before"]) == (1, 0, 1)


async def test_a_web_page_is_no_refusal_and_is_asked_for_again(
    env: RunEnvironment, toy_api: "ToyApi", older: Older, collect: Collect
) -> None:
    toy_api.documents["A"] = b"<html><title>Maintenance</title></html>"
    older.batches = [["A"]]
    outcome = await collect()
    first = await looked(env, outcome)
    assert first["failures"] == {"web_page": 1}
    run = await row(env, outcome)
    assert (run.stats["web_pages"], run.stats["failures"]) == (1, {})
    offer(toy_api, "A")
    assert (await looked(env, await collect()))["collected"] == 1


async def test_ten_web_pages_in_a_row_end_the_look_back(
    env: RunEnvironment, toy_api: "ToyApi", older: Older, collect: Collect
) -> None:
    names = [f"W{number:02}" for number in range(12)]
    for name in names:
        toy_api.documents[name] = b"<html><title>Maintenance</title></html>"
    older.batches = [names]
    stats = await looked(env, await collect())
    assert (stats["failed"], stats["documents_waiting"]) == (10, 2)


async def test_a_failed_download_is_tried_again_the_next_day(
    env: RunEnvironment, toy_api: "ToyApi", older: Older, collect: Collect
) -> None:
    offer(toy_api, "A")
    toy_api.statuses["A"] = 404
    older.batches = [["A"]]
    first = await looked(env, await collect())
    assert first["failures"] == {"fetch": 1}
    assert first["failed_documents"][0]["expression_native_id"] == "A@2026-01-01"
    toy_api.statuses.clear()
    second = await looked(env, await collect())
    assert (second["found"], second["collected"]) == (1, 1)
    assert await published(env) == ["A"]


async def test_a_too_large_document_is_not_downloaded_again_however_many_failed(
    env: RunEnvironment,
    source: RegisteredSource,
    toy_api: "ToyApi",
    older: Older,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run names its first failed documents only; the too large ones it names all."""
    monkeypatch.setattr("lawc.runs.service.MAX_FAILED_DOCUMENTS", 0)
    toy_api.documents["BIG"] = b" " * 3000
    older.batches = [["BIG"]]
    hosts = {
        host: policy.model_copy(update={"max_body_bytes": 2000})
        for host, policy in source.config.hosts.items()
    }
    small = replace(source, config=source.config.model_copy(update={"hosts": hosts}))
    first = await run_pipeline(env, small, verdicts=HealthEvaluator())
    [[name, stage, _]] = (await looked(env, first))["failed_expressions"]
    assert (name, stage) == ("BIG@2026-01-01", "too_large")
    second = await looked(env, await run_pipeline(env, small, verdicts=HealthEvaluator()))
    assert downloads(toy_api) == ["BIG"]
    assert (second["found"], second["refused_before"]) == (1, 1)


@pytest.mark.parametrize("kind", [RunKind.SCHEDULED, RunKind.BACKFILL])
@pytest.mark.parametrize("ending", ["succeeded", "failed", "held"])
async def test_a_refusal_counts_whatever_run_met_it_and_however_it_ended(
    kind: RunKind,
    ending: str,
    env: RunEnvironment,
    toy_api: "ToyApi",
    older: Older,
    collect: Collect,
) -> None:
    offer(toy_api, "BAD")
    first = await collect()
    failed = [["BAD@2026-01-01", "parse", made_from(ref("BAD"))]]
    async with env.session_factory.begin() as session:
        run = await session.get_one(Run, first.run.run_id)
        run.kind = kind
        run.status = RunStatus.FAILED if ending == "failed" else RunStatus.SUCCEEDED
        run.verdict = RunVerdict.HELD if ending == "held" else run.verdict
        run.stats = {**run.stats, "failed_expressions": failed}
    older.batches = [["BAD"]]
    assert (await looked(env, await collect()))["refused_before"] == 1
    assert downloads(toy_api) == []


@pytest.mark.parametrize(("days_ago", "tried"), [(DAYS + 1.5, False), (DAYS + 3, True)])
async def test_a_refusal_is_remembered_a_little_longer_than_the_look_back(
    days_ago: float,
    tried: bool,
    env: RunEnvironment,
    toy_api: "ToyApi",
    older: Older,
    collect: Collect,
) -> None:
    """So a document at the edge of the days is not downloaded once more."""
    toy_api.documents["BAD"] = b"not JSON"
    older.batches = [["BAD"]]
    await age(env, await collect(), days_ago)
    await collect()
    assert downloads(toy_api) == ["BAD"] * (2 if tried else 1)


async def test_a_refused_document_that_the_source_changes_is_read_by_the_normal_part(
    env: RunEnvironment, toy_api: "ToyApi", older: Older, collect: Collect
) -> None:
    toy_api.documents["A"] = b"not JSON"
    older.batches = [["A"]]
    await collect()
    toy_api.add("A", version="A@2026-01-01")  # changed: the feed names it, with a good file
    await collect()
    assert await published(env) == ["A"]


# --- the limit --------------------------------------------------------------------------- #


async def test_what_is_over_the_limit_waits_for_the_next_run(
    env: RunEnvironment,
    toy_api: "ToyApi",
    older: Older,
    collect: Collect,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(look_back, "MAX_DOCUMENTS", 3)
    offer(toy_api, "A", "B", "C", "D", "E")
    older.batches, older.skipped = [["A", "B"], ["C", "D"], ["E"]], {"no_celex": 1}
    first = await looked(env, await collect())
    assert await published(env) == ["A", "B", "C"]
    assert (first["collected"], first["works"]) == (3, 4)
    assert (first["documents_waiting"], first["works_waiting"]) == (1, 1)
    assert first["skipped"] == {"no_celex": 2}  # of the two batches that were read
    second = await looked(env, await collect())
    assert (second["collected"], second["documents_waiting"], second["works_waiting"]) == (2, 0, 0)
    assert await published(env) == ["A", "B", "C", "D", "E"]


async def test_the_look_back_publishes_no_more_than_the_first_batch(
    env: RunEnvironment, toy_api: "ToyApi", older: Older, collect: Collect, batch_of_two: str
) -> None:
    """One document of the day, and two that the look-back finds."""
    toy_api.add("A")
    offer(toy_api, "B", "C")
    older.batches = [["B", "C"]]
    outcome = await collect()
    assert outcome.publish.verdict is RunVerdict.HELD
    assert outcome.publish.reason.startswith(batch_of_two)
    assert await published(env) == []


async def test_an_outage_of_the_downloads_ends_the_look_back_after_a_few(
    env: RunEnvironment, toy_api: "ToyApi", older: Older, collect: Collect
) -> None:
    toy_api.add("NEW")
    older.batches = [[f"D{n:02}" for n in range(20)], [f"E{n:02}" for n in range(20)]]
    toy_api.statuses = {name: 500 for batch in older.batches for name in batch}
    outcome = await collect()
    assert outcome.publish.verdict is RunVerdict.PUBLISHABLE
    assert await published(env) == ["NEW"]
    assert list(dict.fromkeys(downloads(toy_api))) == ["NEW", *older.batches[0][:10]]
    stats = await looked(env, outcome)
    assert "10 downloads in a row failed" in stats["error"]
    assert (stats["failed"], stats["documents_waiting"], stats["works_waiting"]) == (10, 10, 20)


@pytest.mark.parametrize("status", [404, 406, 410])
async def test_files_that_do_not_exist_are_no_outage(
    status: int, env: RunEnvironment, toy_api: "ToyApi", older: Older, collect: Collect
) -> None:
    """The portal works: it says that it has no such file. Nor do such answers hide an outage."""
    gone = [f"D{n:02}" for n in range(12)]
    toy_api.statuses = dict.fromkeys(gone, status)
    offer(toy_api, "GOOD")
    older.batches = [[*gone, "GOOD"]]
    stats = await looked(env, await collect())
    assert (stats["collected"], stats["failed"]) == (1, 12)
    assert "error" not in stats
    down = [f"E{n:02}" for n in range(12)]
    toy_api.statuses = {name: 404 if name == "E05" else 500 for name in down}
    older.batches = [down]
    stats = await looked(env, await collect())
    assert "10 downloads in a row failed" in stats["error"]
    assert stats["failed"] == 11


async def test_failures_between_good_downloads_do_not_end_it(
    env: RunEnvironment, toy_api: "ToyApi", older: Older, collect: Collect
) -> None:
    names = [f"D{n:02}" for n in range(30)]
    offer(toy_api, *names[9::10])  # nine of ten fail
    toy_api.statuses = {name: 500 for n, name in enumerate(names) if n % 10 != 9}
    older.batches = [names]
    stats = await looked(env, await collect())
    assert (stats["collected"], stats["failed"]) == (3, 27)
    assert "error" not in stats


async def test_it_ends_when_its_time_is_up(
    env: RunEnvironment, toy_api: "ToyApi", older: Older, collect: Collect
) -> None:
    toy_api.add("NEW")
    offer(toy_api, "A", "B", "C", "D")
    older.batches, older.seconds = [["A", "B", "C"], ["D"]], look_back.MAX_TIME.total_seconds() / 2
    outcome = await collect()
    assert outcome.publish.verdict is RunVerdict.PUBLISHABLE
    assert await published(env) == ["A", "B", "NEW"]
    stats = await looked(env, outcome)
    assert "90 minutes" in stats["error"]
    assert (stats["documents_waiting"], stats["works_waiting"]) == (1, 1)


async def test_documents_whose_download_failed_before_come_last_and_take_turns(
    env: RunEnvironment,
    toy_api: "ToyApi",
    older: Older,
    collect: Collect,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Else a few that always fail would use up the limit each day. However many failed: a
    run names only its first failures with their reason."""
    monkeypatch.setattr("lawc.runs.service.MAX_FAILED_DOCUMENTS", 0)
    monkeypatch.setattr(look_back, "MAX_DOCUMENTS", 2)
    older.batches = [["A", "B", "C"]]
    await collect()
    assert downloads(toy_api) == ["A", "B"]
    offer(toy_api, "NEW")
    older.batches = [["A", "B", "C", "NEW"]]
    await collect()
    assert downloads(toy_api)[2:] == ["C", "NEW"]
    await collect()
    assert downloads(toy_api)[4:] == ["A", "B"]
    await collect()
    assert downloads(toy_api)[6:] == ["C", "A"]


# --- a document whose description changed ------------------------------------------------------- #


async def test_a_refused_document_is_tried_again_when_it_is_described_otherwise(
    env: RunEnvironment, toy_api: "ToyApi", older: Older, collect: Collect
) -> None:
    """The refusal may come from the incomplete description itself: without its Formex the
    EU's text is read from an empty XHTML file."""
    toy_api.documents["A"] = b"not JSON"
    older.batches, older.hints = [["A"]], {"A": {"format": "xhtml"}}
    await collect()
    older.hints = {"A": {"format": "fmx4"}}
    await collect()
    assert downloads(toy_api) == ["A", "A"]
    older.hints = {"A": {"format": "xhtml"}}  # refused before, two runs ago
    third = await looked(env, await collect())
    assert downloads(toy_api) == ["A", "A"]
    assert third["refused_before"] == 1
    older.hints = {"A": {"format": "fmx4", "dates": ["2026-01-01"]}}
    offer(toy_api, "A")
    await collect()
    assert await published(env) == ["A"]


async def test_a_document_with_an_unknown_mark_is_tried_again_once_the_mark_is_decided(
    env: RunEnvironment,
    toy_api: "ToyApi",
    older: Older,
    collect: Collect,
    source: RegisteredSource,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nothing changed at the portal, and the reader did not change either: the list did (W7)."""
    toy_api.documents["A"] = toy_api.document("A", text="Tekst{{note:zie art. 2}}.")
    older.batches = [["A"]]
    first = await looked(env, await collect())
    assert first["failures"] == {"unknown_mark": 1}
    second = await looked(env, await collect())
    assert (downloads(toy_api), second["refused_before"]) == (["A"], 1)

    checks = source.collector_class.checks
    assert checks is not None
    mended = replace(checks, marks={**checks.marks, "note": Decision.SHOW})
    monkeypatch.setattr(source.collector_class, "checks", mended)
    assert (await looked(env, await collect()))["collected"] == 1
    assert await published(env) == ["A"]


async def test_a_mark_that_is_decided_does_not_bring_back_what_the_reader_refused(
    env: RunEnvironment,
    toy_api: "ToyApi",
    older: Older,
    collect: Collect,
    source: RegisteredSource,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The list of marks had no part in that refusal. Otherwise each new mark would ask the portal
    for every refused document again."""
    toy_api.documents["BAD"] = b"not JSON"
    older.batches = [["BAD"]]
    assert (await looked(env, await collect()))["failures"] == {"parse": 1}
    checks = source.collector_class.checks
    assert checks is not None
    mended = replace(checks, marks={**checks.marks, "note": Decision.SHOW})
    monkeypatch.setattr(source.collector_class, "checks", mended)
    again = await looked(env, await collect())
    assert (downloads(toy_api), again["refused_before"]) == (["BAD"], 1)


async def test_a_refusal_of_before_w71_is_tried_once_more(
    env: RunEnvironment, toy_api: "ToyApi", older: Older, collect: Collect
) -> None:
    """Its row does not say how the document was described."""
    first = await collect()
    async with env.session_factory.begin() as session:
        run = await session.get_one(Run, first.run.run_id)
        run.stats = {**run.stats, "failed_snapshots": [["BAD@2026-01-01", "b" * 64]]}
        del run.stats["failed_expressions"]
    toy_api.documents["BAD"] = b"not JSON"
    older.batches = [["BAD"]]
    await collect()
    await collect()
    assert downloads(toy_api) == ["BAD"]


# --- a document that the source moved to another work ------------------------------------ #


async def test_a_published_document_is_not_collected_under_a_second_work(
    env: RunEnvironment, toy_api: "ToyApi", older: Older, collect: Collect
) -> None:
    toy_api.documents["A"] = toy_api.document("A", aliases={"toy": "A"})
    older.batches = [["A"]]
    await collect()
    before = await events(env)
    older.renamed = {"A": "ANOTHER"}
    outcome = await collect()
    assert downloads(toy_api) == ["A"]
    assert ((await looked(env, outcome))["found"], await events(env)) == (0, before)


async def test_a_missing_document_of_a_work_that_moved_is_named_and_not_collected(
    env: RunEnvironment, toy_api: "ToyApi", older: Older, collect: Collect
) -> None:
    """Collecting it would open a second work beside the published one."""
    toy_api.documents["A"] = toy_api.document("A", aliases={"toy": "A"})
    older.batches = [["A"]]
    await collect()
    async with env.session_factory.begin() as session:
        await session.execute(update(Expression).values(native_id="A@another"))
    older.renamed = {"A": "ANOTHER"}
    stats = await looked(env, await collect())
    assert downloads(toy_api) == ["A"]
    assert (stats["found"], stats["other_work"]) == (1, 1)
    assert stats["other_work_documents"] == ["A@2026-01-01"]


async def test_the_daily_email_reads_the_row_of_a_real_run(
    env: RunEnvironment,
    toy_api: "ToyApi",
    older: Older,
    collect: Collect,
    source: RegisteredSource,
) -> None:
    """Nothing here writes a row by hand: the email once read a count as a list of ids."""
    toy_api.documents["MOVED"] = toy_api.document("MOVED", aliases={"toy": "MOVED"})
    for number in range(40):
        toy_api.add(f"DAY-{number}")
    older.batches = [["MOVED"]]
    await collect(kind=RunKind.SCHEDULED)
    async with env.session_factory.begin() as session:
        ours = Expression.native_id == "MOVED@2026-01-01"
        await session.execute(update(Expression).where(ours).values(native_id="MOVED@another"))
    older.renamed = {"MOVED": "ANOTHER"}
    older.batches = [["MOVED", "REFUSED", "LOST"]]
    toy_api.documents["REFUSED"] = b"{"
    toy_api.add("TODAY")
    toy_api.statuses |= {"LOST": 404, "TODAY": 404}
    outcome = await collect(kind=RunKind.SCHEDULED)
    assert outcome.publish.verdict is RunVerdict.PUBLISHABLE
    stats = await looked(env, outcome)
    assert (stats["other_work"], stats["failures"]) == (1, {"parse": 1, "fetch": 1})
    config = source.config.model_copy(update={"enabled": True})
    at = datetime.now(UTC)
    facts = await read_facts(
        env.session_factory, [replace(source, config=config)], Alerts(), at - timedelta(days=1), at
    )
    assert facts.missing_known
    assert {item.document.partition("@")[0]: (item.why, item.asked) for item in facts.missing} == {
        "REFUSED": (Why.UNREADABLE, False),
        "LOST": (Why.NOT_DELIVERED, False),
        "TODAY": (Why.NOT_DELIVERED, True),
    }
    said = text(build(facts))
    assert "3 problems open, 1 needs you" in said
    told = {
        name: next(part for part in said.split("\n\n") if f"- {name}." in part)
        for name in ("TODAY", "LOST", "REFUSED")
    }
    for name in ("TODAY", "LOST"):
        assert "Whose fault: The portal. It did not send the file." in told[name]
    assert "The next daily run asks for it again." in told["TODAY"]
    assert "It comes in when the portal lists it again." in told["LOST"]
    assert "Whose fault: Our software." in told["REFUSED"]


# --- the verdict --------------------------------------------------------------------------- #


async def test_a_busy_look_back_does_not_hide_a_quiet_feed(
    env: RunEnvironment,
    source: RegisteredSource,
    toy_api: "ToyApi",
    older: Older,
) -> None:
    health = source.config.health.model_copy(update={"volume_min": 1})
    strict = replace(source, config=source.config.model_copy(update={"health": health}))
    offer(toy_api, "A", "B")
    older.batches = [["A", "B"]]
    outcome = await run_pipeline(env, strict, verdicts=HealthEvaluator())
    assert outcome.publish.verdict is RunVerdict.QUARANTINED
    assert "volume 0 is below" in outcome.publish.reason
    assert outcome.run.discovered == 0


async def test_failures_of_the_look_back_do_not_keep_back_the_day(
    env: RunEnvironment, toy_api: "ToyApi", older: Older, collect: Collect
) -> None:
    toy_api.add("NEW")
    toy_api.documents["BAD"] = b"not JSON"
    older.batches = [["BAD", "GONE", "GONE2", "GONE3"]]
    outcome = await collect()
    assert outcome.publish.verdict is RunVerdict.PUBLISHABLE
    assert await published(env) == ["NEW"]
    run = await row(env, outcome)
    assert (run.discovered_count, run.fetched_count, run.failed_count) == (1, 1, 0)
    assert run.stats["failures"] == {}
    assert run.stats["look_back"]["failures"] == {"fetch": 3, "parse": 1}


@pytest.mark.parametrize(
    ("fault", "stage"), [({"text": ""}, "blank_field"), ({"schema": "toy-2"}, "schema_drift")]
)
async def test_a_document_that_would_keep_the_run_back_is_left_out_and_named(
    fault: dict[str, Any],
    stage: str,
    env: RunEnvironment,
    source: RegisteredSource,
    toy_api: "ToyApi",
    older: Older,
) -> None:
    """It would be found again each day, and keep back 14 days of normal documents."""
    config = source.config.model_copy(update={"schema_versions": ["toy-1"]})
    one_version = replace(source, config=config)

    async def collect() -> PipelineOutcome:
        return await run_pipeline(env, one_version, verdicts=HealthEvaluator())

    toy_api.add("NEW")
    offer(toy_api, "GOOD")
    toy_api.documents["ODD"] = toy_api.document("ODD", **fault)
    older.batches = [["ODD", "GOOD"]]
    outcome = await collect()
    assert outcome.publish.verdict is RunVerdict.PUBLISHABLE
    assert outcome.run.schema_drift == {}
    assert await published(env) == ["GOOD", "NEW"]
    stats = await looked(env, outcome)
    assert (stats["collected"], stats["failures"]) == (1, {stage: 1})
    assert stats["failed_documents"][0]["expression_native_id"] == "ODD@2026-01-01"
    again = await looked(env, await collect())
    assert again["refused_before"] == 1
    assert downloads(toy_api).count("ODD") == 1


async def test_a_format_that_only_the_look_back_meets_is_seen(
    env: RunEnvironment,
    toy_api: "ToyApi",
    older: Older,
    collect: Collect,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Also one that the reader cannot read: the version says why, "parse" does not."""
    toy_api.documents["ODD"] = toy_api.document("ODD", schema="toy-3")
    older.batches = [["ODD"]]
    outcome = await collect()
    assert outcome.publish.verdict is RunVerdict.PUBLISHABLE
    stats = await looked(env, outcome)
    assert (stats["failures"], stats["schema_drift"]) == ({"schema_drift": 1}, {"toy-3": 1})
    [warning] = [r for r in caplog.records if "undeclared schema versions" in r.message]
    assert warning.levelname == "WARNING"
    assert "toy-3" in warning.message


async def test_good_documents_of_the_look_back_do_not_hide_blank_ones_of_the_day(
    env: RunEnvironment, toy_api: "ToyApi", older: Older, collect: Collect
) -> None:
    toy_api.add("EMPTY", toy_api.document("EMPTY", text=""))
    names = [f"D{n}" for n in range(9)]
    offer(toy_api, *names)
    older.batches = [names]
    outcome = await collect()
    assert outcome.publish.verdict is RunVerdict.QUARANTINED
    assert "provisions.text is blank in 1 of 1" in outcome.publish.reason


async def test_the_requests_of_the_look_back_are_counted_apart(
    env: RunEnvironment, toy_api: "ToyApi", older: Older, collect: Collect
) -> None:
    """The triage reads the run's own outcomes: an outage here is no sign of a new format."""
    toy_api.add("NEW")
    toy_api.statuses = {"A": 404, "B": 404}
    older.batches = [["A", "B"]]
    stats = (await row(env, await collect())).stats
    assert stats["fetch_outcomes"] == {"ok": 2}  # the day's list and its document
    assert stats["fetch_outcomes_by_host"] == {HOST: {"ok": 2}}
    assert sum(stats["look_back"]["fetch_outcomes"].values()) == 3
    assert stats["look_back"]["fetch_outcomes"]["ok"] == 1


# --- a look-back that fails ------------------------------------------------------------------ #


@pytest.mark.parametrize("batch", [0, 1])
async def test_the_days_documents_are_published_when_the_look_back_fails(
    batch: int, env: RunEnvironment, toy_api: "ToyApi", older: Older, collect: Collect
) -> None:
    toy_api.add("NEW")
    offer(toy_api, "A", "B")
    older.batches, older.statuses = [["A"], ["B"]], {batch: 404}
    outcome = await collect()
    assert outcome.run.status == "succeeded"
    assert outcome.publish.verdict is RunVerdict.PUBLISHABLE
    assert await published(env) == ["NEW"] if batch == 0 else ["A", "NEW"]
    assert "404" in (await looked(env, outcome))["error"]


async def test_a_mistake_in_a_collectors_look_back_does_not_lose_the_day(
    env: RunEnvironment, toy_api: "ToyApi", older: Older, collect: Collect
) -> None:
    toy_api.add("NEW")
    older.batches, older.broken = [["A"]], KeyError("celex")
    outcome = await collect()
    assert await published(env) == ["NEW"]
    assert "KeyError" in (await looked(env, outcome))["error"]


async def test_a_list_that_failed_does_not_lose_a_download_that_is_tried_again(
    env: RunEnvironment, toy_api: "ToyApi", older: Older, collect: Collect
) -> None:
    """W79: such a download comes after all batches."""
    toy_api.add("NEW")
    offer(toy_api, "A")
    older.batches = [["A"]]
    toy_api.statuses["A"] = 500
    await collect()
    assert await published(env) == ["NEW"]
    del toy_api.statuses["A"]
    older.unlisted = "1 of 16 lists failed"
    outcome = await collect()
    assert await published(env) == ["A", "NEW"]
    stats = await looked(env, outcome)
    assert stats["collected"] == 1
    assert stats["error"] == "1 of 16 lists failed"


@pytest.mark.parametrize("end", ["documents", "time", "failures", "metadata"])
async def test_a_list_that_failed_is_named_however_the_look_back_ends(
    end: str,
    env: RunEnvironment,
    toy_api: "ToyApi",
    older: Older,
    collect: Collect,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    names = [f"D{number:02}" for number in range(12)]
    toy_api.add("NEW")
    offer(toy_api, *names)
    older.batches, older.unlisted = [names[:11], names[11:]], "1 of 16 lists failed: 2026-12-16"
    reason = ""
    if end == "documents":
        monkeypatch.setattr(look_back, "MAX_DOCUMENTS", 1)
    elif end == "time":
        older.seconds, reason = look_back.MAX_TIME.total_seconds(), "90 minutes"
    elif end == "failures":
        toy_api.statuses |= dict.fromkeys(names, 500)
        reason = "10 downloads in a row failed"
    else:
        older.statuses, reason = {1: 500}, "500"
    stats = await looked(env, await collect())
    assert stats["error"].startswith("1 of 16 lists failed: 2026-12-16")
    assert reason in stats["error"]


@pytest.mark.parametrize(
    ("error", "status"),
    [
        (PauseTooLongError(HOST, "a day"), "succeeded"),
        (NoAnswerError(HOST, "silent", 5), "succeeded"),
        (RuntimeError("unexpected"), "succeeded"),
        (HostClosedError(HOST, "refused"), "failed"),
        (CallerReplacedError(HOST, "lock lost"), "failed"),
        (PaceUnavailableError(HOST, "no database"), "failed"),
        (RunCancelledError(1, HOST), "cancelled"),
        (OperationalError("select 1", {}, Exception("no database")), "failed"),
    ],
    ids=lambda value: type(value).__name__ if isinstance(value, Exception) else value,
)
async def test_a_list_that_failed_is_named_whatever_comes_before_the_first_batch(
    error: Exception,
    status: str,
    env: RunEnvironment,
    toy_api: "ToyApi",
    older: Older,
    collect: Collect,
) -> None:
    """Also when it ends the run: the row then has the lists first and the error after them, and
    counts the works that the other lists named."""
    toy_api.add("NEW")
    older.batches, older.unlisted = [["A", "B"]], "1 of 16 lists failed: 2026-12-16"
    older.between = error
    with contextlib.suppress(type(error)):
        await collect()
    async with env.session_factory() as session:
        [run] = await session.scalars(select(Run))
    assert run.status == status
    stats = run.stats["look_back"]
    assert stats["error"].startswith("1 of 16 lists failed: 2026-12-16; ")
    assert type(error).__name__ in stats["error"]
    assert (stats["works"], stats["works_waiting"]) == (0, 2)


async def test_the_collector_can_ask_whether_there_is_time(
    env: RunEnvironment, toy_api: "ToyApi", older: Older, collect: Collect
) -> None:
    toy_api.add("NEW")
    offer(toy_api, "A", "B")
    older.batches = [["A"], ["B"]]
    await collect()
    assert older.asked == [True, True]


@pytest.mark.parametrize("where", ["list", "document"])
async def test_a_long_pause_asked_in_the_look_back_ends_only_the_look_back(
    where: str, env: RunEnvironment, toy_api: "ToyApi", older: Older, collect: Collect
) -> None:
    """The answer that asks for the pause is a failure like another. The next request is the
    one that is not sent, and that must not fail the run."""
    toy_api.add("NEW")
    offer(toy_api, "B")
    older.batches, older.headers = [["A", "B"]], {"Retry-After": str(24 * 3600)}
    if where == "list":
        older.statuses = {0: 503}
    else:
        older.paused = "A"
    outcome = await collect()
    assert outcome.run.status == "succeeded"
    assert outcome.publish.verdict is RunVerdict.PUBLISHABLE
    assert await published(env) == ["NEW"]
    error = (await looked(env, outcome))["error"]
    assert ("PauseTooLongError" in error) is (where == "document")
    assert downloads(toy_api) == (["NEW"] if where == "list" else ["NEW", "A"])


async def test_a_portal_that_falls_silent_in_the_look_back_ends_only_the_look_back(
    env: RunEnvironment, toy_api: "ToyApi", older: Older, collect: Collect
) -> None:
    names = [f"D{number}" for number in range(9)]
    toy_api.add("NEW")
    offer(toy_api, *names)
    older.batches = [names]
    clock, portal, dead = env.clock, env.transport, False
    assert isinstance(clock, ManualClock) and portal is not None

    async def handle(request: httpx2.Request) -> httpx2.Response:
        nonlocal dead
        dead = dead or request.url.path.startswith("/docs/D")
        if not dead:
            return await portal.handle_async_request(request)
        toy_api.requests.append(request)
        clock.now += 120
        return httpx2.Response(500)

    env.transport = httpx2.MockTransport(handle)
    outcome = await collect()
    assert outcome.run.status == "succeeded"
    assert outcome.publish.verdict is RunVerdict.PUBLISHABLE
    assert await published(env) == ["NEW"]
    stats = (await row(env, outcome)).stats
    assert "NoAnswerError" in stats["look_back"]["error"]
    assert "stopped" not in stats
    assert len(downloads(toy_api)) == 1 + 5 * 3


@pytest.mark.parametrize("where", ["list", "document"])
async def test_a_block_in_the_look_back_publishes_nothing(
    where: str, env: RunEnvironment, toy_api: "ToyApi", older: Older, collect: Collect
) -> None:
    toy_api.add("NEW")
    older.batches = [["A"], ["B"]]
    if where == "list":
        older.statuses = {0: 403}
    else:
        toy_api.statuses["A"] = 403
    outcome = await collect()
    assert outcome.run.status == "failed"
    assert outcome.publish.verdict is RunVerdict.BLOCKED
    assert await published(env) == []
    assert toy_api.requests[-1].url.path == ("/older/0" if where == "list" else "/docs/A.json")
    stats = (await row(env, outcome)).stats
    assert stats["fetch_outcomes"]["blocked"] == 1
    assert stats["closed_host"] == HOST
    assert stats["look_back"]["found"] == (0 if where == "list" else 1)
    assert "403" in stats["look_back"]["error"]


async def test_an_id_that_the_database_cannot_store_does_not_end_the_run(
    env: RunEnvironment, toy_api: "ToyApi", older: Older, collect: Collect
) -> None:
    toy_api.add("NEW")
    offer(toy_api, "GOOD")
    older.batches = [["B\0D", "GOOD"]]
    outcome = await collect()
    assert outcome.run.status == "succeeded"
    assert await published(env) == ["GOOD", "NEW"]
    stats = await looked(env, outcome)
    assert (stats["collected"], stats["failed"]) == (1, 1)


async def test_it_does_not_start_after_a_normal_part_that_broke_off(
    env: RunEnvironment, toy_api: "ToyApi", older: Older, collect: Collect
) -> None:
    toy_api.feed_status = 404
    older.batches = [["A"]]
    outcome = await collect()
    assert outcome.run.status == "failed"
    assert older.since == []
    assert "look_back" not in (await row(env, outcome)).stats


# --- when there is none ------------------------------------------------------------------------ #


async def test_a_backfill_does_not_look_back(
    env: RunEnvironment, older: Older, collect: Collect
) -> None:
    today = date(2026, 1, 1)
    outcome = await collect(kind=RunKind.BACKFILL, window=(today, today), route="all")
    assert older.since == []
    assert "look_back" not in (await row(env, outcome)).stats


async def test_a_source_without_the_setting_does_not_look_back(
    env: RunEnvironment, source: RegisteredSource, toy: RegisteredSource, older: Older
) -> None:
    assert toy.config.schedule.look_back_days == 0
    await run_pipeline(env, replace(source, config=toy.config), verdicts=HealthEvaluator())
    assert older.since == []


async def test_the_setting_needs_a_collector_that_can(
    env: RunEnvironment, source: RegisteredSource, toy: RegisteredSource
) -> None:
    """The setting alone does nothing silently: the run says that it did not look back."""
    outcome = await run_pipeline(
        env, replace(toy, config=source.config), verdicts=HealthEvaluator()
    )
    assert outcome.run.status == "succeeded"
    assert "cannot look back" in (await looked(env, outcome))["error"]


# --- skipped works ------------------------------------------------------------------------------ #


async def test_the_run_says_how_many_works_were_skipped_and_why(
    env: RunEnvironment,
    source: RegisteredSource,
    older: Older,
) -> None:
    """The normal part's skips and the look-back's, each on its own."""
    skipping: Any = source.collector_class

    class Skips(skipping):  # type: ignore[misc]
        async def discover(
            self, since: datetime, *, route: str | None = None
        ) -> AsyncIterator[DocRef]:
            self.skipped["no_celex"] += 2
            async for found in super().discover(since, route=route):
                yield found

    older.batches, older.skipped = [["A"]], {"no_celex": 1, "no_text_language": 3}
    outcome = await run_pipeline(
        env, replace(source, collector_class=Skips), verdicts=HealthEvaluator()
    )
    run = await row(env, outcome)
    assert run.stats["skipped"] == {"no_celex": 2}
    assert run.stats["look_back"]["skipped"] == {"no_celex": 1, "no_text_language": 3}


async def test_a_source_that_does_not_count_its_skips_does_not_say_none(
    env: RunEnvironment, toy: RegisteredSource
) -> None:
    outcome = await run_pipeline(env, toy, verdicts=HealthEvaluator())
    assert "skipped" not in (await row(env, outcome)).stats


# --- two runs that found the same --------------------------------------------------------------- #


async def test_two_held_runs_with_the_same_documents_publish_them_once(
    env: RunEnvironment,
    source: RegisteredSource,
    toy_api: "ToyApi",
    older: Older,
) -> None:
    """A held run's documents have no row yet, so the next run collects them again."""

    class Hold:
        async def judge(self, review: RunReview) -> Verdict:
            return Verdict(RunVerdict.HELD, "held by the test")

    offer(toy_api, "A")
    older.batches = [["A"]]
    first = await run_pipeline(env, source, verdicts=Hold())
    second = await run_pipeline(env, source, verdicts=Hold())
    assert downloads(toy_api) == ["A", "A"]
    assert await published(env) == []
    await release_run(env.session_factory, first.run.run_id, reason="test")
    assert (await published(env), await events(env)) == (["A"], 1)
    await release_run(env.session_factory, second.run.run_id, reason="test")
    assert (await published(env), await events(env)) == (["A"], 1)
