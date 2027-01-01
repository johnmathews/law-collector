"""Discovery through each route, on the source as recorded on 2026-12-11 (and synthesised
variations of it).

The trimmed event file of 2026-12-11 holds five national publications with text, two
Staatscourant notices whose text was withdrawn, two onopgemaakt Kamerstukken without XML
and 25 publications of out-of-scope collections. The first page of that day's SRU slice
adds one Staatscourant decision with text (`stcrt-2026-43757`) that the trimmed file does
not name.
"""

from collections.abc import Callable
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING

import pytest

from lawc.collectors.base import DocRef, DocRefKind, FetchFailedError
from lawc.collectors.registry import RegisteredSource

if TYPE_CHECKING:
    from tests.collectors.nl_op.conftest import Kit, MakeCollector, OpApi

SINCE = datetime(2026, 12, 11, tzinfo=UTC)
EVENT_DOCUMENTS = {
    "stb-2026-454",
    "trb-2026-134",
    "kst-21501-02-3517",
    "ah-tk-20262027-621",
    "kv-tk-2026Z27218",
}
SRU_ONLY = {"stcrt-2026-43757"}
WITHDRAWN = {"stcrt-2026-29643", "stcrt-2026-32012"}
ALL_NAMES = 7


async def discover(
    online: "MakeCollector", api: "OpApi", route: str | None = None, since: datetime = SINCE
) -> list[DocRef]:
    async with online(api) as collector:
        return [ref async for ref in collector.discover(since, route=route)]


def ids(refs: list[DocRef], kind: DocRefKind | None = None) -> set[str]:
    return {ref.native_id for ref in refs if kind is None or ref.kind is kind}


# --- the primary route ------------------------------------------------------------------ #


async def test_events_route_finds_documents_from_both_signals_and_the_withdrawals(
    online: "MakeCollector", day_api: "OpApi", pin_today: Callable[[date], None]
) -> None:
    refs = await discover(online, day_api)
    assert ids(refs, DocRefKind.DOCUMENT) == EVENT_DOCUMENTS | SRU_ONLY
    assert ids(refs, DocRefKind.WITHDRAWN) == WITHDRAWN
    assert len(refs) == 8  # one reference per publication
    assert {ref.route for ref in refs} == {"events"}


async def test_every_request_says_who_asks(
    online: "MakeCollector", day_api: "OpApi", pin_today: Callable[[date], None]
) -> None:
    async with online(day_api) as collector:
        assert [ref async for ref in collector.discover(SINCE)]
    assert len(day_api.requests) > 1
    for request in day_api.requests:
        assert request.headers["user-agent"].startswith("Constanto/")
        assert "(+https://constanto.eu; " in request.headers["user-agent"]


async def test_out_of_scope_and_text_less_publications_never_become_references(
    online: "MakeCollector", day_api: "OpApi", pin_today: Callable[[date], None]
) -> None:
    refs = await discover(online, day_api)
    prefixes = {ref.native_id.rsplit("-", 2)[0] for ref in refs}
    assert not prefixes & {"gmb", "prb", "wsb", "bgr", "blg", "ah"}
    # onopgemaakt Kamerstukken (PDF only), and a Staatscourant notice listed by SRU without XML
    assert not ids(refs) & {"kst-1284991", "kst-1270185", "kst-1285182", "stcrt-2026-39928"}


async def test_a_document_reference_points_at_the_xml_on_the_repository_host(
    online: "MakeCollector", day_api: "OpApi", pin_today: Callable[[date], None]
) -> None:
    refs = {ref.native_id: ref for ref in await discover(online, day_api)}
    motion = refs["kst-21501-02-3517"]
    assert motion.kind is DocRefKind.DOCUMENT
    assert motion.url == (
        "https://repository.officiele-overheidspublicaties.nl/officielepublicaties/kst/21501-02/"
        "kst-21501-02-3517/1/xml/kst-21501-02-3517.xml"
    )
    assert motion.expression_native_id == "kst-21501-02-3517"
    assert motion.language == "nl"
    assert motion.hints == {"collection": "kst", "group": "21501-02", "version": "1"}
    assert motion.source_modified is not None
    # Found by SRU alone: the same URL shape, on the repository host, not the SRU host.
    decision = refs["stcrt-2026-43757"]
    assert decision.url == (
        "https://repository.officiele-overheidspublicaties.nl/officielepublicaties/stcrt/2026/"
        "stcrt-2026-43757/1/xml/stcrt-2026-43757.xml"
    )


