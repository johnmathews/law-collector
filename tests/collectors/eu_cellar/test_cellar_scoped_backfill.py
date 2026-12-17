"""The scoped backfill (W32): everything in force, and two years of the Official Journal.

Each part of `sparql.SCOPE` is a backfill route of its own, a run of its own:

    lawc backfill eu_cellar --route sparql-consolidated-in-force --from D --to D
    lawc backfill eu_cellar --route sparql-acts-in-force --from D --to D
    lawc backfill eu_cellar --route sparql-oj-by-date --from D1 --to D2

Each reads its part page by page, by key, and turns the works into references exactly as
the `sparql` backfill does. The answers are the endpoint's own, recorded on 2026-12-17
for nine candidates (conftest), every one of which has metadata and text: which of them
a part lists is the endpoint's decision on the query the collector sends, and
`test_the_recordings_answer_the_queries_the_collector_sends` pins that the recorded
queries are those queries.
"""

import json
import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Any

import pytest
from prometheus_client import REGISTRY

from lawc.blobstore import InMemoryBlobStore
from lawc.collectors.base import CollectorError, DocRef, FetchFailedError, SourceHttp
from lawc.collectors.eu_cellar import collector as collector_module
from lawc.collectors.eu_cellar import sparql as sparql_module
from lawc.collectors.eu_cellar.collector import (
    FEED,
    SCOPED_ROUTES,
    SPARQL,
    EuCellarCollector,
)
from lawc.collectors.eu_cellar.sparql import (
    ACTS_IN_FORCE,
    CONSOLIDATED_IN_FORCE,
    OJ_BY_DATE,
    SCOPE,
    ScopePart,
    scope_count_query,
    scoped_query,
)
from lawc.collectors.registry import RegisteredSource
from lawc.fetch import Fetcher, FetchOutcome, FetchResult, ManualClock, PriorSnapshot

if TYPE_CHECKING:
    from tests.collectors.eu_cellar.conftest import CellarApi, Kit, MakeCollector

FROM, TO = date(2024, 12, 17), date(2026, 12, 17)
RECORDED = "sparql-scope-2026-12-17-"
CONSOLIDATED = "sparql-consolidated-in-force"
ACTS = "sparql-acts-in-force"
OJ = "sparql-oj-by-date"
# The nine candidates the recorded answers are limited to.
IN_FORCE_CONSOLIDATION = "5f2552c2-cc45-11e6-ad7c-01aa75ed71a1"  # 02016R0679-20160504
REPEALED_CONSOLIDATION = "ca110404-27dc-441b-a9d1-94b6b2fd211a"  # 01995L0046-20031120
OJ_IN_WINDOW = "642e787c-f503-11f1-a9c0-01aa75ed71a1"  # C/2026/6591, document of 2026-12-08
OJ_BEFORE_WINDOW = "dc3cfdf8-778e-11ee-99ba-01aa75ed71a1"  # 32023L2413 (in force), 2023-10-18
OJ_REINGESTED = "13186221-9588-11ee-b164-01aa75ed71a1"  # 52023AE3043, of 2023-09-20
NEVER_CONSOLIDATED_ACT = "ccd07122-12d4-11e9-81b4-01aa75ed71a1"  # 32019R0023, in force
REPEALED_ACT = "9ef15ffb-154b-11e9-81b4-01aa75ed71a1"  # 32019R0035, no longer in force
CONSOLIDATED_ACT = "3e485e15-11bd-11e6-ba9a-01aa75ed71a1"  # 32016R0679, the GDPR
# 32015R0830, in force; its one consolidation with a CELEX (02015R0830-20150529) has
# text in Danish, Hungarian, Polish, Portuguese and Swedish only, so classify skips it.
UNCOVERED_ACT = "14674ee1-05cc-11e5-8817-01aa75ed71a1"
CANDIDATES = (
    IN_FORCE_CONSOLIDATION,
    REPEALED_CONSOLIDATION,
    OJ_IN_WINDOW,
    OJ_BEFORE_WINDOW,
    OJ_REINGESTED,
    NEVER_CONSOLIDATED_ACT,
    REPEALED_ACT,
    CONSOLIDATED_ACT,
    UNCOVERED_ACT,
)
PAGE = "SELECT DISTINCT ?work ?modified"
FOUR = ["nl", "en", "de", "fr"]


