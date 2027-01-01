"""W71: the EU's daily run looks back 14 days.

The recorded answers are of one work, the consolidated text 02017A1207(01)-20260609, as the
EU's search described it on 28 December 2026 at 08:35 CET (complete) and at 12:45 CET
(without titles and text formats). Its modification date is the same in both, so no search
by that date leads back to it. The answers are trimmed to this work's rows.
"""

import io
import json
import re
import zipfile
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from datetime import UTC, datetime, time, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from lawc.blobstore import InMemoryBlobStore
from lawc.collectors.base import CollectorError, FetchFailedError, Listed, LookBackBatch
from lawc.collectors.eu_cellar.collector import _in_short
from lawc.collectors.registry import RegisteredSource
from lawc.db.models import Expression, Run, RunVerdict, Work
from lawc.db.session import create_session_factory
from lawc.fetch import FetchOutcome, FetchResult, ManualClock
from lawc.fetch.errors import PauseTooLongError
from lawc.health import HealthEvaluator
from lawc.pipeline.service import run_pipeline
from lawc.runs.service import RunEnvironment

if TYPE_CHECKING:
    from tests.collectors.eu_cellar.conftest import CellarApi, Kit, MakeCollector

SINCE = datetime(2026, 12, 15, tzinfo=UTC)
SWEEP = "2026-12-15T00:00:00+00:00"
REAL = "341db9b6-c720-11f1-a77b-01aa75ed71a1"
NOTICE = "006550d7-f504-11f1-a9c0-01aa75ed71a1"  # an OJ C notice, four languages
CHANGED_NOTICE = "642e787c-f503-11f1-a9c0-01aa75ed71a1"  # C/2026/6591, as in the fixtures
GERMAN = "7091b475-f503-11f1-a9c0-01aa75ed71a1"  # a corrigendum, German only
NO_CELEX = "01d045f0-f49f-11f1-a9c0-01aa75ed71a1"  # a consolidation without a CELEX


def uuid(number: int) -> str:
    return f"00000000-0000-4000-8000-{number:012x}"


def changed(kit: "type[Kit]", works: dict[str, str]) -> bytes:
    """A page of the search by modification date: each work with its date."""
    return kit.sparql_answer(
        [
            {
                "work": {"type": "uri", "value": f"{kit.cellar}{work}"},
                "modified": {"type": "literal", "value": f"{day}T10:00:00.000+01:00"},
            }
            for work, day in works.items()
        ]
    )


def edited_zip(body: bytes, old: bytes, new: bytes) -> bytes:
    """The ZIP with `old` replaced in its files."""
    out, found = io.BytesIO(), 0
    with zipfile.ZipFile(io.BytesIO(body)) as before, zipfile.ZipFile(out, "w") as after:
        for name in before.namelist():
            content = before.read(name)
            found += content.count(old)
            after.writestr(name, content.replace(old, new))
    assert found
    return out.getvalue()


def _nobody_listens(works: int, unlisted: str | None) -> None:
    del works, unlisted


async def look(
    collector: Any, since: datetime = SINCE, listed: Listed = _nobody_listens
) -> list[LookBackBatch]:
    return [batch async for batch in collector.look_back(since, lambda: True, listed)]


class Heard:
    """What the run hears of the lists."""

    def __init__(self) -> None:
        self.all: list[tuple[int, str | None]] = []

    def __call__(self, works: int, unlisted: str | None) -> None:
        self.all.append((works, unlisted))

    @property
    def works(self) -> int:
        return self.all[-1][0]

    @property
    def said(self) -> str:
        return self.all[-1][1] or ""


def day(number: int) -> str:
    """The start of a day of December, as a search has it."""
    return f"2026-12-{number:02}T00:00:00+00:00"


@pytest.fixture
def three_days(pin_now: Callable[[datetime], None]) -> None:
    """The look-back since 15 December is made on the 17th."""
    pin_now(datetime(2026, 12, 17, 6, 0, tzinfo=UTC))


# --- the collector ------------------------------------------------------------------------ #


