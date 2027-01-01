"""Discovery on recorded CELLAR data: the feed, the SPARQL sweep, metadata and skips.

The recorded day (conftest) is page 1 of the feed for 2026-12-11 (14 works), its
metadata, and the sweep of 2026-12-11, which adds two works the page does not list.
A consolidation's references carry its series, `consolidated:<base CELEX>`, as their
native id, the base CELEX taken from the recorded metadata (`based_on_celex`).
The skipped-items counter is process-global, so tests compare it before and after
(xdist runs each worker in its own process; within one, tests run one at a time).
"""

import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING

import pytest
from prometheus_client import REGISTRY

from lawc.collectors.base import CollectorError, DocRef, DocRefKind
from lawc.collectors.eu_cellar import collector as collector_module
from lawc.collectors.eu_cellar.collector import FEED, SPARQL

if TYPE_CHECKING:
    from tests.collectors.eu_cellar.conftest import CellarApi, Kit, MakeCollector

SINCE = datetime(2026, 12, 11, tzinfo=UTC)
FOUR = ["nl", "en", "de", "fr"]
CONSOLIDATION = "7218f8a8-f40c-11f1-a9c0-01aa75ed71a1"  # of Regulation 833/2014
# work -> the languages discovered for it, on the primary route
RECORDED_DAY: dict[str, list[str]] = {
    "006550d7-f504-11f1-a9c0-01aa75ed71a1": FOUR,  # OJ C, found by the sweep only
    "642e787c-f503-11f1-a9c0-01aa75ed71a1": FOUR,  # OJ C, C/2026/6591
    "64dfc71d-f503-11f1-a9c0-01aa75ed71a1": FOUR,  # OJ C, C/2026/6536
    "7091b475-f503-11f1-a9c0-01aa75ed71a1": ["de"],  # OJ L corrigendum, German only
    "consolidated:32014R0833": FOUR,  # consolidation 7218f8a8-..., notified 17 times
    "consolidated:32011L0016": FOUR,  # consolidation ba6f5a80-..., valid from 2030
}
SKIPPED_DAY = {
    ("out_of_scope_class", "procurement"): 3,
    ("out_of_scope_class", "signature"): 3,
    ("out_of_scope_class", "other"): 2,  # two Council documents (sector 5, not in the OJ)
    ("no_celex", "act_consolidated"): 2,  # one from the page, one from the sweep
}
METRIC = "lawc_collector_skipped_items_total"


def value(reason: str, collection: str) -> float:
    labels = {"source": "eu_cellar", "reason": reason, "collection": collection}
    return REGISTRY.get_sample_value(METRIC, labels) or 0.0


@contextmanager
def deltas(keys: list[tuple[str, str]]) -> Iterator[dict[tuple[str, str], float]]:
    before = {key: value(*key) for key in keys}
    result: dict[tuple[str, str], float] = {}
    yield result
    result.update({key: value(*key) - before[key] for key in keys})