def by_work(refs: list[DocRef]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for ref in refs:
        out.setdefault(ref.native_id, []).append(str(ref.language))
    return out


@contextmanager
def no_metadata_counted() -> Iterator[list[float]]:
    """How many works the block counted as `no_metadata` (the counter is process-wide)."""

    def value() -> float:
        labels = {"source": "eu_cellar", "reason": "no_metadata", "collection": "other"}
        return REGISTRY.get_sample_value("lawc_collector_skipped_items_total", labels) or 0.0

    before = value()
    counted: list[float] = []
    yield counted
    counted.append(value() - before)


def bindings(body: bytes) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = json.loads(body)["results"]["bindings"]
    return rows


def metadata_rows(kit: "type[Kit]") -> list[dict[str, Any]]:
    return bindings(kit.recorded(f"{RECORDED}metadata.json"))


def answer(kit: "type[Kit]", part: ScopePart) -> bytes:
    return kit.recorded(f"{RECORDED}check-{part.name}.json")


def scope_api(kit: "type[Kit]") -> "CellarApi":
    """CELLAR as recorded: each part's answer for the candidates, and their metadata."""
    scoped = {(part.where(FROM, TO), kit.first): answer(kit, part) for part in SCOPE}
    return kit.Api(rows=metadata_rows(kit), scoped=scoped)


async def backfill(collector: EuCellarCollector, route: str) -> list[DocRef]:
    return [ref async for ref in collector.backfill(FROM, TO, route=route)]


def cellar_ids(refs: list[DocRef]) -> set[str]:
    return {str(ref.hints["cellar_id"]) for ref in refs}


def test_each_part_is_a_backfill_route_that_cannot_discover(eu_cellar: RegisteredSource) -> None:
    routes = {route.name: route for route in eu_cellar.create().routes()}
    assert list(routes) == [FEED, SPARQL, CONSOLIDATED, ACTS, OJ]
    assert SCOPED_ROUTES == {
        CONSOLIDATED: CONSOLIDATED_IN_FORCE,
        ACTS: ACTS_IN_FORCE,
        OJ: OJ_BY_DATE,
    }
    for name in SCOPED_ROUTES:
        assert routes[name].backfill
        assert not routes[name].discover
    assert routes[FEED].discover
    assert not routes[FEED].backfill
    assert routes[SPARQL].discover  # the sweep route also backfills
    assert routes[SPARQL].backfill


@pytest.mark.parametrize("part", SCOPE, ids=lambda part: part.name)
def test_the_recordings_answer_the_queries_the_collector_sends(
    part: ScopePart, kit: "type[Kit]"
) -> None:
    """Each recorded answer is the endpoint's answer to the part's query as built today
    (plus the one VALUES line that limits it to the candidates), and each recorded first
    page to the page query: re-record when a part's pattern changes."""
    head = f"{PAGE} WHERE {{\n"
    values = "  VALUES ?work { " + " ".join(f"cellar:{w}" for w in CANDIDATES) + " }\n"
    query = scoped_query(part, FROM, TO).replace(head, head + values, 1)
    assert kit.recorded(f"{RECORDED}check-{part.name}.rq").decode().strip() == query
    first = scoped_query(part, FROM, TO).replace("LIMIT 1000", "LIMIT 3")
    assert kit.recorded(f"{RECORDED}page1-{part.name}.rq").decode().strip() == first


async def test_consolidations_of_acts_in_force_and_no_others(
    online: "MakeCollector", kit: "type[Kit]"
) -> None:
    api = scope_api(kit)
    async with online(api) as collector:
        refs = await backfill(collector, CONSOLIDATED)
    assert IN_FORCE_CONSOLIDATION in cellar_ids(refs)  # the GDPR is in force
    assert REPEALED_CONSOLIDATION not in cellar_ids(refs)  # Directive 95/46/EC: in-force 0
    assert by_work(refs) == {"consolidated:32016R0679": FOUR}
    assert {ref.route for ref in refs} == {CONSOLIDATED}
    assert api.queries(PAGE) == [scoped_query(CONSOLIDATED_IN_FORCE, FROM, TO)]  # its part only


async def test_acts_in_force_that_no_consolidation_covers_and_no_others(
    online: "MakeCollector", kit: "type[Kit]"
) -> None:
    api = scope_api(kit)
    async with online(api) as collector:
        refs = await backfill(collector, ACTS)
    found = cellar_ids(refs)
    assert NEVER_CONSOLIDATED_ACT in found  # Regulation 2019/23, never amended
    assert REPEALED_ACT not in found  # Regulation 2019/35, no longer in force
    assert CONSOLIDATED_ACT not in found  # the GDPR comes through its consolidations
    # An OJ act is a sector-3 act too: in force, it is in, whatever its date.
    assert OJ_BEFORE_WINDOW in found
    # Consolidated, but by nothing the consolidation part collects: so it is in here.
    assert UNCOVERED_ACT in found
    assert by_work(refs) == {
        NEVER_CONSOLIDATED_ACT: FOUR,
        OJ_BEFORE_WINDOW: FOUR,
        UNCOVERED_ACT: FOUR,
    }
    assert {ref.route for ref in refs} == {ACTS}
    assert api.queries(PAGE) == [scoped_query(ACTS_IN_FORCE, FROM, TO)]


async def test_oj_acts_by_date_of_document_and_no_others(
    online: "MakeCollector", kit: "type[Kit]"
) -> None:
    api = scope_api(kit)
    async with online(api) as collector:
        refs = await backfill(collector, OJ)
    found = cellar_ids(refs)
    assert OJ_IN_WINDOW in found  # document of 2026-12-08
    assert OJ_BEFORE_WINDOW not in found  # document of 2023-10-18
    # Re-ingested on 2026-12-03, so the `sparql` route's day slice takes it; its
    # document is of 2023-09-20, so this part does not.
    assert OJ_REINGESTED not in found
    assert by_work(refs) == {OJ_IN_WINDOW: FOUR}
    assert {ref.route for ref in refs} == {OJ}
    pages = api.queries(PAGE)
    assert pages == [scoped_query(OJ_BY_DATE, FROM, TO)]
    assert not [q for q in pages if "?modified >=" in q]  # never by last modification
    assert not [p for p in api.paths() if p.endswith("/ingestion")]


async def test_the_last_modified_route_takes_the_re_ingested_act_the_scope_leaves_out(
    online: "MakeCollector", kit: "type[Kit]"
) -> None:
    """Why W32 exists. The day slice is hand-built from the recorded modification time."""
    api = kit.Api(
        rows=metadata_rows(kit),
        sweeps={("2026-12-03T00:00:00+00:00", kit.first): kit.sweep_rows([OJ_REINGESTED])},
    )
    async with online(api) as collector:
        refs = [ref async for ref in collector.backfill(date(2026, 12, 3), date(2026, 12, 3))]
    assert cellar_ids(refs) == {OJ_REINGESTED}
    metadata = refs[0].hints["metadata"]
    assert isinstance(metadata, dict)
    assert metadata["modified"] == ["2026-12-03T14:41:26.430+01:00"]
    assert metadata["date_document"] == ["2023-09-20"]


@pytest.mark.parametrize("route", list(SCOPED_ROUTES))
async def test_references_are_those_of_the_sparql_backfill_but_for_the_route(
    route: str, online: "MakeCollector", kit: "type[Kit]"
) -> None:
    """Same classification, native ids, hints and modification times: fetch, parse,
    staging and dedupe see no difference."""
    async with online(scope_api(kit)) as collector:
        scoped = await backfill(collector, route)
    rows = bindings(answer(kit, SCOPED_ROUTES[route]))
    sweep = kit.Api(
        rows=metadata_rows(kit),
        sweeps={("2026-12-17T00:00:00+00:00", kit.first): kit.sparql_answer(rows)},
    )
    async with online(sweep) as collector:
        day = [ref async for ref in collector.backfill(TO, TO, route=SPARQL)]
    assert scoped
    assert {ref.route for ref in day} == {SPARQL}
    assert [ref.model_dump(exclude={"route"}) for ref in scoped] == [
        ref.model_dump(exclude={"route"}) for ref in day
    ]


@pytest.mark.parametrize("route", [CONSOLIDATED, ACTS])
async def test_a_window_given_to_an_in_force_route_is_said_to_be_ignored(
    route: str,
    online: "MakeCollector",
    kit: "type[Kit]",
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The in-force parts read what is in force now, whatever --from and --to say."""
    with caplog.at_level(logging.WARNING, logger="lawc.collectors.eu_cellar"):
        async with online(scope_api(kit)) as collector:
            await backfill(collector, route)
            [warning] = [r.getMessage() for r in caplog.records if "ignores" in r.getMessage()]
            caplog.clear()
            _ = [ref async for ref in collector.backfill(TO, TO, route=route)]
    assert f"route {route} ignores the window 2024-12-17 to 2026-12-17" in warning
    assert "pass one day" in warning
    assert not [r for r in caplog.records if "ignores" in r.getMessage()]  # one day: silent


async def test_the_oj_route_ending_yesterday_takes_its_window_without_a_warning(
    online: "MakeCollector",
    kit: "type[Kit]",
    caplog: pytest.LogCaptureFixture,
    pin_now: Callable[[datetime], None],
) -> None:
    pin_now(datetime(2026, 12, 18, 7, 0, tzinfo=UTC))  # TO, 2026-12-17, is yesterday
    with caplog.at_level(logging.WARNING, logger="lawc.collectors.eu_cellar"):
        async with online(scope_api(kit)) as collector:
            await backfill(collector, OJ)
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


@pytest.mark.parametrize(
    "now", [datetime(2026, 12, 17, 9, 0, tzinfo=UTC), datetime(2026, 12, 16, 23, 30, tzinfo=UTC)]
)
async def test_the_oj_route_warns_when_its_window_ends_today_or_later(
    now: datetime,
    online: "MakeCollector",
    kit: "type[Kit]",
    caplog: pytest.LogCaptureFixture,
    pin_now: Callable[[datetime], None],
) -> None:
    """An OJ act published later on the window's last day whose URI sorts before the
    page key is missed, and the 0.5% margin is no promise for one day: end the window
    yesterday. Today is Brussels's (23:30 UTC on 16 December is the 17th there)."""
    pin_now(now)
    with caplog.at_level(logging.WARNING, logger="lawc.collectors.eu_cellar"):
        async with online(scope_api(kit)) as collector:
            assert cellar_ids(await backfill(collector, OJ)) == {OJ_IN_WINDOW}
    [warning] = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert "route sparql-oj-by-date reads up to 2026-12-17, today or later" in warning
    assert "end the window yesterday" in warning


@pytest.fixture
def three_a_page(monkeypatch: pytest.MonkeyPatch) -> None:
    """The recorded pages hold three works each: page by three, as they were asked for."""
    monkeypatch.setattr(sparql_module, "PAGE_SIZE", 3)
    monkeypatch.setattr(collector_module, "PAGE_SIZE", 3)


@pytest.mark.parametrize("route", list(SCOPED_ROUTES))
async def test_each_route_pages_by_key_across_pages(
    route: str, online: "MakeCollector", kit: "type[Kit]", three_a_page: None
) -> None:
    """Recorded pages 1 and 2 of the part; page 3 is short (empty), so the run stops. No
    metadata is scripted, so every work found is counted as `no_metadata`, once."""
    part = SCOPED_ROUTES[route]
    first = kit.recorded(f"{RECORDED}page1-{part.name}.json")
    second = kit.recorded(f"{RECORDED}page2-{part.name}.json")
    api = kit.Api()
    api.scoped[part.where(FROM, TO), kit.first] = first
    api.scoped[part.where(FROM, TO), bindings(first)[-1]["work"]["value"]] = second
    expected = [
        scoped_query(part, FROM, TO),
        kit.recorded(f"{RECORDED}page2-{part.name}.rq").decode().strip(),
        scoped_query(part, FROM, TO, after=bindings(second)[-1]["work"]["value"][-36:]),
    ]
    with no_metadata_counted() as counted:
        async with online(api) as collector:
            assert await backfill(collector, route) == []
    pages = api.queries(PAGE)
    assert pages == [q.replace("LIMIT 1000", "LIMIT 3") for q in expected]
    assert not [q for q in pages if "OFFSET" in q]
    assert counted == [6]  # 2 pages x 3 works, each read once


def _ids(start: int, count: int) -> list[str]:
    return [f"00000000-0000-0000-0000-{n:012d}" for n in range(start, start + count)]


async def test_a_part_whose_page_does_not_move_forward_is_an_error(
    online: "MakeCollector", kit: "type[Kit]", three_a_page: None
) -> None:
    full = kit.sweep_rows(_ids(1, 3))
    api = kit.Api()
    api.scoped[OJ_BY_DATE.where(FROM, TO), kit.first] = full
    api.scoped[OJ_BY_DATE.where(FROM, TO), kit.cellar + _ids(1, 3)[-1]] = full
    async with online(api) as collector:
        with pytest.raises(CollectorError, match="part oj_by_date did not move past"):
            await backfill(collector, OJ)


async def test_a_part_of_more_pages_than_the_cap_is_an_error(
    online: "MakeCollector",
    kit: "type[Kit]",
    three_a_page: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(collector_module, "MAX_SWEEP_PAGES", 2)
    where = ACTS_IN_FORCE.where(FROM, TO)
    api = kit.Api()
    api.scoped[where, kit.first] = kit.sweep_rows(_ids(1, 3))
    api.scoped[where, kit.cellar + _ids(1, 3)[-1]] = kit.sweep_rows(_ids(4, 3))
    async with online(api) as collector:
        with pytest.raises(CollectorError, match="part acts_in_force has more than 2 pages"):
            await backfill(collector, ACTS)


@pytest.mark.parametrize("route", list(SCOPED_ROUTES))
async def test_a_backfill_only_route_cannot_discover(
    route: str,
    online: "MakeCollector",
    kit: "type[Kit]",
    pin_now: Callable[[datetime], None],
) -> None:
    api = kit.Api()
    async with online(api) as collector:
        with pytest.raises(CollectorError, match="backfill only"):
            _ = [
                ref
                async for ref in collector.discover(datetime(2026, 12, 11, tzinfo=UTC), route=route)
            ]
    assert api.requests == []


# --- a truncated answer never ends a part silently ------------------------------------ #

COUNT = "SELECT (COUNT(DISTINCT ?work) AS ?works)"


def outcomes(collector: EuCellarCollector) -> dict[str, int]:
    return {name: count for name, count in collector.http.outcomes.items() if count}


@pytest.mark.parametrize(
    ("cut", "what"), [(0, "the first count"), (1, "page 1"), (3, "the last count")]
)
async def test_a_cut_answer_is_asked_again_and_the_run_carries_on(
    cut: int, what: str, online: "MakeCollector", kit: "type[Kit]"
) -> None:
    """Answers in order: the count, page 1, the metadata, the count again. One of them
    comes back cut (`X-SQL-State`); the fetch layer asks again after the host's backoff
    (on the test's manual clock, so nothing waits) and gets it whole. The run yields
    everything, and the run's fetch outcomes count that request once, as `ok`."""
    whole = scope_api(kit)
    async with online(whole) as collector:
        expected = await backfill(collector, ACTS)
    api = scope_api(kit)
    api.partial_at = {cut}
    async with online(api) as collector:
        refs = await backfill(collector, ACTS)
        counted = outcomes(collector)
    assert refs == expected, what
    assert counted == {"ok": 4}
    assert len(api.requests) == len(whole.requests) + 1  # the cut one, asked twice


async def test_a_cut_page_of_the_sweep_is_asked_again(
    online: "MakeCollector", kit: "type[Kit]"
) -> None:
    sweeps = {("2026-12-17T00:00:00+00:00", kit.first): kit.sweep_rows([OJ_IN_WINDOW])}
    api = kit.Api(rows=metadata_rows(kit), sweeps=sweeps, partial_at={0})
    async with online(api) as collector:
        refs = [ref async for ref in collector.backfill(TO, TO, route=SPARQL)]
        assert outcomes(collector) == {"ok": 2}
    assert cellar_ids(refs) == {OJ_IN_WINDOW}
    assert len(api.queries("?modified >=")) == 2


async def test_a_count_cut_on_every_try_fails_the_part_before_any_page(
    online: "MakeCollector", kit: "type[Kit]"
) -> None:
    api = scope_api(kit)
    api.sparql_headers = kit.partial
    async with online(api) as collector:
        with pytest.raises(FetchFailedError) as raised:
            await backfill(collector, ACTS)
        assert outcomes(collector) == {"error": 1}
    message = str(raised.value)
    assert "partial SPARQL answer after 3 attempts: X-SQL-State S1TAT" in message
    assert "Returning incomplete results" in message
    assert raised.value.result.outcome is FetchOutcome.ERROR
    assert len(api.queries(COUNT)) == 3  # the host policy's three attempts
    assert api.queries(PAGE) == []


async def test_a_sweep_page_cut_on_every_try_fails_the_run(
    online: "MakeCollector", kit: "type[Kit]"
) -> None:
    api = kit.Api(
        rows=metadata_rows(kit),
        sweeps={("2026-12-17T00:00:00+00:00", kit.first): kit.sweep_rows([OJ_IN_WINDOW])},
        sparql_headers=kit.partial,
    )
    async with online(api) as collector:
        with pytest.raises(FetchFailedError, match="X-SQL-State S1TAT"):
            _ = [ref async for ref in collector.backfill(TO, TO, route=SPARQL)]
        assert outcomes(collector) == {"error": 1}
    assert len(api.queries("?modified >=")) == 3


async def test_an_answer_without_the_state_header_is_read(
    online: "MakeCollector", kit: "type[Kit]"
) -> None:
    api = scope_api(kit)
    api.sparql_headers = {"X-SQL-Message": "a message alone is no partial answer"}
    async with online(api) as collector:
        assert cellar_ids(await backfill(collector, OJ)) == {OJ_IN_WINDOW}


def counted_line(caplog: pytest.LogCaptureFixture) -> str:
    [said] = [r.getMessage() for r in caplog.records if "counted" in r.getMessage()]
    return said


@pytest.mark.parametrize("route", list(SCOPED_ROUTES))
async def test_a_part_that_found_fewer_works_than_it_counts_fails(
    route: str, online: "MakeCollector", kit: "type[Kit]", caplog: pytest.LogCaptureFixture
) -> None:
    """The end-of-part check: a part counts its works (one COUNT of the same pattern)
    before its first page and after its last. Found more than 0.5% short of the count,
    the pages missed works (an answer cut short without the header), so the run fails."""
    part = SCOPED_ROUTES[route]
    api = scope_api(kit)
    found = len(bindings(answer(kit, part)))
    counted = found + 1  # 1 of 2 or 3 works: far over 0.5%
    api.counts[scope_count_query([part], FROM, TO)] = kit.count_answer(counted)
    with caplog.at_level(logging.INFO, logger="lawc.collectors.eu_cellar"):
        async with online(api) as collector:
            with pytest.raises(CollectorError, match=f"found {found} works but counts {counted}"):
                await backfill(collector, route)
    assert api.queries(COUNT) == [scope_count_query([part], FROM, TO)] * 2
    assert f"found {found} works; counted {counted} before" in counted_line(caplog)


@pytest.mark.parametrize(("found", "counted"), [(1000, 1005), (1000, 990), (1000, 1000)])
async def test_a_part_within_half_a_percent_of_its_count_passes_and_says_both(
    found: int,
    counted: int,
    online: "MakeCollector",
    kit: "type[Kit]",
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The endpoint's answers drift by a few dozen works in tens of thousands between two
    requests (docs/sources/eu-cellar.md), and works enter and leave a part during a
    run of days: 0.5% short passes, and so does finding more than the count."""
    monkeypatch.setattr(sparql_module, "PAGE_SIZE", 2000)
    monkeypatch.setattr(collector_module, "PAGE_SIZE", 2000)
    where = OJ_BY_DATE.where(FROM, TO)
    api = kit.Api(scoped={(where, kit.first): kit.sweep_rows(_ids(1, found))})
    api.counts[scope_count_query([OJ_BY_DATE], FROM, TO)] = kit.count_answer(counted)
    with caplog.at_level(logging.INFO, logger="lawc.collectors.eu_cellar"):
        async with online(api) as collector:
            await backfill(collector, OJ)
    said = counted_line(caplog)
    assert f"found {found} works; counted {counted} before the first page" in said
    assert f"and {counted} after the last" in said
    assert "compared with the last count" in said


async def test_a_count_that_fails_before_the_first_page_fails_the_part_at_once(
    online: "MakeCollector", kit: "type[Kit]"
) -> None:
    api = scope_api(kit)
    api.count_statuses = [503, 503, 503]  # every try of the first count
    async with online(api) as collector:
        with pytest.raises(CollectorError, match="the SPARQL request failed"):
            await backfill(collector, ACTS)
    assert len(api.queries(COUNT)) == 3
    assert api.queries(PAGE) == []  # no page asked for


async def test_a_last_count_that_fails_is_replaced_by_the_first(
    online: "MakeCollector", kit: "type[Kit]", caplog: pytest.LogCaptureFixture
) -> None:
    """Days of paging should not be lost to one failed COUNT at the end: the part is
    compared with the count it took before its first page."""
    api = scope_api(kit)
    api.count_statuses = [200, 503, 503, 503]  # the first count, then every try of the last
    with caplog.at_level(logging.INFO, logger="lawc.collectors.eu_cellar"):
        async with online(api) as collector:
            refs = await backfill(collector, ACTS)
    assert cellar_ids(refs) == {NEVER_CONSOLIDATED_ACT, OJ_BEFORE_WINDOW, UNCOVERED_ACT}
    said = counted_line(caplog)
    assert "found 3 works; counted 3 before the first page and none after the last" in said
    assert "compared with the first count" in said
    failed = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("count after the last page failed" in message for message in failed)


async def test_a_last_count_that_fails_still_catches_a_short_part(
    online: "MakeCollector", kit: "type[Kit]"
) -> None:
    api = scope_api(kit)
    api.counts[scope_count_query([ACTS_IN_FORCE], FROM, TO)] = kit.count_answer(4)
    api.count_statuses = [200, 503, 503, 503]
    async with online(api) as collector:
        with pytest.raises(CollectorError, match="found 3 works but counts 4"):
            await backfill(collector, ACTS)


# --- what a restarted backfill does -------------------------------------------------- #


class RememberingFetchState:
    """What `DbFetchState` keeps between runs: each URL's stored body and validators."""

    def __init__(self) -> None:
        self.priors: dict[str, PriorSnapshot] = {}
        self.asked: list[str] = []

    async def prior(self, url: str) -> PriorSnapshot | None:
        self.asked.append(url)
        return self.priors.get(url)

    async def record(self, result: FetchResult) -> None:
        if result.blob is not None:
            self.priors[result.url] = PriorSnapshot(
                sha256=result.blob.sha256, etag=result.etag, last_modified=result.last_modified
            )


WINDOWS = {
    SPARQL: (TO, TO),  # the day slice of 2026-12-17, hand-built from the recorded rows
    CONSOLIDATED: (TO, TO),
    ACTS: (TO, TO),
    OJ: (FROM, TO),
}


def restart_api(kit: "type[Kit]") -> "CellarApi":
    api = scope_api(kit)
    rows = [row for part in SCOPE for row in bindings(answer(kit, part))]
    api.sweeps[("2026-12-17T00:00:00+00:00", kit.first)] = kit.sparql_answer(rows)
    texts = (
        IN_FORCE_CONSOLIDATION,
        OJ_IN_WINDOW,
        NEVER_CONSOLIDATED_ACT,
        OJ_BEFORE_WINDOW,
        UNCOVERED_ACT,
    )
    for work in texts:
        for code in ("NLD", "ENG", "DEU", "FRA"):
            api.files[work, code, "fmx4"] = f"formex of {work} in {code}".encode()
    return api


@pytest.mark.parametrize("route", list(WINDOWS))
async def test_a_restarted_backfill_starts_over_and_fetches_everything_again(
    route: str, eu_cellar: RegisteredSource, kit: "type[Kit]"
) -> None:
    """W32's resume finding, the same on every backfill route. A stopped backfill run is
    run again from its first page: the same references in the same order, every
    document downloaded again (eu_cellar's fetch is never conditional, and nothing tells
    the collector what an earlier run staged); only the blob store keeps one copy."""
    api = restart_api(kit)
    store = InMemoryBlobStore()
    state = RememberingFetchState()
    start, end = WINDOWS[route]

    async def one_run() -> tuple[list[DocRef], int]:
        before = len(api.requests)
        async with Fetcher(
            eu_cellar.config.host_policies(), store, transport=api.transport(), clock=ManualClock()
        ) as fetcher:
            collector = eu_cellar.create(SourceHttp(fetcher, store, state))
            assert isinstance(collector, EuCellarCollector)
            refs = [ref async for ref in collector.backfill(start, end, route=route)]
            for ref in refs:
                await collector.fetch(ref)
        downloads = [r for r in api.requests[before:] if r.url.path.startswith("/resource/cellar/")]
        assert not [r for r in downloads if "if-none-match" in r.headers]
        assert not [r for r in downloads if "if-modified-since" in r.headers]
        return refs, len(downloads)

    first, first_downloads = await one_run()
    writes = store.writes
    again, again_downloads = await one_run()
    assert first
    assert [ref.dedup_key for ref in again] == [ref.dedup_key for ref in first]
    assert {ref.route for ref in again} == {route}
    assert again_downloads == first_downloads == 2 * len(first)  # a 303 and the file each
    assert state.asked == []  # no request of eu_cellar is ever conditional
    assert store.writes == writes  # the bytes are stored once: the blob key is their hash
