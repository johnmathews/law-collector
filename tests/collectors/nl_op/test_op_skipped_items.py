"""W8 acceptance criterion 3: municipal and other decentralised items in an event file are
skipped and counted in a metric.

The recorded (trimmed) event file of 2026-12-11 holds 19 decentralised publications (12
`gmb`, 3 `prb`, 3 `wsb`, 1 `bgr`), each with up to six events, next to the national ones.
The counter is process-global, so each test compares it before and after (xdist runs each
worker in its own process; within one, tests run one at a time).
"""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING

from prometheus_client import REGISTRY

from lawc.collectors.nl_op.collections import metric_label, skip_reason

if TYPE_CHECKING:
    from tests.collectors.nl_op.conftest import Kit, MakeCollector, OpApi

METRIC = "lawc_collector_skipped_items_total"
SINCE = datetime(2026, 12, 11, tzinfo=UTC)
# (reason, collection) -> publications skipped in the recorded day (event file and SRU page)
RECORDED_DAY = {
    ("decentralised_collection", "gmb"): 12,
    ("decentralised_collection", "prb"): 3,
    ("decentralised_collection", "wsb"): 3,
    ("decentralised_collection", "bgr"): 1,
    ("out_of_scope_collection", "blg"): 4,  # 2 in the event file, 2 more on the SRU page
    ("out_of_scope_collection", "ah"): 1,
    ("no_xml", "kst"): 3,  # kst-1284991, kst-1270185 (event file), kst-1285182 (SRU)
    ("no_xml", "stcrt"): 1,  # stcrt-2026-39928: SRU lists it, without XML
}


def value(reason: str, collection: str) -> float:
    labels = {"source": "nl_op", "reason": reason, "collection": collection}
    return REGISTRY.get_sample_value(METRIC, labels) or 0.0


@contextmanager
def deltas(keys: list[tuple[str, str]]) -> Iterator[dict[tuple[str, str], float]]:
    before = {key: value(*key) for key in keys}
    result: dict[tuple[str, str], float] = {}
    yield result
    result.update({key: value(*key) - before[key] for key in keys})


async def test_decentralised_items_in_the_recorded_event_file_are_skipped_and_counted(
    online: "MakeCollector", day_api: "OpApi", pin_today: Callable[[date], None]
) -> None:
    keys = list(RECORDED_DAY)
    with deltas(keys) as counted:
        async with online(day_api) as collector:
            refs = [ref async for ref in collector.discover(SINCE)]
    assert counted == RECORDED_DAY
    assert not [ref for ref in refs if ref.native_id.startswith(("gmb-", "prb-", "wsb-", "bgr-"))]


async def test_a_publication_is_counted_once_however_often_it_appears(
    online: "MakeCollector", kit: "type[Kit]", pin_today: Callable[[date], None]
) -> None:
    pin_today(date(2026, 12, 12))
    events = kit.published("gmb", "2026", "gmb-2026-1", "10:00:00+01:00")
    api = kit.Api(
        events={
            "2026-12-11": kit.event_file("2026-12-11", events),
            "2026-12-12": kit.event_file("2026-12-12", events),
        },
        sru={
            ("2026-12-12", None, 1): kit.sru_response(
                [{"id": "gmb-2026-1", "collection": "gmb", "group": "2026", "name": "Gemeenteblad"}]
            )
        },
    )
    key = ("decentralised_collection", "gmb")
    with deltas([key]) as counted:
        async with online(api) as collector:
            assert [ref async for ref in collector.discover(SINCE)] == []
    assert counted == {key: 1}


async def test_an_unknown_collection_is_out_of_scope_under_the_label_other(
    online: "MakeCollector", kit: "type[Kit]", pin_today: Callable[[date], None]
) -> None:
    api = kit.Api(
        events={
            "2026-12-11": kit.event_file(
                "2026-12-11", kit.published("xyz", "2026", "xyz-2026-1", "10:00:00+01:00")
            )
        }
    )
    key = ("out_of_scope_collection", "other")
    with deltas([key]) as counted:
        async with online(api) as collector:
            assert [ref async for ref in collector.discover(SINCE, route="event-files")] == []
    assert counted == {key: 1}


def test_the_scope_and_the_labels() -> None:
    assert [skip_reason(c) for c in ("stb", "stcrt", "trb", "kst", "h-tk", "ah-tk", "kv-tk")] == [
        None
    ] * 7
    assert {skip_reason(c) for c in ("gmb", "prb", "wsb", "bgr")} == {"decentralised_collection"}
    assert {skip_reason(c) for c in ("blg", "h-ek", "kv", "nieuw")} == {"out_of_scope_collection"}
    assert [metric_label(c) for c in ("gmb", "blg", "kst", "nieuw")] == [
        "gmb",
        "blg",
        "kst",
        "other",
    ]