@pytest.mark.usefixtures("three_days")
async def test_every_work_changed_since_then_is_read_the_oldest_change_first(
    kit: "type[Kit]", online: "MakeCollector"
) -> None:
    api = kit.recorded_day_api()
    api.sweeps = {
        (SWEEP, kit.first): changed(
            kit, {NOTICE: "2026-12-20", NO_CELEX: "2026-12-16", GERMAN: "2026-12-18"}
        )
    }
    async with online(api) as collector:
        [batch] = await look(collector)
        assert dict(collector.skipped) == {"no_celex": 1}
    assert (batch.works, batch.left) == (3, 0)
    assert {(ref.hints["cellar_id"], ref.language) for ref in batch.refs} == {
        (GERMAN, "de"),
        *((NOTICE, language) for language in ("nl", "en", "de", "fr")),
    }
    assert batch.aliases == {
        ref.expression_native_id: ("cellar", ref.hints["cellar_id"]) for ref in batch.refs
    }
    assert set(api.paths()) == {"/webapi/rdf/sparql"}  # not the feed


@pytest.mark.usefixtures("three_days")
async def test_the_oldest_changes_come_in_the_first_batch(
    kit: "type[Kit]", online: "MakeCollector"
) -> None:
    works = [uuid(number) for number in range(90)]
    days = {work: f"2026-12-{28 - number // 10:02}" for number, work in enumerate(works)}
    api = kit.Api(sweeps={(SWEEP, kit.first): changed(kit, days)})
    async with online(api) as collector:
        batches = await look(collector)
    assert [(batch.works, batch.left) for batch in batches] == [(40, 50), (40, 10), (10, 0)]
    asked = [set(kit.cellar_ids(query)) for query in api.queries("?work ?k ?v WHERE")]
    assert asked == [set(works[50:]), set(works[10:50]), set(works[:10])]


async def test_what_the_run_read_already_is_not_asked_again(
    kit: "type[Kit]", online: "MakeCollector", pin_now: Callable[[datetime], None]
) -> None:
    """Neither a work that discovery collected, nor one that it skipped a moment ago."""
    api = kit.recorded_day_api()
    async with online(api) as collector:
        found = [ref async for ref in collector.discover(datetime(2026, 12, 11, tzinfo=UTC))]
        asked = {i for query in api.queries("?work ?k ?v WHERE") for i in kit.cellar_ids(query)}
        assert found
        assert NO_CELEX in asked
        api.sweeps[SWEEP, kit.first] = changed(kit, dict.fromkeys(asked, "2026-12-16"))
        api.requests.clear()
        assert await look(collector) == []
    assert api.queries("?work ?k ?v WHERE") == []


async def test_a_work_that_the_feed_calls_deleted_is_not_read(
    kit: "type[Kit]", online: "MakeCollector", pin_now: Callable[[datetime], None]
) -> None:
    api = kit.recorded_day_api()
    deleted = (NOTICE, "2026-12-16T10:00:00.000+01:00", "delete", ["official-journal-act"])
    api.feed = {1: kit.feed_page([deleted], page=1, more=False)}
    api.sweeps = {(SWEEP, kit.first): changed(kit, {NOTICE: "2026-12-16"})}
    async with online(api) as collector:
        assert [ref async for ref in collector.discover(SINCE)] == []
        assert await look(collector) == []


async def test_discovery_says_how_many_works_it_skipped_and_why(
    day_api: "CellarApi", online: "MakeCollector", pin_now: Callable[[datetime], None]
) -> None:
    async with online(day_api) as collector:
        _ = [ref async for ref in collector.discover(datetime(2026, 12, 11, tzinfo=UTC))]
        assert collector.skipped["no_celex"] == 2  # one from the page, one from the sweep
        assert collector.skipped["out_of_scope_class"] > 1


# --- a list for each day (W79) ---------------------------------------------------------------- #


