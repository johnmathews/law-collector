"""Discovery through each route, on the source as recorded on 2026-12-11.

The recorded event file names 14 regulations and the recorded SRU page 15 (F14): SRU
alone reports BWBR0051895, a repealed regulation whose only toestand got an einddatum.
"""

from collections.abc import Callable
from datetime import UTC, date, datetime
from itertools import groupby
from typing import TYPE_CHECKING, Any

import pytest

from lawc.collectors.base import DocRef, DocRefKind, FetchFailedError
from lawc.collectors.nl_bwb.manifest import label_order
from lawc.collectors.registry import RegisteredSource

if TYPE_CHECKING:
    from tests.collectors.nl_bwb.conftest import BwbApi, Kit, MakeCollector

SINCE = datetime(2026, 12, 11, tzinfo=UTC)
EVENT_IDS = {
    "BWBR0018715", "BWBR0018936", "BWBR0022213", "BWBR0039792", "BWBR0039887",
    "BWBR0052831", "BWBR0053035", "BWBR0053430", "BWBR0053506", "BWBR0053512",
    "BWBR0053513", "BWBR0053514", "BWBR0053517", "BWBV0001716",
}  # fmt: skip
SRU_ONLY = {"BWBR0051895"}


async def discover(
    online: "MakeCollector", api: "BwbApi", route: str | None = None, since: datetime = SINCE
) -> list[DocRef]:
    async with online(api) as collector:
        return [ref async for ref in collector.discover(since, route=route)]


def works(refs: list[DocRef]) -> set[str]:
    return {ref.native_id for ref in refs}


def labels(refs: list[DocRef], bwb_id: str) -> list[str]:
    return [str(ref.hints["label"]) for ref in refs if ref.native_id == bwb_id]


# --- the primary route ------------------------------------------------------------------ #


async def test_events_route_finds_every_regulation_either_signal_names(
    online: "MakeCollector", day_api: "BwbApi", pin_today: Callable[[date], None]
) -> None:
    refs = await discover(online, day_api)
    assert works(refs) == EVENT_IDS | SRU_ONLY
    assert len(refs) == 65
    assert {ref.route for ref in refs} == {"events"}


async def test_every_request_says_who_asks(
    online: "MakeCollector", day_api: "BwbApi", pin_today: Callable[[date], None]
) -> None:
    async with online(day_api) as collector:
        assert [ref async for ref in collector.discover(SINCE)]
    assert len(day_api.requests) > 1
    for request in day_api.requests:
        assert request.headers["user-agent"].startswith("Constanto/")
        assert "(+https://constanto.eu; " in request.headers["user-agent"]


async def test_the_sru_only_einddatum_change_is_found_with_its_dates(
    online: "MakeCollector", day_api: "BwbApi", pin_today: Callable[[date], None]
) -> None:
    [ref] = [ref for ref in await discover(online, day_api) if ref.native_id == "BWBR0051895"]
    assert ref.kind is DocRefKind.DOCUMENT
    assert ref.expression_native_id == "BWBR0051895_2025-12-05_0"
    assert ref.url == (
        "https://repository.officiele-overheidspublicaties.nl/bwb/BWBR0051895/2025-12-05_0/xml/"
        "BWBR0051895_2025-12-05_0.xml"
    )
    assert ref.sha512 is not None and ref.sha512.startswith("3afa6d3ea41d57a9")
    assert ref.hints["einddatum"] == "2026-12-04"
    assert ref.hints["inwerkingtreding"] == "2025-12-05"
    assert ref.language == "nl"
    assert ref.source_modified == datetime(2026, 12, 11, 16, 43, 18, tzinfo=UTC)


async def test_each_source_is_asked_once(
    online: "MakeCollector", day_api: "BwbApi", pin_today: Callable[[date], None]
) -> None:
    await discover(online, day_api)
    repo = day_api.paths("repository.officiele-overheidspublicaties.nl")
    assert repo.count("/bwb/_events/2026-12-11.xml") == 1
    manifests = [path for path in repo if path.endswith("/manifest.xml")]
    assert len(manifests) == len(set(manifests)) == 15
    assert not [path for path in repo if path.endswith(".xml") and "/xml/" in path]  # no files
    assert day_api.sru_queries() == [("dcterms.modified>=2026-12-11", 1)]