async def test_a_withdrawal_names_the_work_and_says_why(
    online: "MakeCollector", day_api: "OpApi", pin_today: Callable[[date], None]
) -> None:
    refs = {ref.native_id: ref for ref in await discover(online, day_api)}
    withdrawal = refs["stcrt-2026-29643"]
    assert withdrawal.kind is DocRefKind.WITHDRAWN
    assert withdrawal.url is None
    assert withdrawal.expression_native_id is None  # the whole work: it has one expression
    assert withdrawal.language is None
    assert withdrawal.note is not None and "Verwijderd" in withdrawal.note
    assert "2026-12-11" in withdrawal.note


async def test_each_signal_is_asked_once_per_day_and_only_withdrawals_are_checked(
    online: "MakeCollector", day_api: "OpApi", pin_today: Callable[[date], None]
) -> None:
    await discover(online, day_api)
    repo = day_api.paths("repository.officiele-overheidspublicaties.nl")
    # The event file, then each withdrawal's XML, to confirm it is gone (404 here). No
    # document is downloaded: that is the run's job, not discovery's.
    assert repo[0] == "/officielepublicaties/_events/2026-12-11.xml"
    assert sorted(repo[1:]) == [
        f"/officielepublicaties/stcrt/2026/{identifier}/1/xml/{identifier}.xml"
        for identifier in sorted(WITHDRAWN)
    ]
    # The recorded page says there is more from record 6; the mock has no more.
    assert day_api.sru_queries() == [("2026-12-11", None, 1, 1000), ("2026-12-11", None, 6, 1000)]


async def test_days_run_from_since_to_today_in_amsterdam(
    online: "MakeCollector", day_api: "OpApi", pin_today: Callable[[date], None]
) -> None:
    pin_today(date(2026, 12, 14))
    await discover(online, day_api, since=datetime(2026, 12, 9, 23, 30, tzinfo=UTC))
    days = [
        path.rsplit("/", 1)[1]
        for path in day_api.paths("repository.officiele-overheidspublicaties.nl")
        if "/_events/" in path
    ]
    # 23:30 UTC on the 9th is already the 10th in Amsterdam.
    assert days == [f"2026-12-{d}.xml" for d in (10, 11, 12, 13, 14)]
    sru_days = sorted({day for day, _, _, _ in day_api.sru_queries()})
    assert sru_days == [f"2026-12-{d}" for d in (10, 11, 12, 13, 14)]


async def test_event_files_are_read_at_most_31_days_back(
    online: "MakeCollector", day_api: "OpApi", pin_today: Callable[[date], None]
) -> None:
    await discover(online, day_api, route="event-files", since=datetime(2026, 1, 1, tzinfo=UTC))
    days = [
        p for p in day_api.paths("repository.officiele-overheidspublicaties.nl") if "/_events/" in p
    ]
    assert days[0].endswith("/2026-11-10.xml")
    assert len(days) == 32


async def test_a_day_without_an_event_file_is_quiet_not_an_error(
    online: "MakeCollector", day_api: "OpApi", pin_today: Callable[[date], None]
) -> None:
    pin_today(date(2026, 12, 12))  # no file for the 12th: 301 to the root, then 204
    refs = await discover(online, day_api)
    assert ids(refs, DocRefKind.DOCUMENT) == EVENT_DOCUMENTS | SRU_ONLY


async def test_a_missing_event_file_whose_root_fails_breaks_the_route(
    online: "MakeCollector", day_api: "OpApi", pin_today: Callable[[date], None]
) -> None:
    # The redirect alone does not mean "no file": the root must answer its empty 204.
    pin_today(date(2026, 12, 12))  # no file for the 12th: 301 to the root
    day_api.root_status = 503
    with pytest.raises(FetchFailedError):
        await discover(online, day_api)