@pytest.mark.usefixtures("three_days")
async def test_the_look_back_reads_a_list_for_each_day_and_one_for_all(
    kit: "type[Kit]", online: "MakeCollector"
) -> None:
    """On 30 December the one list lacked 204 works that the lists per day had, and these
    lacked 2 that it had."""
    api = kit.Api(
        day_sweeps={
            (day(15), kit.first): changed(kit, {uuid(1): "2026-12-15"}),
            (day(16), kit.first): changed(kit, {uuid(2): "2026-12-16"}),
            (day(17), kit.first): changed(kit, {uuid(3): "2026-12-17"}),
        },
        sweeps={(SWEEP, kit.first): changed(kit, {uuid(2): "2026-12-16", uuid(4): "2026-12-15"})},
    )
    heard = Heard()
    async with online(api) as collector:
        [batch] = await look(collector, listed=heard)
    assert (batch.works, batch.left) == (4, 0)  # each work once
    windows = [
        re.findall(r'\?modified (>=|<) "([^"]+)"', query)
        for query in api.queries("lastModificationDate ?modified")
    ]
    assert windows == [
        [(">=", day(15))],
        [(">=", day(15)), ("<", day(16))],
        [(">=", day(16)), ("<", day(17))],
        [(">=", day(17)), ("<", day(18))],
    ]
    assert heard.all == [(4, None)]


@pytest.mark.usefixtures("three_days")
@pytest.mark.parametrize("a_day", [True, False], ids=["a day", "all days"])
async def test_a_list_that_fails_does_not_lose_the_others(
    a_day: bool, kit: "type[Kit]", online: "MakeCollector"
) -> None:
    api = kit.Api(
        day_sweeps={
            (day(15), kit.first): changed(kit, {uuid(1): "2026-12-15"}),
            (day(16), kit.first): changed(kit, {uuid(2): "2026-12-16"}),
            (day(17), kit.first): changed(kit, {uuid(3): "2026-12-17"}),
        },
        sweeps={(SWEEP, kit.first): changed(kit, {uuid(4): "2026-12-15"})},
        sweep_statuses={(day(16) if a_day else SWEEP, a_day): 500},
    )
    heard = Heard()
    async with online(api) as collector:
        [batch] = await look(collector, listed=heard)
    assert (heard.works, batch.works) == (3, 3)
    assert heard.said.startswith("1 of 4 lists failed: ")
    assert ("2026-12-16" if a_day else "since 2026-12-15") in heard.said
    assert "500" in heard.said