async def test_toestanden_come_per_regulation_in_label_order(
    online: "MakeCollector", day_api: "BwbApi", pin_today: Callable[[date], None]
) -> None:
    refs = await discover(online, day_api)
    found = labels(refs, "BWBR0039792")
    assert len(found) == 12
    assert found == sorted(found, key=label_order)
    assert found.index("2026-08-11_0") + 1 == found.index("2026-08-11_1")
    runs = [native_id for native_id, _ in groupby(ref.native_id for ref in refs)]
    assert len(runs) == len(set(runs))  # each regulation's toestanden come together


async def test_every_document_reference_carries_hash_and_dates(
    online: "MakeCollector", day_api: "BwbApi", pin_today: Callable[[date], None]
) -> None:
    for ref in await discover(online, day_api):
        assert ref.kind is DocRefKind.DOCUMENT
        assert ref.sha512 is not None and len(ref.sha512) == 128
        assert ref.expression_native_id == f"{ref.native_id}_{ref.hints['label']}"
        assert {"inwerkingtreding", "einddatum", "label"} <= set(ref.hints)


async def test_event_days_run_from_since_to_today(
    online: "MakeCollector", day_api: "BwbApi", pin_today: Callable[[date], None]
) -> None:
    pin_today(date(2026, 12, 14))
    await discover(online, day_api, since=datetime(2026, 12, 9, 23, 30, tzinfo=UTC))
    days = [
        path.rsplit("/", 1)[1]
        for path in day_api.paths("repository.officiele-overheidspublicaties.nl")
        if path.startswith("/bwb/_events/")
    ]
    # 23:30 UTC on the 9th is already the 10th in Amsterdam.
    assert days == [f"2026-12-{d}.xml" for d in (10, 11, 12, 13, 14)]
    assert day_api.sru_queries()[0] == ("dcterms.modified>=2026-12-10", 1)


async def test_event_days_reach_back_at_most_31_days(
    online: "MakeCollector", day_api: "BwbApi", pin_today: Callable[[date], None]
) -> None:
    await discover(online, day_api, since=datetime(2026, 1, 1, tzinfo=UTC))
    days = [
        p for p in day_api.paths("repository.officiele-overheidspublicaties.nl") if "_events" in p
    ]
    assert len(days) == 32
    assert days[0] == "/bwb/_events/2026-11-10.xml"
    assert day_api.sru_queries()[0] == ("dcterms.modified>=2026-01-01", 1)


# --- the fallback routes ------------------------------------------------------------------ #


async def test_sru_route_reads_no_event_file(
    online: "MakeCollector", day_api: "BwbApi", pin_today: Callable[[date], None]
) -> None:
    refs = await discover(online, day_api, route="sru")
    assert works(refs) == EVENT_IDS | SRU_ONLY
    assert not [
        p for p in day_api.paths("repository.officiele-overheidspublicaties.nl") if "_events" in p
    ]


async def test_manifests_route_reads_no_sru_and_sweeps_closed_predecessors(
    online: "MakeCollector", day_api: "BwbApi", pin_today: Callable[[date], None]
) -> None:
    refs = await discover(online, day_api, route="manifests")
    assert works(refs) == EVENT_IDS  # the SRU-only repeal is what this route cannot see
    assert day_api.sru_queries() == []
    # The event file names 7 toestanden of BWBR0039792; the manifest sweep adds the five
    # whose einddatum was set that day (SRU's extra records), such as 2024-11-22_0.
    found = labels(refs, "BWBR0039792")
    assert len(found) == 12
    assert "2024-11-22_0" in found


# --- what the source can throw at it ------------------------------------------------------- #


