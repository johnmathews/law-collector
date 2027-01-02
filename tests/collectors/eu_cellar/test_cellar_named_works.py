"""A backfill of named works (W51): `lawc backfill eu_cellar --route sparql --works ID ...`.

Run 40 published without 113 documents of 38 works, and no window holds just those works.
Such a run reads the works it is given and nothing else, has no window, and is judged,
published and recovered like any other backfill.
"""

import json
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from lawc.blobstore import InMemoryBlobStore
from lawc.collectors.base import CollectorError
from lawc.collectors.eu_cellar.collector import MAX_NAMED_WORKS
from lawc.collectors.registry import RegisteredSource, load_source_package
from lawc.db.models import ChangeEvent, Run, RunKind, RunStatus, RunVerdict
from lawc.db.session import create_session_factory
from lawc.fetch import ManualClock
from lawc.health import HealthEvaluator
from lawc.pipeline import run_pipeline
from lawc.pipeline.service import published_since, republish_run
from lawc.pipeline.staging import StagingSink
from lawc.runs.reparse import ReparseRefusedError, reparse_run
from lawc.runs.service import RunEnvironment, check_arguments, run_source

if TYPE_CHECKING:
    from tests.collectors.eu_cellar.conftest import CellarApi, Kit, MakeCollector

FIXTURES = Path(__file__).resolve().parents[3] / "src/lawc/collectors/eu_cellar/fixtures"
CASE = "xhtml_zip_decision_with_agreement_nl"
WORK = "194b13aa-f23a-4a19-85b5-ef8a4c2e2902"  # Decision 2010/652/EU, Dutch as two files
NOTICE = "006550d7-f504-11f1-a9c0-01aa75ed71a1"  # an OJ C notice, four languages
GERMAN = "7091b475-f503-11f1-a9c0-01aa75ed71a1"  # a corrigendum, German only
COUNCIL = "526a311c-f320-11f1-a9c0-01aa75ed71a1"  # a Council document: out of scope
NO_CELEX = "01d045f0-f49f-11f1-a9c0-01aa75ed71a1"  # a consolidation without a CELEX
UNKNOWN = "00000000-0000-4000-8000-000000000000"
SPARQL = "sparql"


def many(count: int) -> list[str]:
    return [f"00000000-0000-4000-8000-{number:012x}" for number in range(count)]


# --- the list ------------------------------------------------------------------------ #


async def test_only_the_named_works_are_discovered(
    day_api: "CellarApi", online: "MakeCollector"
) -> None:
    async with online(day_api) as collector:
        refs = [ref async for ref in collector.named_works([NOTICE, GERMAN], route=SPARQL)]
    assert [(ref.hints["cellar_id"], ref.language) for ref in refs] == [
        *((NOTICE, language) for language in ("nl", "en", "de", "fr")),
        (GERMAN, "de"),
    ]
    assert {ref.route for ref in refs} == {SPARQL}
    # The date the sweep would have given, from the work's metadata.
    assert refs[-1].source_modified == datetime(2026, 12, 11, 11, 16, 17, 544000, tzinfo=UTC)
    assert day_api.paths() == ["/webapi/rdf/sparql"]  # one metadata query: no feed, no sweep


async def test_works_that_cannot_be_collected_are_named_before_any_document(
    day_api: "CellarApi", online: "MakeCollector"
) -> None:
    async with online(day_api) as collector:
        with pytest.raises(CollectorError) as caught:
            named = [NOTICE, UNKNOWN, COUNCIL, NO_CELEX]
            _ = [ref async for ref in collector.named_works(named, route=SPARQL)]
    message = str(caught.value)
    assert "3 of the 4 named works" in message
    for work, reason in (
        (UNKNOWN, "no_metadata"),
        (COUNCIL, "out_of_scope_class"),
        (NO_CELEX, "no_celex"),
    ):
        assert f"{work} ({reason})" in message
    assert NOTICE not in message


async def test_a_work_without_a_text_in_the_four_languages_is_named(
    kit: "type[Kit]", online: "MakeCollector"
) -> None:
    api = kit.recorded_day_api()
    api.rows = [
        row
        for row in api.rows
        if not (row["work"]["value"].endswith(GERMAN) and row["k"]["value"] == "format")
    ]
    async with online(api) as collector:
        with pytest.raises(CollectorError, match=rf"{GERMAN} \(no_text_language\)"):
            _ = [ref async for ref in collector.named_works([NOTICE, GERMAN], route=SPARQL)]


def check(source: RegisteredSource, works: list[str], **changed: Any) -> str:
    arguments: dict[str, Any] = {
        "kind": RunKind.BACKFILL,
        "since": None,
        "window": None,
        "route": SPARQL,
        **changed,
    }
    return check_arguments(source, works=works, **arguments)