def by_work(refs: list[DocRef]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for ref in refs:
        out.setdefault(ref.native_id, []).append(str(ref.language))
    return out


async def test_the_recorded_day_gives_one_reference_per_work_and_language(
    online: "MakeCollector", day_api: "CellarApi", pin_now: Callable[[datetime], None]
) -> None:
    async with online(day_api) as collector:
        refs = [ref async for ref in collector.discover(SINCE)]
    assert by_work(refs) == RECORDED_DAY
    assert len(refs) == 21
    assert len({ref.dedup_key for ref in refs}) == len(refs)
    notice = next(r for r in refs if r.native_id.startswith("642e787c") and r.language == "en")
    assert notice.kind is DocRefKind.DOCUMENT
    assert notice.expression_native_id == "642e787c-f503-11f1-a9c0-01aa75ed71a1.en"
    assert (
        notice.url
        == "https://publications.europa.eu/resource/cellar/642e787c-f503-11f1-a9c0-01aa75ed71a1"
    )
    assert notice.accept == "application/zip;mtype=fmx4"
    assert notice.route == FEED
    assert notice.hints["class"] == "official-journal-act"
    assert notice.hints["language_code"] == "ENG"
    assert notice.hints["formats"] == ["fmx4", "xhtml"]
    metadata = notice.hints["metadata"]
    assert isinstance(metadata, dict)
    assert metadata["oj_reference"] == ["C/2026/6591"]
    assert notice.hints["cellar_id"] == "642e787c-f503-11f1-a9c0-01aa75ed71a1"


async def test_every_request_says_who_asks(
    online: "MakeCollector", day_api: "CellarApi", pin_now: Callable[[datetime], None]
) -> None:
    async with online(day_api) as collector:
        assert [ref async for ref in collector.discover(SINCE)]
    assert len(day_api.requests) > 1
    for request in day_api.requests:
        assert request.headers["user-agent"].startswith("Constanto/")
        assert "(+https://constanto.eu; " in request.headers["user-agent"]


async def test_a_consolidation_is_discovered_as_a_version_of_its_series(
    online: "MakeCollector", day_api: "CellarApi", pin_now: Callable[[datetime], None]
) -> None:
    """Blocking 2: the work is the base act's series; the version is the CELLAR work."""
    async with online(day_api) as collector:
        refs = [ref async for ref in collector.discover(SINCE)]
    found = [r for r in refs if r.native_id == "consolidated:32014R0833"]
    assert [r.expression_native_id for r in found] == [
        f"{CONSOLIDATION}.{language}" for language in FOUR
    ]
    assert {r.url for r in found} == {
        f"https://publications.europa.eu/resource/cellar/{CONSOLIDATION}"
    }
    assert {r.hints["cellar_id"] for r in found} == {CONSOLIDATION}
    assert {r.hints["class"] for r in found} == {"act_consolidated"}


async def test_a_consolidation_without_one_base_act_is_skipped_and_counted(
    online: "MakeCollector", kit: "type[Kit]", pin_now: Callable[[datetime], None]
) -> None:
    rows = [
        row
        for row in kit.recorded_rows()
        if not (
            row["work"]["value"].endswith(CONSOLIDATION) and row["k"]["value"] == "based_on_celex"
        )
    ]
    page = kit.feed_page(
        [(CONSOLIDATION, "2026-12-11T10:00:00.000+01:00", "update", ["act_consolidated"])],
        page=1,
        more=False,
    )
    api = kit.Api(feed={1: page}, rows=rows)
    with deltas([("no_base_act", "act_consolidated")]) as counted:
        async with online(api) as collector:
            refs = [ref async for ref in collector.discover(SINCE)]
    assert refs == []
    assert counted == {("no_base_act", "act_consolidated"): 1}


def acts(kit: "type[Kit]", dated: int, undated: int) -> "CellarApi":
    """Acts that changed on the day, `undated` of them without any date to start from."""
    cdm = "http://publications.europa.eu/ontology/cdm#"
    works = [f"00000000-0000-4000-8000-{n:012d}" for n in range(1, dated + undated + 1)]
    rows = []
    for number, work in enumerate(works):
        facts = [("type", f"{cdm}official-journal-act"), ("format", "ENG|fmx4")]
        if number >= undated:
            facts.append(("date_publication", "2026-12-11"))
        rows += [
            {"work": {"value": f"{kit.cellar}{work}"}, "k": {"value": k}, "v": {"value": v}}
            for k, v in facts
        ]
    at, kind = "2026-12-11T10:00:00.000+01:00", ["official-journal-act"]
    page = kit.feed_page([(work, at, "update", kind) for work in works], page=1, more=False)
    return kit.Api(feed={1: page}, rows=rows)


@pytest.mark.parametrize(("dated", "undated"), [(100, 7), (0, 4), (0, 10), (33, 11)])
async def test_acts_that_the_eu_has_not_dated_yet_are_skipped_and_counted(
    online: "MakeCollector",
    kit: "type[Kit]",
    pin_now: Callable[[datetime], None],
    dated: int,
    undated: int,
) -> None:
    """Seven changed on 22 December 2026, among some 120 laws. On a quiet day a few are all."""
    async with online(acts(kit, dated, undated)) as collector:
        refs = [ref async for ref in collector.discover(SINCE)]
        assert collector.skipped is not None
        assert collector.skipped["no_start_date"] == undated
    assert len(refs) == dated


async def test_the_log_names_the_acts_without_a_date(
    online: "MakeCollector",
    kit: "type[Kit]",
    pin_now: Callable[[datetime], None],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The look-back asks for 14 days. After that only this line says which act is missing."""
    with caplog.at_level(logging.INFO, logger="lawc.collectors.eu_cellar"):
        async with online(acts(kit, 1, 2)) as collector:
            _ = [ref async for ref in collector.discover(SINCE)]
    [line] = [r.getMessage() for r in caplog.records if "no date" in r.getMessage()]
    assert [f"{n:012d}" in line for n in (1, 2, 3)] == [True, True, False]


async def test_the_log_names_at_most_fifty_acts(
    online: "MakeCollector",
    kit: "type[Kit]",
    pin_now: Callable[[datetime], None],
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.INFO, logger="lawc.collectors.eu_cellar"):
        async with online(acts(kit, 200, 60)) as collector:
            _ = [ref async for ref in collector.discover(SINCE)]
    [line] = [r.getMessage() for r in caplog.records if "no date" in r.getMessage()]
    assert line.startswith("60 acts")
    assert line.count("00000000-0000-4000-8000-") == 50


async def test_many_acts_without_a_date_end_discovery_with_an_error(
    online: "MakeCollector", kit: "type[Kit]", pin_now: Callable[[datetime], None]
) -> None:
    """More than ten, and more than a quarter: CELLAR describes its acts in another way."""
    async with online(acts(kit, 32, 11)) as collector:
        with pytest.raises(CollectorError, match="11 of 43 acts have no date"):
            _ = [ref async for ref in collector.discover(SINCE)]


async def test_skips_are_counted_once_per_work_in_the_shared_counter(
    online: "MakeCollector", day_api: "CellarApi", pin_now: Callable[[datetime], None]
) -> None:
    with deltas(list(SKIPPED_DAY)) as counted:
        async with online(day_api) as collector:
            refs = [ref async for ref in collector.discover(SINCE)]
    assert counted == SKIPPED_DAY
    assert "81712fb8-f422-11f1-a9c0-01aa75ed71a1" not in by_work(refs)


async def test_the_feed_is_read_page_by_page_until_more_entries_is_false(
    online: "MakeCollector",
    day_api: "CellarApi",
    kit: "type[Kit]",
    pin_now: Callable[[datetime], None],
) -> None:
    async with online(day_api) as collector:
        _ = [ref async for ref in collector.discover(SINCE)]
    feed = [r for r in day_api.requests if r.url.path.endswith("/ingestion")]
    assert [r.url.params["page"] for r in feed] == ["1", "2"]
    first = feed[0]
    assert first.url.params["startDate"] == "2026-12-11T01:00:00"  # Brussels time
    assert first.url.params["endDate"] == "2026-12-11T23:59:59"
    assert first.url.params["wemiClasses"] == "work"
    assert first.headers["accept"] == "application/atom+xml"


async def test_metadata_is_asked_in_batches_of_forty(
    online: "MakeCollector", kit: "type[Kit]", pin_now: Callable[[datetime], None]
) -> None:
    ids = [f"00000000-0000-0000-0000-{n:012d}" for n in range(85)]
    page = kit.feed_page(
        [(i, "2026-12-11T10:00:00.000+01:00", "create", ["resource_legal"]) for i in ids],
        page=1,
        more=False,
    )
    api = kit.Api(feed={1: page})
    with deltas([("no_metadata", "resource_legal")]) as counted:
        async with online(api) as collector:
            assert [ref async for ref in collector.discover(SINCE)] == []
    batches = api.queries("SELECT DISTINCT ?work ?k ?v")
    assert [len(set(q.split("cellar:")[2:])) for q in batches] == [40, 40, 5]
    assert counted == {("no_metadata", "resource_legal"): 85}


async def test_a_delete_notification_never_becomes_a_withdrawal(
    online: "MakeCollector", kit: "type[Kit]", pin_now: Callable[[datetime], None]
) -> None:
    """F4: a delete may be part of a reingestion; the work stays published."""
    notice = "642e787c-f503-11f1-a9c0-01aa75ed71a1"
    page = kit.feed_page(
        [
            (notice, "2026-12-11T09:00:00.000+01:00", "create", ["resource_legal"]),
            (notice, "2026-12-11T10:00:00.000+01:00", "delete", ["resource_legal"]),
        ],
        page=1,
        more=False,
    )
    api = kit.Api(
        feed={1: page},
        rows=kit.recorded_rows(),
        sweeps={("2026-12-11T00:00:00+00:00", kit.first): kit.sweep_rows([notice])},
    )
    with deltas([("delete_notification", "resource_legal")]) as counted:
        async with online(api) as collector:
            refs = [ref async for ref in collector.discover(SINCE)]
    assert refs == []
    assert not [ref for ref in refs if ref.kind is DocRefKind.WITHDRAWN]
    assert counted == {("delete_notification", "resource_legal"): 1}


async def test_the_sparql_route_reads_no_feed(
    online: "MakeCollector", day_api: "CellarApi", pin_now: Callable[[datetime], None]
) -> None:
    async with online(day_api) as collector:
        refs = [ref async for ref in collector.discover(SINCE, route=SPARQL)]
    assert not [p for p in day_api.paths() if p.endswith("/ingestion")]
    assert sorted(by_work(refs)) == sorted(RECORDED_DAY)  # the sweep lists all six
    assert {ref.route for ref in refs} == {SPARQL}


async def test_a_feed_that_never_ends_breaks_off_with_an_error(
    online: "MakeCollector",
    kit: "type[Kit]",
    pin_now: Callable[[datetime], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(collector_module, "MAX_FEED_PAGES", 3)
    endless = kit.feed_page(
        [("00000000-0000-0000-0000-000000000001", "2026-12-11T10:00:00.000+01:00", "create", [])],
        page=1,
        more=True,
    )
    api = kit.Api(feed=dict.fromkeys(range(1, 10), endless))
    async with online(api) as collector:
        with pytest.raises(CollectorError, match="more than 3 pages"):
            _ = [ref async for ref in collector.discover(SINCE)]


async def test_a_failing_feed_is_a_fetch_failure(
    online: "MakeCollector", kit: "type[Kit]", pin_now: Callable[[datetime], None]
) -> None:
    api = kit.Api(feed_status=503)
    async with online(api) as collector:
        with pytest.raises(CollectorError, match="ingestion"):
            _ = [ref async for ref in collector.discover(SINCE)]


async def test_the_sweep_pages_by_key_while_pages_are_full(
    online: "MakeCollector", kit: "type[Kit]", pin_now: Callable[[datetime], None]
) -> None:
    """Fold-in: each page starts after the last work of the one before, never at an offset."""
    ids = [f"00000000-0000-0000-0000-{n:012d}" for n in range(1000)]
    last = ids[-1]
    api = kit.Api(
        sweeps={
            ("2026-12-11T00:00:00+00:00", kit.first): kit.sweep_rows(ids),
            ("2026-12-11T00:00:00+00:00", kit.cellar + last): kit.sweep_rows(
                ["00000000-0000-0000-0000-999999999999"]
            ),
        },
        rows=[],
    )
    with deltas([("no_metadata", "other")]) as counted:
        async with online(api) as collector:
            _ = [ref async for ref in collector.discover(SINCE, route=SPARQL)]
    sweeps = api.queries("SELECT DISTINCT ?work ?modified")
    assert len(sweeps) == 2
    assert "STR(?work) >" not in sweeps[0]
    assert f'FILTER(STR(?work) > "{kit.cellar}{last}")' in sweeps[1]
    assert not [q for q in sweeps if "OFFSET" in q]
    assert counted == {("no_metadata", "other"): 1001}  # every work read once


async def test_a_sweep_page_that_does_not_move_forward_is_an_error(
    online: "MakeCollector", kit: "type[Kit]", pin_now: Callable[[datetime], None]
) -> None:
    """A server that ignores the key would loop on the same page; that is refused."""
    ids = [f"00000000-0000-0000-0000-{n:012d}" for n in range(1000)]
    full = kit.sweep_rows(ids)
    api = kit.Api(
        sweeps={
            ("2026-12-11T00:00:00+00:00", kit.first): full,
            ("2026-12-11T00:00:00+00:00", kit.cellar + ids[-1]): full,
        }
    )
    async with online(api) as collector:
        with pytest.raises(CollectorError, match="did not move past"):
            _ = [ref async for ref in collector.discover(SINCE, route=SPARQL)]


HALVINGS = "lawc_collector_metadata_batch_halvings_total"
METADATA = "SELECT DISTINCT ?work ?k ?v"


def halvings() -> float:
    return REGISTRY.get_sample_value(HALVINGS, {"source": "eu_cellar"}) or 0.0


async def test_a_metadata_batch_at_the_row_cap_is_halved_until_each_half_fits(
    online: "MakeCollector",
    kit: "type[Kit]",
    pin_now: Callable[[datetime], None],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """W27: an answer at the cap may be cut short, so the batch is asked for in halves."""
    async with online(kit.recorded_day_api()) as collector:
        whole = [ref async for ref in collector.discover(SINCE)]
    monkeypatch.setattr(collector_module, "METADATA_ROW_CAP", 200)  # the batch has 418 rows
    api = kit.recorded_day_api()
    before = halvings()
    with caplog.at_level(logging.WARNING, logger="lawc.collectors.eu_cellar"):
        async with online(api) as collector:
            halved = [ref async for ref in collector.discover(SINCE)]
    # Nothing is lost to the cap: the same references with the same metadata.
    assert [(r.expression_native_id, r.hints) for r in halved] == [
        (r.expression_native_id, r.hints) for r in whole
    ]
    batches = [kit.cellar_ids(query) for query in api.queries(METADATA)]
    first, middle = batches[0], len(batches[0]) // 2
    assert batches[1] == first[:middle]  # the low half first, split again if it must be
    assert first[middle:] in batches[2:]
    split = halvings() - before
    assert split >= 1
    assert len(batches) == 1 + 2 * split  # each halving asks for two halves
    warnings = [
        r.getMessage() for r in caplog.records if "asking for it in two halves" in r.getMessage()
    ]
    assert len(warnings) == split
    assert f"the SPARQL metadata of {len(first)} works" in warnings[0]


async def test_a_single_work_over_the_row_cap_fails_naming_it(
    online: "MakeCollector",
    day_api: "CellarApi",
    pin_now: Callable[[datetime], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The floor is one work: its metadata alone at the cap cannot be split, so the run
    fails with an error naming it rather than collecting a cut answer."""
    monkeypatch.setattr(collector_module, "METADATA_ROW_CAP", 50)  # 7218f8a8 has 53 rows
    before = halvings()
    async with online(day_api) as collector:
        with pytest.raises(
            CollectorError, match=f"work {CONSOLIDATION} alone reached the cap of 50"
        ):
            _ = [ref async for ref in collector.discover(SINCE)]
    assert halvings() - before >= 1
    [first, *_] = day_api.queries(METADATA)
    assert first.rstrip().endswith("LIMIT 50")


async def test_backfill_queries_one_day_slice_per_day(
    online: "MakeCollector", day_api: "CellarApi", pin_now: Callable[[datetime], None]
) -> None:
    async with online(day_api) as collector:
        refs = [ref async for ref in collector.backfill(date(2026, 12, 10), date(2026, 12, 11))]
    sweeps = day_api.queries("SELECT DISTINCT ?work ?modified")
    assert len(sweeps) == 2
    assert '?modified >= "2026-12-10T00:00:00+00:00"' in sweeps[0]
    assert '?modified < "2026-12-11T00:00:00+00:00"' in sweeps[0]
    assert '?modified >= "2026-12-11T00:00:00+00:00"' in sweeps[1]
    assert '?modified < "2026-12-12T00:00:00+00:00"' in sweeps[1]
    assert not [p for p in day_api.paths() if p.endswith("/ingestion")]
    assert sorted(by_work(refs)) == sorted(RECORDED_DAY)


async def test_backfill_refuses_the_feed_route(
    online: "MakeCollector", day_api: "CellarApi", pin_now: Callable[[datetime], None]
) -> None:
    async with online(day_api) as collector:
        with pytest.raises(ValueError, match="cannot backfill"):
            _ = [
                ref
                async for ref in collector.backfill(
                    date(2026, 12, 10), date(2026, 12, 11), route=FEED
                )
            ]