async def test_a_missing_event_file_is_no_events(
    online: "MakeCollector", kit: "type[Kit]", pin_today: Callable[[date], None]
) -> None:
    api = kit.Api()  # no event files: every day redirects to the root, which answers 204
    api.event_status["2026-12-10"] = 404
    refs = await discover(online, api, since=datetime(2026, 12, 10, tzinfo=UTC))
    assert refs == []
    repo = api.paths("repository.officiele-overheidspublicaties.nl")
    assert repo == ["/bwb/_events/2026-12-10.xml", "/bwb/_events/2026-12-11.xml", "/"]


async def test_a_broken_event_file_breaks_the_route(
    online: "MakeCollector", day_api: "BwbApi", pin_today: Callable[[date], None]
) -> None:
    day_api.event_status["2026-12-11"] = 500
    with pytest.raises(FetchFailedError, match="2026-12-11"):
        await discover(online, day_api)


async def test_a_broken_sru_breaks_the_route(
    online: "MakeCollector", day_api: "BwbApi", pin_today: Callable[[date], None]
) -> None:
    day_api.sru_status = 503
    with pytest.raises(FetchFailedError):
        await discover(online, day_api, route="sru")


async def test_sru_without_accept_would_be_406_and_the_policy_sends_it(
    nl_bwb: RegisteredSource,
) -> None:
    # Pin (F13): SRU answers 406 without `Accept: application/xml`, and a 406 is never a
    # success, so the host policy must send the header and must not accept 406.
    sru = nl_bwb.config.hosts["zoekservice.overheid.nl"]
    assert sru.accept == "application/xml"
    assert 406 not in sru.accept_statuses
    assert set(nl_bwb.config.hosts) == {
        "zoekservice.overheid.nl",
        "repository.officiele-overheidspublicaties.nl",
    }


async def test_sru_pages_are_followed(
    online: "MakeCollector", kit: "type[Kit]", pin_today: Callable[[date], None]
) -> None:
    rows = [
        {"id": "BWBR1", "label": f"2026-0{n}-01_0", "start": f"2026-0{n}-01", "end": "9999-12-31"}
        for n in (1, 2)
    ]
    api = kit.Api(manifests={"BWBR1": kit.manifest_xml("BWBR1", rows)})
    api.sru[("dcterms.modified>=2026-12-11", 1)] = kit.sru_response(
        rows[:1], total=2, next_position=2
    )
    api.sru[("dcterms.modified>=2026-12-11", 2)] = kit.sru_response(rows[1:], total=2)
    refs = await discover(online, api, route="sru")
    assert labels(refs, "BWBR1") == ["2026-01-01_0", "2026-02-01_0"]
    assert api.sru_queries() == [
        ("dcterms.modified>=2026-12-11", 1),
        ("dcterms.modified>=2026-12-11", 2),
    ]


async def test_a_deleted_toestand_is_a_withdrawal(
    online: "MakeCollector", kit: "type[Kit]", pin_today: Callable[[date], None]
) -> None:
    rows = [
        {"id": "BWBR1", "label": "2026-01-01_0", "start": "2026-01-01", "end": "2026-05-31"},
        {"id": "BWBR1", "label": "2026-06-01_0", "start": "2026-06-01", "end": "9999-12-31"},
    ]
    manifest: list[dict[str, Any]] = [{**rows[0], "deleted": True}, rows[1]]
    api = kit.Api(manifests={"BWBR1": kit.manifest_xml("BWBR1", manifest)})
    api.sru[("dcterms.modified>=2026-12-11", 1)] = kit.sru_response(rows)
    refs = await discover(online, api, route="sru")
    assert [(ref.kind, ref.expression_native_id) for ref in refs] == [
        (DocRefKind.WITHDRAWN, "BWBR1_2026-01-01_0"),
        (DocRefKind.DOCUMENT, "BWBR1_2026-06-01_0"),
    ]
    assert refs[0].url is None and refs[0].note is not None and "_deleted" in refs[0].note


