"""Collecting publications by their identifiers (`lawc backfill nl_op --works`).

The SRU answers are recorded: the one for stcrt-2026-46054, and the one for a number that no
publication has."""

from collections.abc import AsyncIterator
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from lawc.blobstore import InMemoryBlobStore
from lawc.collectors.base import CollectorError
from lawc.collectors.nl_op.collector import MAX_NAMED_WORKS, SRU_HOST
from lawc.collectors.registry import RegisteredSource
from lawc.db.models import ChangeEvent, Run, RunKind, RunVerdict, Work
from lawc.db.session import create_session_factory
from lawc.fetch import ManualClock
from lawc.health import HealthEvaluator
from lawc.pipeline import run_pipeline
from lawc.runs.service import RunEnvironment, check_arguments

if TYPE_CHECKING:
    from tests.collectors.nl_op.conftest import Kit, MakeCollector, OpApi

KNOWN, UNKNOWN = "stcrt-2026-46054", "stcrt-2026-9999999"


@pytest.fixture
def api(kit: "type[Kit]") -> "OpApi":
    api = kit.Api()
    for identifier in (KNOWN, UNKNOWN):
        api.by_identifier[identifier] = kit.recorded(f"sru-identifier-{identifier}.xml")
    return api


def check(source: RegisteredSource, works: list[str], **changed: Any) -> str:
    arguments: dict[str, Any] = {
        "kind": RunKind.BACKFILL,
        "since": None,
        "window": None,
        "route": "sru",
        **changed,
    }
    return check_arguments(source, works=works, **arguments)


async def test_one_publication_is_found_by_its_identifier(
    api: "OpApi", kit: "type[Kit]", online: "MakeCollector"
) -> None:
    async with online(api) as collector:
        [ref] = [ref async for ref in collector.named_works([KNOWN], route="sru")]
    assert (ref.native_id, ref.route, ref.url) == (
        KNOWN,
        "sru",
        kit.xml_url("stcrt", "2026", KNOWN),
    )
    assert ref.source_modified == datetime(2026, 12, 22, 8, 35, 28, 300280, tzinfo=UTC)
    assert len(api.requests) == 1  # no day slice, no event file


async def test_the_last_of_two_records_counts_as_in_a_daily_run(
    api: "OpApi", kit: "type[Kit]", online: "MakeCollector"
) -> None:
    row = {"id": KNOWN, "collection": "stcrt", "group": "2026", "name": "Staatscourant"}
    api.by_identifier[KNOWN] = kit.sru_response([{**row, "xml": False}, row])
    async with online(api) as collector:
        [ref] = [ref async for ref in collector.named_works([KNOWN], route="sru")]
    assert ref.url == kit.xml_url("stcrt", "2026", KNOWN)


async def test_publications_that_cannot_be_collected_are_named_before_any_download(
    api: "OpApi", kit: "type[Kit]", online: "MakeCollector"
) -> None:
    rows: list[dict[str, Any]] = [
        {"id": "kst-1-2", "collection": "kst", "group": "1", "name": "Kamerstuk", "xml": False},
        {"id": "gmb-2026-1", "collection": "gmb", "group": "2026", "name": "Gemeenteblad"},
    ]
    for row in rows:
        api.by_identifier[row["id"]] = kit.sru_response([row])
    # An answer about another publication is none about this one.
    api.by_identifier["stb-2026-1"] = api.by_identifier[KNOWN]
    async with online(api) as collector:
        with pytest.raises(CollectorError) as caught:
            named = [KNOWN, UNKNOWN, "kst-1-2", "gmb-2026-1", "stb-2026-1"]
            _ = [ref async for ref in collector.named_works(named, route="sru")]
    message = str(caught.value)
    assert "4 of the 5 named works cannot be collected" in message
    for work, reason in (
        (UNKNOWN, "unknown"),
        ("kst-1-2", "no_xml"),
        ("gmb-2026-1", "decentralised_collection"),
        ("stb-2026-1", "unknown"),
    ):
        assert f"{work} ({reason})" in message
    assert KNOWN not in message
    assert {request.url.host for request in api.requests} == {SRU_HOST}


@pytest.mark.parametrize(
    "bad", ["46054", "STCRT-2026-46054", f"{KNOWN}\n", f'{KNOWN}" OR "1"=="1', "stcrt-2026-*", ""]
)
def test_a_malformed_identifier_is_refused(nl_op: RegisteredSource, bad: str) -> None:
    with pytest.raises(ValueError, match="not a publication's identifier") as caught:
        check(nl_op, [KNOWN, bad])
    assert repr(bad) in str(caught.value)


def test_every_recorded_publication_has_an_identifier_that_is_taken(
    nl_op: RegisteredSource, kit: "type[Kit]"
) -> None:
    assert check(nl_op, [KNOWN, "kst-CLXXV-A", *kit.publications]) == "sru"


def test_the_list_has_an_upper_limit_and_counts_a_duplicate_once(nl_op: RegisteredSource) -> None:
    many = [f"stcrt-2026-{number}" for number in range(MAX_NAMED_WORKS + 1)]
    assert check(nl_op, [*many[1:], *many[1:]]) == "sru"
    with pytest.raises(ValueError, match=f"{MAX_NAMED_WORKS + 1} works.*{MAX_NAMED_WORKS}"):
        check(nl_op, many)
    with pytest.raises(ValueError, match="names no work"):
        check(nl_op, [])


@pytest.mark.parametrize(
    ("changed", "message"),
    [
        ({"route": None}, "route events cannot collect named works; use sru"),
        ({"route": "event-files"}, "use sru"),
        ({"window": (date(2026, 12, 22), date(2026, 12, 22))}, "window"),
        ({"kind": RunKind.MANUAL}, "backfill"),
    ],
)
def test_named_publications_go_through_the_sru_backfill_only(
    nl_op: RegisteredSource, changed: dict[str, Any], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        check(nl_op, [KNOWN], **changed)


@pytest.fixture
async def env(fresh_database_url: str, api: "OpApi") -> AsyncIterator[RunEnvironment]:
    engine = create_async_engine(fresh_database_url, poolclass=NullPool)
    try:
        yield RunEnvironment(
            engine=engine,
            session_factory=create_session_factory(engine),
            blobstore=InMemoryBlobStore(),
            transport=api.transport(),
            clock=ManualClock(),
        )
    finally:
        await engine.dispose()


async def test_a_run_of_one_named_publication_is_published_at_once(
    env: RunEnvironment, api: "OpApi", kit: "type[Kit]", nl_op: RegisteredSource
) -> None:
    """Judged by the health checks as on the server. Nothing but this publication is asked for."""
    work = "stb-2026-454"
    api.serve(work)
    row = {"id": work, "collection": "stb", "group": "2026", "name": "Staatsblad"}
    api.by_identifier[work] = kit.sru_response([row])
    outcome = await run_pipeline(
        env,
        nl_op,
        kind=RunKind.BACKFILL,
        route="sru",
        works=[work, work],
        verdicts=HealthEvaluator(),
    )
    assert outcome.publish is not None
    assert outcome.publish.verdict is RunVerdict.PUBLISHABLE, outcome.publish.reason
    async with env.session_factory() as session:
        assert (await session.scalars(select(Work.native_id))).all() == [work]
        [event] = (await session.scalars(select(ChangeEvent))).all()
        run = await session.get(Run, outcome.run.run_id)
    assert event.kind == "added"
    assert run is not None
    assert run.stats["works"] == [work]
    assert len(api.requests) == 3  # the search, the XML, the metadata