def test_a_malformed_id_is_refused_and_every_one_is_named(eu_cellar: RegisteredSource) -> None:
    with pytest.raises(ValueError, match="not a CELLAR work id") as caught:
        check(eu_cellar, [NOTICE, "32016R0679", NOTICE.upper(), f"{NOTICE}\n"])
    for bad in ("32016R0679", NOTICE.upper(), f"{NOTICE}\n"):
        assert repr(bad) in str(caught.value)


def test_the_list_has_an_upper_limit_and_counts_a_duplicate_once(
    eu_cellar: RegisteredSource,
) -> None:
    works = many(MAX_NAMED_WORKS)
    assert check(eu_cellar, [*works, *works]) == SPARQL
    with pytest.raises(ValueError, match=f"{MAX_NAMED_WORKS + 1} works.*{MAX_NAMED_WORKS}"):
        check(eu_cellar, many(MAX_NAMED_WORKS + 1))
    with pytest.raises(ValueError, match="names no work"):
        check(eu_cellar, [])


@pytest.mark.parametrize(
    ("changed", "message"),
    [
        ({"route": None}, "sparql"),
        ({"route": "sparql-acts-in-force"}, "sparql"),
        ({"window": (date(2026, 12, 11), date(2026, 12, 11))}, "window"),
        ({"kind": RunKind.MANUAL}, "backfill"),
    ],
)
def test_named_works_go_through_the_sparql_backfill_only(
    eu_cellar: RegisteredSource, changed: dict[str, Any], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        check(eu_cellar, [NOTICE], **changed)


# --- the run ------------------------------------------------------------------------- #


def zip_api(kit: "type[Kit]", *, served: bool = True) -> "CellarApi":
    """CELLAR with the decision whose Dutch text is several files, and nothing else."""
    meta = json.loads((FIXTURES / f"{CASE}.meta.json").read_bytes())
    metadata = {**meta["ref"]["hints"]["metadata"], "format": ["NLD|xhtml"]}
    rows = [
        {
            "work": {"type": "uri", "value": f"{kit.cellar}{WORK}"},
            "k": {"type": "literal", "value": key},
            "v": {"type": "literal", "value": value},
        }
        for key, values in metadata.items()
        for value in values
    ]
    body = (FIXTURES / f"{CASE}.raw.zip").read_bytes()
    return kit.Api(rows=rows, files={(WORK, "NLD", "xhtml-zip"): body} if served else {})


MakeEnvironment = Callable[["CellarApi"], RunEnvironment]


@pytest.fixture
async def environment(fresh_database_url: str) -> AsyncIterator[MakeEnvironment]:
    engine = create_async_engine(fresh_database_url, poolclass=NullPool)

    def make(api: "CellarApi") -> RunEnvironment:
        return RunEnvironment(
            engine=engine,
            session_factory=create_session_factory(engine),
            blobstore=InMemoryBlobStore(),
            transport=api.transport(),
            clock=ManualClock(),
        )

    try:
        yield make
    finally:
        await engine.dispose()


async def the_run(env: RunEnvironment, run_id: int) -> Run:
    async with env.session_factory() as session:
        run = await session.get(Run, run_id)
    assert run is not None
    return run


async def added(env: RunEnvironment) -> int:
    async with env.session_factory() as session:
        return len((await session.scalars(select(ChangeEvent.id))).all())


async def test_a_run_of_one_named_work_publishes_and_leaves_the_daily_window(
    kit: "type[Kit]",
    eu_cellar: RegisteredSource,
    environment: MakeEnvironment,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("INFO", logger="lawc.runs")
    env = environment(zip_api(kit))
    outcome = await run_pipeline(
        env,
        eu_cellar,
        kind=RunKind.BACKFILL,
        route=SPARQL,
        works=[WORK, WORK],
        verdicts=HealthEvaluator(),
    )
    assert outcome.publish is not None
    assert outcome.publish.verdict is RunVerdict.PUBLISHABLE
    assert (outcome.run.discovered, outcome.run.parsed, outcome.run.withdrawn) == (1, 1, 0)
    assert await added(env) == 1
    run = await the_run(env, outcome.run.run_id)
    assert (run.kind, run.stats["route"], run.stats["window"]) == (RunKind.BACKFILL, SPARQL, None)
    assert run.stats["works"] == [WORK]  # named twice, counted once
    # A run killed before its stats are written leaves its list in the log.
    [started] = [record for record in caplog.records if record.message == "run started"]
    assert started.__dict__["works"] == [WORK]


@pytest.mark.parametrize("earlier_primary_run", [False, True])
async def test_the_daily_window_starts_as_if_named_works_never_ran(
    kit: "type[Kit]",
    eu_cellar: RegisteredSource,
    environment: MakeEnvironment,
    earlier_primary_run: bool,
) -> None:
    """The first lookback is set to 9 days: eu_cellar's own equals its overlap, so a start
    moved by this run would look the same as one that is not."""
    schedule = eu_cellar.config.schedule.model_copy(update={"initial_lookback_days": 9})
    config = eu_cellar.config.model_copy(update={"schedule": schedule})
    source = replace(eu_cellar, config=config)
    env = environment(zip_api(kit))
    outcome = await run_pipeline(
        env,
        source,
        kind=RunKind.BACKFILL,
        route=SPARQL,
        works=[WORK],
        verdicts=HealthEvaluator(),
    )
    named = await the_run(env, outcome.run.run_id)
    assert named.verdict is RunVerdict.PUBLISHABLE
    expected = datetime.now(UTC) - timedelta(days=9)
    if earlier_primary_run:
        started = datetime.now(UTC) - timedelta(days=5)
        expected = started - timedelta(hours=schedule.overlap_hours)
        async with env.session_factory.begin() as session:
            session.add(
                Run(
                    source_id=named.source_id,
                    kind=RunKind.SCHEDULED,
                    status=RunStatus.SUCCEEDED,
                    verdict=RunVerdict.PUBLISHABLE,
                    started_at=started,
                    finished_at=started,
                    stats={"route": source.create().routes()[0].name},
                )
            )
    start = await published_since(env, source)
    assert abs(expected - start) < timedelta(minutes=1)


async def test_a_run_whose_documents_all_fail_is_not_published(
    kit: "type[Kit]", eu_cellar: RegisteredSource, environment: MakeEnvironment
) -> None:
    env = environment(zip_api(kit, served=False))
    outcome = await run_pipeline(
        env,
        eu_cellar,
        kind=RunKind.BACKFILL,
        route=SPARQL,
        works=[WORK],
        verdicts=HealthEvaluator(),
    )
    assert (outcome.run.discovered, outcome.run.failed) == (1, 1)
    assert outcome.publish is not None
    assert outcome.publish.verdict is RunVerdict.QUARANTINED
    assert "1 of 1 documents could not be fetched" in outcome.publish.reason
    assert await added(env) == 0


async def test_a_work_the_eu_does_not_know_fails_the_run_before_any_download(
    kit: "type[Kit]", eu_cellar: RegisteredSource, environment: MakeEnvironment
) -> None:
    api = zip_api(kit)
    env = environment(api)
    outcome = await run_pipeline(
        env,
        eu_cellar,
        kind=RunKind.BACKFILL,
        route=SPARQL,
        works=[WORK, UNKNOWN],
        verdicts=HealthEvaluator(),
    )
    assert (outcome.run.status, outcome.run.discovered) == ("failed", 0)
    assert outcome.publish is not None
    assert outcome.publish.verdict is RunVerdict.QUARANTINED
    assert UNKNOWN in outcome.publish.reason
    assert not [path for path in api.paths() if path.startswith("/resource/")]


async def test_a_dead_publish_of_named_works_is_published_again(
    kit: "type[Kit]", eu_cellar: RegisteredSource, environment: MakeEnvironment
) -> None:
    env = environment(zip_api(kit))
    dead = await run_source(
        env,
        eu_cellar,
        kind=RunKind.BACKFILL,
        route=SPARQL,
        works=[WORK],
        sink=StagingSink(env.session_factory),
    )
    assert (await the_run(env, dead.run_id)).verdict is None
    again = await republish_run(
        env, eu_cellar, dead.run_id, provider=HealthEvaluator(), retention=timedelta(days=3)
    )
    assert again.status == "published"
    assert (await the_run(env, dead.run_id)).verdict is RunVerdict.PUBLISHABLE
    assert await added(env) == 1


@pytest.mark.parametrize("all_documents", [False, True])
async def test_a_reparse_of_named_works_is_refused_with_the_way_back(
    kit: "type[Kit]",
    eu_cellar: RegisteredSource,
    environment: MakeEnvironment,
    all_documents: bool,
) -> None:
    env = environment(zip_api(kit))
    past = await run_source(env, eu_cellar, kind=RunKind.BACKFILL, route=SPARQL, works=[WORK])
    with pytest.raises(ReparseRefusedError, match="named works") as caught:
        await reparse_run(env, eu_cellar, past.run_id, all_documents=all_documents)
    assert "lawc backfill eu_cellar --route sparql --works" in str(caught.value)


def test_a_source_without_named_works_refuses_them() -> None:
    nl_bwb = load_source_package(FIXTURES.parents[1] / "nl_bwb")
    with pytest.raises(ValueError, match="nl_bwb cannot collect named works"):
        check(nl_bwb, ["BWBR0001840"], route="sru")