@pytest.mark.usefixtures("three_days")
async def test_the_pages_that_came_before_a_list_failed_are_read(
    kit: "type[Kit]", online: "MakeCollector", monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("lawc.collectors.eu_cellar.collector.PAGE_SIZE", 1)
    page = changed(kit, {uuid(1): "2026-12-15"})
    stuck = {(day(15), kit.first): page, (day(15), f"{kit.cellar}{uuid(1)}"): page}
    heard = Heard()
    async with online(kit.Api(day_sweeps=stuck)) as collector:
        [batch] = await look(collector, listed=heard)
    assert batch.works == 1
    assert "1 of 4 lists failed" in heard.said


async def test_an_outage_ends_the_lists_after_three_failures_in_a_row(
    kit: "type[Kit]", online: "MakeCollector", pin_now: Callable[[datetime], None]
) -> None:
    """Each takes three tries. What came before is still read, and said in few words: a run's
    row keeps 500 characters."""
    pin_now(datetime(2026, 12, 29, tzinfo=UTC))
    api = kit.Api(
        sweeps={(SWEEP, kit.first): changed(kit, {uuid(1): "2026-12-15"})},
        sweep_statuses={(day(number), True): 503 for number in range(16, 30)},
    )
    heard = Heard()
    async with online(api) as collector:
        [batch] = await look(collector, listed=heard)
    assert batch.works == 1
    assert heard.said.startswith(
        "3 of 16 lists failed, 11 not read: 2026-12-16, 2026-12-17, 2026-12-18; "
    )
    assert "503" in heard.said
    assert len(heard.said) < 300
    asked = api.queries("lastModificationDate ?modified")
    assert not any(f'>= "{day(19)}"' in query for query in asked)


@pytest.mark.usefixtures("three_days")
async def test_lists_that_all_failed_are_named_though_there_is_no_work(
    kit: "type[Kit]", online: "MakeCollector"
) -> None:
    statuses = {(SWEEP, False): 503, (day(15), True): 503, (day(16), True): 503}
    heard = Heard()
    async with online(kit.Api(sweep_statuses=statuses)) as collector:
        assert await look(collector, listed=heard) == []
    assert "3 of 4 lists failed, 1 not read" in heard.said


@pytest.mark.usefixtures("three_days")
async def test_an_error_between_the_lists_loses_nothing_of_those_before(
    kit: "type[Kit]", online: "MakeCollector", monkeypatch: pytest.MonkeyPatch
) -> None:
    """A long pause, for example, is no error of a list: it leaves in the middle of them."""
    api = kit.Api(
        sweeps={(SWEEP, kit.first): changed(kit, {uuid(1): "2026-12-15", uuid(2): "2026-12-16"})},
        sweep_statuses={(day(15), True): 500},
    )
    heard = Heard()
    async with online(api) as collector:
        sweep = collector._sweep

        async def broken(start: datetime, end: datetime | None) -> Any:
            if end is not None and start.day == 16:
                yield uuid(3), start  # the first page came
                raise PauseTooLongError("publications.europa.eu", "too long")
            async for found in sweep(start, end):
                yield found

        monkeypatch.setattr(collector, "_sweep", broken)
        with pytest.raises(PauseTooLongError):
            await look(collector, listed=heard)
    assert heard.works == 3
    assert heard.said.startswith("1 of 4 lists failed, 2 not read: 2026-12-15; ")


def test_the_reason_of_a_list_comes_before_its_long_address() -> None:
    address = f"https://publications.europa.eu/webapi/rdf/sparql?query={'x' * 2000}"
    at = datetime(2026, 12, 31, tzinfo=UTC)
    result = FetchResult(address, address, FetchOutcome.ERROR, 502, "Bad Gateway", 3, at)
    assert _in_short(FetchFailedError(result)) == (
        "error (HTTP 502) for https://publications.europa.eu/webapi/rdf/sparql: Bad Gateway"
    )
    away = FetchResult(address, address, FetchOutcome.ERROR, None, "ReadTimeout", 3, at)
    assert _in_short(FetchFailedError(away)).endswith("/webapi/rdf/sparql: ReadTimeout")


@pytest.mark.usefixtures("three_days")
async def test_no_list_is_asked_for_when_the_time_is_up(
    kit: "type[Kit]", online: "MakeCollector"
) -> None:
    api = kit.Api(sweeps={(SWEEP, kit.first): changed(kit, {uuid(1): "2026-12-15"})})
    time_left = iter([True, True, False])
    heard = Heard()
    async with online(api) as collector:
        [batch] = [
            found async for found in collector.look_back(SINCE, lambda: next(time_left), heard)
        ]
    assert batch.works == 1
    assert heard.said == "0 of 4 lists failed, 2 not read"
    assert len(api.queries("lastModificationDate ?modified")) == 2


@pytest.mark.usefixtures("three_days")
@pytest.mark.parametrize("number", [15, 17], ids=["the first day", "the last"])
async def test_a_refusal_ends_the_look_back_at_once(
    number: int, kit: "type[Kit]", online: "MakeCollector"
) -> None:
    """The last list too: no request comes after it that would meet the closed host."""
    api = kit.Api(sweep_statuses={(day(number), True): 403})
    async with online(api) as collector:
        with pytest.raises(CollectorError, match="403"):
            await look(collector)
    assert len(api.requests) == number - 13


# --- the real case, in whole runs ------------------------------------------------------------ #


MakeEnv = Callable[["CellarApi"], RunEnvironment]


@pytest.fixture
async def make_env(fresh_database_url: str) -> AsyncIterator[MakeEnv]:
    engine = create_async_engine(fresh_database_url, poolclass=NullPool)
    store = InMemoryBlobStore()

    def make(api: "CellarApi") -> RunEnvironment:
        return RunEnvironment(
            engine=engine,
            session_factory=create_session_factory(engine),
            blobstore=store,
            transport=api.transport(),
            clock=ManualClock(),
        )

    try:
        yield make
    finally:
        await engine.dispose()


def the_case(kit: "type[Kit]", name: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = json.loads(kit.recorded(name))["results"]["bindings"]
    return rows


async def test_a_work_described_incompletely_for_days_is_collected_when_it_is_complete(
    kit: "type[Kit]",
    eu_cellar: RegisteredSource,
    make_env: MakeEnv,
) -> None:
    incomplete = the_case(kit, "sparql-metadata-2026-12-28-1245-incomplete.json")
    complete = the_case(kit, "sparql-metadata-2026-12-28-0835-complete.json")
    dates = [
        row["v"]["value"] for row in (*incomplete, *complete) if row["k"]["value"] == "modified"
    ]
    assert dates == ["2026-12-22T19:55:25.833+01:00"] * 2

    # The day of the change: the search by date names the work, and it has no text formats.
    window = datetime(2026, 12, 21, tzinfo=UTC)
    page = changed(kit, {REAL: "2026-12-22"})
    api = kit.Api(rows=incomplete, sweeps={(window.isoformat(), kit.first): page})
    env = make_env(api)
    first = await run_pipeline(env, eu_cellar, since=window, verdicts=HealthEvaluator())
    assert first.publish.verdict is RunVerdict.PUBLISHABLE
    async with env.session_factory() as session:
        stats = (await session.get_one(Run, first.run.run_id)).stats
        assert stats["skipped"] == {"no_text_language": 1}
        assert (await session.scalars(select(Expression.id))).all() == []

    # Days later: complete, with the same date, so only the look-back's search names it.
    body = (kit.fixtures / "gdpr_consolidated_en.raw.zip").read_bytes()
    days = eu_cellar.config.schedule.look_back_days
    start = datetime.combine(datetime.now(UTC).date() - timedelta(days=days), time(), tzinfo=UTC)
    api = kit.Api(
        rows=complete,
        sweeps={(start.isoformat(), kit.first): page},
        files={(REAL, "ENG", "fmx4"): body},  # another act's text: this test is about the work
    )
    env = make_env(api)
    later = await run_pipeline(
        env, eu_cellar, since=datetime(2026, 12, 27, tzinfo=UTC), verdicts=HealthEvaluator()
    )
    async with env.session_factory() as session:
        stats = (await session.get_one(Run, later.run.run_id)).stats["look_back"]
        rows = (await session.scalars(select(Expression.native_id))).all()
    assert (stats["works"], stats["found"]) == (1, 4), stats
    assert (stats["collected"], stats["failures"]) == (1, {"fetch": 3}), stats  # no other file here
    assert later.run.discovered == 0
    assert rows == [f"{REAL}.en"]


async def test_an_answer_in_part_takes_nothing_from_a_published_law(
    kit: "type[Kit]", eu_cellar: RegisteredSource, make_env: MakeEnv
) -> None:
    """W78, as run 63 met it: the same modification date, and most titles gone. (Edited: the
    recorded complete answer without them, its CELEX, its dates and its ELI.)"""
    complete = [
        row
        for row in the_case(kit, "sparql-metadata-2026-12-28-0835-complete.json")
        if row["k"]["value"] != "format" or row["v"]["value"].startswith("ENG|")
    ]
    gone = {"celex", "eli", "date_document", "date_entry_into_force", "id_document"}
    part = [
        row
        for row in complete
        if row["k"]["value"] not in gone
        and (row["k"]["value"] != "title" or row["v"]["value"][:3] in ("BUL", "ENG"))
    ]
    part.append(next(row for row in complete if row["k"]["value"] == "celex"))  # else skipped
    since = datetime(2026, 12, 21, tzinfo=UTC)
    sweeps = {(since.isoformat(), kit.first): changed(kit, {REAL: "2026-12-22"})}
    files = {(REAL, "ENG", "fmx4"): (kit.fixtures / "gdpr_consolidated_en.raw.zip").read_bytes()}

    async def published(rows: list[dict[str, Any]]) -> tuple[dict[str, Any], ...]:
        env = make_env(kit.Api(rows=rows, sweeps=sweeps, files=files))
        outcome = await run_pipeline(env, eu_cellar, since=since, verdicts=HealthEvaluator())
        async with env.session_factory() as session:
            row = (await session.scalars(select(Expression))).one()
            work = (await session.scalars(select(Work))).one()
            stats = (await session.get_one(Run, outcome.run.run_id)).stats["publish"]
        return {"title": row.title, **row.source_metadata}, work.source_metadata, stats

    expression, work, _ = await published(complete)
    assert len(work["titles"]) > 20 and {"celex", "eli", "date_document"} <= expression.keys()
    assert (await published(part))[:2] == (expression, work)
    _, _, stats = await published(part)
    assert (stats["unchanged"], stats["metadata_updates"], stats["kept_works"]) == (1, 0, 1)
    assert {"work.metadata.titles", "expression.metadata.eli"} <= stats["kept"].keys()


async def test_an_act_is_collected_once_the_eu_has_dated_it(
    kit: "type[Kit]", eu_cellar: RegisteredSource, make_env: MakeEnv
) -> None:
    """CELLAR's answers lacked the dates of seven acts for a time. Their run is not judged by
    it, and a later look-back collects them."""
    act = uuid(1)
    oj_act = "http://publications.europa.eu/ontology/cdm#official-journal-act"
    facts = [("type", oj_act), ("format", "ENG|fmx4")]
    undated = [
        {"work": {"value": f"{kit.cellar}{act}"}, "k": {"value": k}, "v": {"value": v}}
        for k, v in facts
    ]
    date_row = {"k": {"value": "date_publication"}, "v": {"value": "2026-12-22"}}
    window = datetime(2026, 12, 21, tzinfo=UTC)
    days = eu_cellar.config.schedule.look_back_days
    start = datetime.combine(datetime.now(UTC).date() - timedelta(days=days), time(), tzinfo=UTC)
    page = changed(kit, {act: "2026-12-22"})
    files = {(act, "ENG", "fmx4"): (kit.fixtures / "gdpr_consolidated_en.raw.zip").read_bytes()}

    async def day(rows: list[dict[str, Any]], since: datetime) -> tuple[RunVerdict, Run]:
        sweeps = {(at.isoformat(), kit.first): page for at in (window, start)}
        env = make_env(kit.Api(rows=rows, sweeps=sweeps, files=files))
        outcome = await run_pipeline(env, eu_cellar, since=since, verdicts=HealthEvaluator())
        async with env.session_factory() as session:
            return outcome.publish.verdict, await session.get_one(Run, outcome.run.run_id)

    verdict, run = await day(undated, window)
    assert (verdict, run.stats["failures"]) == (RunVerdict.PUBLISHABLE, {})
    assert run.stats["skipped"] == {"no_start_date": 1}
    later = datetime(2026, 12, 27, tzinfo=UTC)
    _, run = await day([*undated, {"work": undated[0]["work"], **date_row}], later)
    assert run.stats["look_back"]["collected"] == 1


async def test_a_refusal_of_an_incomplete_description_does_not_block_the_complete_one(
    kit: "type[Kit]", eu_cellar: RegisteredSource, make_env: MakeEnv
) -> None:
    """The same work. Without its Formex in the answer, the English text was read from an
    XHTML file that holds nothing. (Edited: the recorded answer without its `fmx4` rows.)"""
    complete = the_case(kit, "sparql-metadata-2026-12-28-0835-complete.json")
    rows = [
        row
        for row in complete
        if row["k"]["value"] != "format" or row["v"]["value"].startswith("ENG|")
    ]
    without = [row for row in rows if row["v"]["value"] != "ENG|fmx4"]
    window = datetime(2026, 12, 21, tzinfo=UTC)
    days = eu_cellar.config.schedule.look_back_days
    start = datetime.combine(datetime.now(UTC).date() - timedelta(days=days), time(), tzinfo=UTC)
    page = changed(kit, {REAL: "2026-12-22"})
    files = {
        (REAL, "ENG", "xhtml"): b"<html/>",
        (REAL, "ENG", "fmx4"): (kit.fixtures / "gdpr_consolidated_en.raw.zip").read_bytes(),
    }

    async def day(rows: list[dict[str, Any]], since: datetime) -> tuple[int, dict[str, Any]]:
        sweeps = {(at.isoformat(), kit.first): page for at in (window, start)}
        api = kit.Api(rows=rows, sweeps=sweeps, files=files)
        env = make_env(api)
        outcome = await run_pipeline(env, eu_cellar, since=since, verdicts=HealthEvaluator())
        async with env.session_factory() as session:
            stats = (await session.get_one(Run, outcome.run.run_id)).stats["look_back"]
        return sum("/resource/cellar/" in path for path in api.paths()), stats

    later = datetime(2026, 12, 27, tzinfo=UTC)
    downloads, _ = await day(without, window)  # the normal part refuses it
    assert downloads == 2  # the address, and the file behind it
    downloads, stats = await day(without, later)
    assert (downloads, stats["refused_before"]) == (0, 1)
    downloads, stats = await day(rows, later)
    assert (stats["collected"], stats["refused_before"]) == (1, 0)


@pytest.mark.parametrize("fault", ["parse", "fetch"])
async def test_a_refusal_of_the_second_choice_does_not_block_the_first(
    fault: str, kit: "type[Kit]", eu_cellar: RegisteredSource, make_env: MakeEnv
) -> None:
    """CELLAR lists the Formex and does not serve it, so the XHTML is read, and refused or
    over the limit. The description is the same when the Formex comes."""
    formex = (kit.fixtures / "gdpr_consolidated_en.raw.zip").read_bytes()
    limit = len(formex) + 1000
    hosts = {
        host: policy.model_copy(update={"max_body_bytes": limit})
        for host, policy in eu_cellar.config.hosts.items()
    }
    source = replace(eu_cellar, config=eu_cellar.config.model_copy(update={"hosts": hosts}))
    rows = [
        row
        for row in the_case(kit, "sparql-metadata-2026-12-28-0835-complete.json")
        if row["k"]["value"] != "format" or row["v"]["value"].startswith("ENG|")
    ]
    days = eu_cellar.config.schedule.look_back_days
    start = datetime.combine(datetime.now(UTC).date() - timedelta(days=days), time(), tzinfo=UTC)
    sweeps = {(start.isoformat(), kit.first): changed(kit, {REAL: "2026-12-22"})}
    files = {(REAL, "ENG", "xhtml"): b"<html/>" if fault == "parse" else b" " * (limit + 1)}
    late = {(REAL, "ENG", "fmx4"): formex}
    results = []
    for served in (files, files | late):
        env = make_env(kit.Api(rows=rows, sweeps=sweeps, files=served))
        since = datetime(2026, 12, 27, tzinfo=UTC)
        outcome = await run_pipeline(env, source, since=since, verdicts=HealthEvaluator())
        async with env.session_factory() as session:
            stats = (await session.get_one(Run, outcome.run.run_id)).stats["look_back"]
        results.append((stats["failures"], stats["collected"], stats["refused_before"]))
    assert results == [({fault: 1}, 0, 0), ({}, 1, 0)]


async def test_a_text_that_was_kept_is_read_again_once_the_formex_is_back(
    kit: "type[Kit]", eu_cellar: RegisteredSource, make_env: MakeEnv
) -> None:
    """W78: the EU changes a notice while its Formex is missing. The XHTML does not replace the
    published text. The look-back asks for no file while CELLAR lists only XHTML, and collects the
    new Formex when it is there, with the event of the change. (Edited: the recorded answer in
    English only, and a word in the file.)"""
    # One law that changes is all there is here: the hold rule would keep the run back.
    health = eu_cellar.config.health.model_copy(update={"change_threshold": 1.0})
    source = replace(eu_cellar, config=eu_cellar.config.model_copy(update={"health": health}))
    formex = (kit.fixtures / "oj_c_notice_en.raw.zip").read_bytes()
    xhtml = (kit.fixtures / "oj_c_notice_xhtml.raw.xhtml").read_bytes()
    recorded = json.loads(kit.recorded("sparql-metadata-2026-12-11-p1.json"))
    full = [
        row
        for row in recorded["results"]["bindings"]
        if row["work"]["value"].endswith(CHANGED_NOTICE)
        and (row["k"]["value"] != "format" or row["v"]["value"].startswith("ENG|"))
    ]
    no_formex = [row for row in full if row["v"]["value"] != "ENG|fmx4"]
    window, later = (datetime(2026, 12, day, tzinfo=UTC) for day in (21, 27))
    days = eu_cellar.config.schedule.look_back_days
    start = datetime.combine(datetime.now(UTC).date() - timedelta(days=days), time(), tzinfo=UTC)
    page = changed(kit, {CHANGED_NOTICE: "2026-12-22"})

    async def day(
        rows: list[dict[str, Any]], file: bytes, since: datetime
    ) -> tuple[int, dict[str, Any], dict[str, Any]]:
        files = {(CHANGED_NOTICE, "ENG", "xhtml"): xhtml, (CHANGED_NOTICE, "ENG", "fmx4"): file}
        sweeps = {(at.isoformat(), kit.first): page for at in (window, start)}
        api = kit.Api(rows=rows, sweeps=sweeps, files=files)
        env = make_env(api)
        outcome = await run_pipeline(env, source, since=since, verdicts=HealthEvaluator())
        assert outcome.publish.verdict is RunVerdict.PUBLISHABLE, outcome.publish.reason
        async with env.session_factory() as session:
            stats = (await session.get_one(Run, outcome.run.run_id)).stats
        downloads = sum("/resource/cellar/" in path for path in api.paths())
        return downloads, stats["look_back"], stats["publish"]

    await day(full, formex, window)
    _, _, publish = await day(no_formex, formex, window)
    assert publish["kept_texts"] == [f"{CHANGED_NOTICE}.en"]
    downloads, looked, _ = await day(no_formex, formex, later)
    assert (downloads, looked["found"]) == (0, 0)
    new = edited_zip(formex, b"European Union law", b"the law of the Union")
    downloads, looked, publish = await day(full, new, later)
    assert (downloads > 0, looked["texts_again"], looked["collected"]) == (True, 1, 1)
    assert (publish["corrections"], publish["kept_texts"]) == (1, [])
    downloads, looked, _ = await day(full, new, later)  # and not every day after that
    assert (downloads, looked["found"]) == (0, 0)


async def look_back_of_a_run(
    kit: "type[Kit]",
    source: RegisteredSource,
    make_env: MakeEnv,
    works: dict[str, str],
    failing: Callable[[str], dict[tuple[str, bool], int]],
) -> dict[str, Any]:
    """What a whole run says of its look-back. The one list names `works`, and `failing` gives
    the lists that fail, from the day of the first one."""
    days = source.config.schedule.look_back_days
    first = datetime.combine(datetime.now(UTC).date() - timedelta(days=days), time(), tzinfo=UTC)
    oj_act = "http://publications.europa.eu/ontology/cdm#official-journal-act"
    facts = [("type", oj_act), ("format", "ENG|fmx4"), ("date_publication", "2026-12-22")]
    rows = [
        {"work": {"value": f"{kit.cellar}{work}"}, "k": {"value": k}, "v": {"value": v}}
        for work in works
        for k, v in facts
    ]
    body = (kit.fixtures / "gdpr_consolidated_en.raw.zip").read_bytes()
    api = kit.Api(
        rows=rows,
        sweeps={(first.isoformat(), kit.first): changed(kit, works)},
        sweep_statuses=failing(first.isoformat()),
        files={(work, "ENG", "fmx4"): body for work in works},
    )
    env = make_env(api)
    since = datetime.now(UTC) - timedelta(days=2)
    outcome = await run_pipeline(env, source, since=since, verdicts=HealthEvaluator())
    async with env.session_factory() as session:
        stats: dict[str, Any] = (await session.get_one(Run, outcome.run.run_id)).stats["look_back"]
    return stats


async def test_a_run_names_a_list_that_failed_when_its_limit_ends_the_look_back(
    kit: "type[Kit]",
    eu_cellar: RegisteredSource,
    make_env: MakeEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("lawc.runs.look_back.MAX_DOCUMENTS", 1)
    monkeypatch.setattr("lawc.collectors.eu_cellar.collector.METADATA_BATCH", 1)
    works = {uuid(number): "2026-12-22" for number in (1, 2, 3)}
    stats = await look_back_of_a_run(
        kit, eu_cellar, make_env, works, lambda first: {(first, True): 500}
    )
    assert (stats["collected"], stats["works_waiting"]) == (1, 2)
    assert stats["error"].startswith("1 of 16 lists failed: ")


async def test_a_run_reads_the_one_list_when_the_first_three_days_fail(
    kit: "type[Kit]", eu_cellar: RegisteredSource, make_env: MakeEnv
) -> None:
    def three(first: str) -> dict[tuple[str, bool], int]:
        start = datetime.fromisoformat(first)
        return {((start + timedelta(days=n)).isoformat(), True): 500 for n in range(3)}

    works = {uuid(number): "2026-12-22" for number in range(1, 15)}
    stats = await look_back_of_a_run(kit, eu_cellar, make_env, works, three)
    assert stats["works"] == 14
    assert stats["error"].startswith("3 of 16 lists failed, 12 not read: ")


async def test_the_daily_run_looks_back_fourteen_days(eu_cellar: RegisteredSource) -> None:
    assert eu_cellar.config.schedule.look_back_days == 14