async def test_a_removed_file_the_manifest_no_longer_lists_is_a_withdrawal(
    online: "MakeCollector", kit: "type[Kit]", pin_today: Callable[[date], None]
) -> None:
    events = (
        b'<events dag="2026-12-11">'
        b'<event itempath="BWBR1/2020-01-01_0/xml" time_created="04:00:00+01:00" '
        b'action="Verwijderd" />'
        b'<event itempath="BWBR1/2026-01-01_0/xml" time_created="04:00:01+01:00" '
        b'action="Toegevoegd" /></events>'
    )
    rows = [{"label": "2026-01-01_0", "start": "2026-01-01", "end": "9999-12-31"}]
    api = kit.Api(
        events={"2026-12-11": events}, manifests={"BWBR1": kit.manifest_xml("BWBR1", rows)}
    )
    refs = await discover(online, api, route="manifests")
    assert [(ref.kind, ref.expression_native_id) for ref in refs] == [
        (DocRefKind.WITHDRAWN, "BWBR1_2020-01-01_0"),
        (DocRefKind.DOCUMENT, "BWBR1_2026-01-01_0"),
    ]


async def test_a_regulation_without_a_manifest_is_skipped(
    online: "MakeCollector",
    kit: "type[Kit]",
    pin_today: Callable[[date], None],
    caplog: pytest.LogCaptureFixture,
) -> None:
    rows = [
        {"id": "BWBR1", "label": "2026-01-01_0", "start": "2026-01-01", "end": "9999-12-31"},
        {"id": "BWBR2", "label": "2026-01-01_0", "start": "2026-01-01", "end": "9999-12-31"},
    ]
    api = kit.Api(manifests={"BWBR2": kit.manifest_xml("BWBR2", rows[1:])})
    api.sru[("dcterms.modified>=2026-12-11", 1)] = kit.sru_response(rows)
    refs = await discover(online, api, route="sru")
    assert works(refs) == {"BWBR2"}
    assert "BWBR1" in caplog.text
    assert "manifest" in caplog.text


@pytest.mark.parametrize(("status", "outcome"), [(403, "blocked"), (503, "error")])
async def test_a_manifest_that_fails_otherwise_breaks_the_route(
    online: "MakeCollector",
    kit: "type[Kit]",
    pin_today: Callable[[date], None],
    status: int,
    outcome: str,
) -> None:
    # Skipping the regulation would let the run publish without it; failing lets it retry.
    rows = [{"id": "BWBR1", "label": "2026-01-01_0", "start": "2026-01-01", "end": "9999-12-31"}]
    api = kit.Api(manifests={"BWBR1": kit.manifest_xml("BWBR1", rows)})
    api.manifest_status["BWBR1"] = status
    api.sru[("dcterms.modified>=2026-12-11", 1)] = kit.sru_response(rows)
    with pytest.raises(FetchFailedError, match=f"fetch {outcome} for .*BWBR1/manifest.xml"):
        await discover(online, api, route="sru")


async def test_a_toestand_the_manifest_does_not_list_is_skipped(
    online: "MakeCollector",
    kit: "type[Kit]",
    pin_today: Callable[[date], None],
    caplog: pytest.LogCaptureFixture,
) -> None:
    listed = {"id": "BWBR1", "label": "2026-01-01_0", "start": "2026-01-01", "end": "9999-12-31"}
    unlisted = dict(listed, label="2026-02-01_0", start="2026-02-01")
    api = kit.Api(manifests={"BWBR1": kit.manifest_xml("BWBR1", [listed])})
    api.sru[("dcterms.modified>=2026-12-11", 1)] = kit.sru_response([listed, unlisted])
    refs = await discover(online, api, route="sru")
    assert [ref.expression_native_id for ref in refs] == ["BWBR1_2026-01-01_0"]
    assert "does not list 2026-02-01_0" in caplog.text


async def test_an_unknown_route_is_refused(
    online: "MakeCollector", day_api: "BwbApi", pin_today: Callable[[date], None]
) -> None:
    with pytest.raises(ValueError, match="no route 'scrape'"):
        await discover(online, day_api, route="scrape")
    assert day_api.requests == []
