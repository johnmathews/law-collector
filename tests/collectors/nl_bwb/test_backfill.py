"""The backfill: page every SRU record (`cql.allRecords=1`) and keep a validity window."""

from collections.abc import Callable
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING

import pytest

from lawc.collectors.base import DocRef
from lawc.collectors.registry import RegisteredSource

if TYPE_CHECKING:
    from tests.collectors.nl_bwb.conftest import BwbApi, Kit, MakeCollector

ALL = "cql.allRecords=1"
ROWS = [
    # BWBR1: one version ended in 2025 (out), one spanning New Year (in), one current (in).
    {"id": "BWBR1", "label": "2025-01-01_0", "start": "2025-01-01", "end": "2025-06-30"},
    {"id": "BWBR1", "label": "2025-07-01_0", "start": "2025-07-01", "end": "2026-01-01"},
    {"id": "BWBR1", "label": "2026-01-02_0", "start": "2026-01-02", "end": "9999-12-31"},
    # BWBR2: valid from 2027 only (out of a 2026 window).
    {"id": "BWBR2", "label": "2027-01-01_0", "start": "2027-01-01", "end": "9999-12-31"},
]


def paged_api(kit: "type[Kit]") -> "BwbApi":
    """Two SRU pages; BWBR1's records straddle the page break."""
    api = kit.Api(
        manifests={
            "BWBR1": kit.manifest_xml("BWBR1", ROWS[:3]),
            "BWBR2": kit.manifest_xml("BWBR2", ROWS[3:]),
        }
    )
    api.sru[(ALL, 1)] = kit.sru_response(ROWS[:2], total=4, next_position=3)
    api.sru[(ALL, 3)] = kit.sru_response(ROWS[2:], total=4)
    return api


async def backfill(online: "MakeCollector", api: "BwbApi", start: date, end: date) -> list[DocRef]:
    async with online(api) as collector:
        return [ref async for ref in collector.backfill(start, end, route="sru-all")]


async def test_backfill_keeps_toestanden_valid_during_the_window(
    online: "MakeCollector", kit: "type[Kit]", pin_today: Callable[[date], None]
) -> None:
    api = paged_api(kit)
    refs = await backfill(online, api, date(2026, 1, 1), date(2026, 12, 31))
    assert [ref.expression_native_id for ref in refs] == [
        "BWBR1_2025-07-01_0",
        "BWBR1_2026-01-02_0",
    ]
    assert {ref.route for ref in refs} == {"sru-all"}
    assert all(ref.sha512 and ref.hints["einddatum"] for ref in refs)
    assert api.sru_queries() == [(ALL, 1), (ALL, 3)]


async def test_backfill_reads_each_manifest_once(
    online: "MakeCollector", kit: "type[Kit]", pin_today: Callable[[date], None]
) -> None:
    api = paged_api(kit)
    refs = await backfill(online, api, date(1800, 1, 1), date(9999, 12, 30))
    assert len(refs) == 4
    manifests = [p for p in api.paths("repository.officiele-overheidspublicaties.nl")]
    assert manifests == ["/bwb/BWBR1/manifest.xml", "/bwb/BWBR2/manifest.xml"]


async def test_backfill_asks_for_1000_records_a_page(
    online: "MakeCollector", kit: "type[Kit]", pin_today: Callable[[date], None]
) -> None:
    api = paged_api(kit)
    await backfill(online, api, date(2026, 1, 1), date(2026, 1, 1))
    sru = [r for r in api.requests if r.url.host == "zoekservice.overheid.nl"]
    assert {r.url.params["maximumRecords"] for r in sru} == {"1000"}


async def test_backfill_route_is_marked_and_others_are_refused(
    online: "MakeCollector",
    kit: "type[Kit]",
    nl_bwb: RegisteredSource,
    pin_today: Callable[[date], None],
) -> None:
    routes = nl_bwb.create().routes()
    assert [route.name for route in routes if route.backfill] == ["sru-all"]
    async with online(paged_api(kit)) as collector:
        with pytest.raises(ValueError, match="route events cannot backfill"):
            [
                ref
                async for ref in collector.backfill(
                    date(2026, 1, 1), date(2026, 1, 2), route="events"
                )
            ]
        # Without a route, the backfill takes its own.
        refs = [ref async for ref in collector.backfill(date(2026, 1, 1), date(2026, 1, 2))]
    assert {ref.route for ref in refs} == {"sru-all"}


async def test_the_sru_all_route_discovers_what_changed_since(
    online: "MakeCollector", kit: "type[Kit]", pin_today: Callable[[date], None]
) -> None:
    # The slowest full sweep: every record, kept when its manifest entry changed since.
    old = "2025-03-01T10:00:00+01:00"
    api = kit.Api(
        manifests={
            "BWBR1": kit.manifest_xml(
                "BWBR1", [dict(row, modified=old) for row in ROWS[:2]] + ROWS[2:3]
            ),
            "BWBR2": kit.manifest_xml("BWBR2", [dict(ROWS[3], modified=old)]),
        }
    )
    api.sru[(ALL, 1)] = kit.sru_response(ROWS[:2], total=4, next_position=3)
    api.sru[(ALL, 3)] = kit.sru_response(ROWS[2:], total=4)
    async with online(api) as collector:
        since = datetime(2026, 12, 1, tzinfo=UTC)
        refs = [ref async for ref in collector.discover(since, route="sru-all")]
    assert [ref.expression_native_id for ref in refs] == ["BWBR1_2026-01-02_0"]
    assert refs[0].route == "sru-all"


async def test_a_backfill_skips_what_the_manifests_do_not_have(
    online: "MakeCollector", kit: "type[Kit]", pin_today: Callable[[date], None]
) -> None:
    # BWBR2 has no manifest; BWBR1's manifest lacks one of the toestanden SRU lists.
    api = kit.Api(manifests={"BWBR1": kit.manifest_xml("BWBR1", ROWS[1:2])})
    api.sru[(ALL, 1)] = kit.sru_response(ROWS, total=4)
    refs = await backfill(online, api, date(2026, 1, 1), date(2027, 12, 31))
    assert [ref.expression_native_id for ref in refs] == ["BWBR1_2025-07-01_0"]


async def test_a_record_with_an_unreadable_end_is_kept_for_the_manifest_to_decide(
    online: "MakeCollector", kit: "type[Kit]", pin_today: Callable[[date], None]
) -> None:
    row = {"id": "BWBR1", "label": "2020-01-01_0", "start": "2020-01-01", "end": "onbekend"}
    api = kit.Api(manifests={"BWBR1": kit.manifest_xml("BWBR1", [dict(row, end="9999-12-31")])})
    api.sru[(ALL, 1)] = kit.sru_response([row], total=1)
    refs = await backfill(online, api, date(2026, 1, 1), date(2026, 12, 31))
    assert [ref.hints["einddatum"] for ref in refs] == ["9999-12-31"]