@pytest.mark.parametrize("status", [500, 403, 429])
async def test_an_event_file_that_fails_otherwise_breaks_the_route(
    online: "MakeCollector", day_api: "OpApi", pin_today: Callable[[date], None], status: int
) -> None:
    day_api.event_status["2026-12-11"] = status
    with pytest.raises(FetchFailedError):
        await discover(online, day_api)


async def test_an_sru_failure_breaks_the_route(
    online: "MakeCollector", day_api: "OpApi", pin_today: Callable[[date], None]
) -> None:
    day_api.sru_status = 503
    with pytest.raises(FetchFailedError):
        await discover(online, day_api)


async def test_the_event_file_s_withdrawal_wins_over_an_sru_record_with_text(
    online: "MakeCollector", day_api: "OpApi", kit: "type[Kit]", pin_today: Callable[[date], None]
) -> None:
    day_api.sru[("2026-12-11", None, 1)] = kit.sru_response(
        [
            {
                "id": "stcrt-2026-29643",
                "collection": "stcrt",
                "group": "2026",
                "name": "Staatscourant",
            }
        ]
    )
    refs = {ref.native_id: ref for ref in await discover(online, day_api)}
    assert refs["stcrt-2026-29643"].kind is DocRefKind.WITHDRAWN


async def test_a_text_removed_one_day_and_added_back_the_next_is_a_document(
    online: "MakeCollector", kit: "type[Kit]", pin_today: Callable[[date], None]
) -> None:
    pin_today(date(2026, 12, 12))
    path = "stb/2026/stb-2026-1/1/xml"
    api = kit.Api(
        events={
            "2026-12-11": kit.event_file("2026-12-11", [(path, "20:00:00+01:00", "Verwijderd")]),
            "2026-12-12": kit.event_file("2026-12-12", [(path, "05:00:00+01:00", "Toegevoegd")]),
        }
    )
    [ref] = await discover(online, api)
    assert (ref.native_id, ref.kind) == ("stb-2026-1", DocRefKind.DOCUMENT)


async def test_a_metadata_only_change_is_a_document_when_sru_lists_the_text(
    online: "MakeCollector", kit: "type[Kit]", pin_today: Callable[[date], None]
) -> None:
    base = "kst/36800/kst-36800-1/1"
    api = kit.Api(
        events={
            "2026-12-11": kit.event_file(
                "2026-12-11",
                [
                    (f"{base}/metadata", "10:00:00+01:00", "Toegevoegd"),
                    ("kst/36800/kst-36800-2/1/metadata", "10:00:00+01:00", "Toegevoegd"),
                ],
            )
        },
        sru={
            ("2026-12-11", None, 1): kit.sru_response(
                [{"id": "kst-36800-1", "collection": "kst", "group": "36800", "name": "Kamerstuk"}]
            )
        },
    )
    refs = await discover(online, api)
    assert ids(refs) == {"kst-36800-1"}  # kst-36800-2: no XML event and no SRU record
    assert (await discover(online, api, route="event-files")) == []


# --- SRU slices -------------------------------------------------------------------------- #


async def test_sru_pages_are_followed_within_the_day(
    online: "MakeCollector", kit: "type[Kit]", pin_today: Callable[[date], None]
) -> None:
    def row(n: int) -> dict[str, str]:
        return {
            "id": f"stcrt-2026-{n}",
            "collection": "stcrt",
            "group": "2026",
            "name": "Staatscourant",
        }

    api = kit.Api(
        sru={
            ("2026-12-11", None, 1): kit.sru_response([row(1), row(2)], total=3, next_position=3),
            ("2026-12-11", None, 3): kit.sru_response([row(3)], total=3),
        }
    )
    refs = await discover(online, api, route="sru")
    assert [ref.native_id for ref in refs] == ["stcrt-2026-1", "stcrt-2026-2", "stcrt-2026-3"]
    assert [(start, size) for _, _, start, size in api.sru_queries()] == [(1, 1000), (3, 1000)]


async def test_a_day_too_big_for_one_slice_is_split_by_collection_not_paged_deeper(
    online: "MakeCollector", kit: "type[Kit]", pin_today: Callable[[date], None]
) -> None:
    api = kit.Api(
        sru={
            ("2026-12-11", None, 1): kit.sru_response([], total=12_000, next_position=1001),
            ("2026-12-11", "Staatsblad", 1): kit.sru_response(
                [{"id": "stb-2026-9", "collection": "stb", "group": "2026", "name": "Staatsblad"}]
            ),
        }
    )
    refs = await discover(online, api, route="sru")
    assert ids(refs) == {"stb-2026-9"}
    queries = api.sru_queries()
    assert queries[0] == ("2026-12-11", None, 1, 1000)
    assert {name for _, name, _, _ in queries[1:]} == {
        "Staatsblad", "Staatscourant", "Tractatenblad", "Kamerstuk", "Handelingen",
        "Kamervragen (Aanhangsel)", "Kamervragen zonder antwoord",
    }  # fmt: skip
    assert max(start for _, _, start, _ in queries) == 1  # never a deep offset


async def test_a_paging_loop_is_cut_off(
    online: "MakeCollector", kit: "type[Kit]", pin_today: Callable[[date], None]
) -> None:
    api = kit.Api(
        sru={("2026-12-11", None, 1): kit.sru_response([], total=5, next_position=1)}  # points back
    )
    assert await discover(online, api, route="sru") == []
    assert len(api.sru_queries()) == 1


# --- fallback routes ------------------------------------------------------------------- #


async def test_the_sru_route_finds_documents_but_no_withdrawals_and_reads_no_event_file(
    online: "MakeCollector", day_api: "OpApi", pin_today: Callable[[date], None]
) -> None:
    refs = await discover(online, day_api, route="sru")
    assert ids(refs) == SRU_ONLY
    assert {ref.route for ref in refs} == {"sru"}
    assert not [
        p for p in day_api.paths("repository.officiele-overheidspublicaties.nl") if "_events" in p
    ]


async def test_the_event_files_route_asks_no_sru(
    online: "MakeCollector", day_api: "OpApi", pin_today: Callable[[date], None]
) -> None:
    refs = await discover(online, day_api, route="event-files")
    assert ids(refs, DocRefKind.DOCUMENT) == EVENT_DOCUMENTS
    assert ids(refs, DocRefKind.WITHDRAWN) == WITHDRAWN
    assert day_api.sru_queries() == []


# --- backfill ------------------------------------------------------------------------- #


async def test_backfill_reads_one_sru_slice_per_day_of_the_window(
    online: "MakeCollector", day_api: "OpApi", pin_today: Callable[[date], None]
) -> None:
    async with online(day_api) as collector:
        refs = [ref async for ref in collector.backfill(date(2026, 12, 10), date(2026, 12, 12))]
    assert ids(refs) == SRU_ONLY
    assert {ref.route for ref in refs} == {"sru"}
    assert sorted({day for day, _, _, _ in day_api.sru_queries()}) == [
        "2026-12-10",
        "2026-12-11",
        "2026-12-12",
    ]
    assert not [
        p for p in day_api.paths("repository.officiele-overheidspublicaties.nl") if "_events" in p
    ]


async def test_backfill_refuses_a_route_that_cannot_backfill(
    online: "MakeCollector", day_api: "OpApi"
) -> None:
    async with online(day_api) as collector:
        with pytest.raises(ValueError, match="cannot backfill"):
            [
                ref
                async for ref in collector.backfill(
                    date(2026, 12, 10), date(2026, 12, 11), route="events"
                )
            ]


def test_only_the_sru_route_backfills(nl_op: RegisteredSource) -> None:
    routes = nl_op.create().routes()
    assert [route.name for route in routes] == ["events", "sru", "event-files"]
    assert [route.name for route in routes if route.backfill] == ["sru"]
