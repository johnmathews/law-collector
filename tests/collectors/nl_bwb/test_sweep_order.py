"""The backfill sweep yields one regulation's same-date toestanden in label order.

SRU sorts labels as text (`_10` before `_9`), and for two versions of one date in one run the
one staged later becomes current, so the sweep must never yield a lower same-date label after
a higher one (docs/pipeline.md section 3), even when a regulation's records are split.
"""

import logging
from collections.abc import Callable, Sequence
from datetime import date
from typing import TYPE_CHECKING

import pytest
from prometheus_client import REGISTRY

from lawc.collectors.base import DocRef, DocRefKind
from lawc.collectors.nl_bwb import collector as bwb_collector
from lawc.collectors.nl_bwb.manifest import label_order

if TYPE_CHECKING:
    from tests.collectors.nl_bwb.conftest import BwbApi, Kit, MakeCollector

ALL = "cql.allRecords=1"
DAY = "2026-05-01"
SPLITS = "lawc_collector_sweep_split_regulations_total"
STALE = "lawc_collector_sweep_stale_labels_skipped_total"


def row(bwb_id: str, label: str) -> dict[str, str]:
    return {"id": bwb_id, "label": label, "start": label.split("_")[0], "end": "9999-12-31"}


def text_order(sequences: Sequence[int]) -> list[int]:
    return sorted(sequences, key=str)


def api_for(kit: "type[Kit]", rows: list[dict[str, str]]) -> "BwbApi":
    api = kit.Api()
    for bwb_id in {r["id"] for r in rows}:
        api.manifests[bwb_id] = kit.manifest_xml(bwb_id, [r for r in rows if r["id"] == bwb_id])
    api.sru[(ALL, 1)] = kit.sru_response(rows, total=len(rows))
    return api


async def sweep_refs(online: "MakeCollector", api: "BwbApi") -> list[DocRef]:
    async with online(api) as collector:
        return [r async for r in collector.backfill(date(2026, 1, 1), date(2026, 12, 31))]


async def sweep(online: "MakeCollector", api: "BwbApi") -> list[str]:
    return [ref.expression_native_id or "" for ref in await sweep_refs(online, api)]


def counter(name: str) -> float:
    return REGISTRY.get_sample_value(name, {"source": "nl_bwb"}) or 0.0


async def test_eleven_same_day_labels_come_out_in_label_order(
    online: "MakeCollector", kit: "type[Kit]", pin_today: Callable[[date], None]
) -> None:
    rows = [row("BWBR1", f"{DAY}_{n}") for n in text_order(range(11))]
    assert [r["label"][-2:] for r in rows][:3] == ["_0", "_1", "10"]  # SRU's text order
    got = await sweep(online, api_for(kit, rows))
    assert got == [f"BWBR1_{DAY}_{n}" for n in range(11)]


async def test_a_correction_pair_delivered_backwards_is_sorted(
    online: "MakeCollector", kit: "type[Kit]", pin_today: Callable[[date], None]
) -> None:
    rows = [row("BWBR1", f"{DAY}_1"), row("BWBR1", f"{DAY}_0")]
    got = await sweep(online, api_for(kit, rows))
    assert got == [f"BWBR1_{DAY}_0", f"BWBR1_{DAY}_1"]


async def test_a_lower_label_returning_after_a_higher_one_is_skipped(
    online: "MakeCollector",
    kit: "type[Kit]",
    pin_today: Callable[[date], None],
    caplog: pytest.LogCaptureFixture,
) -> None:
    rows = [
        row("BWBR1", f"{DAY}_10"),
        row("BWBR2", "2026-06-01_0"),
        row("BWBR1", f"{DAY}_9"),
    ]
    splits, stale = counter(SPLITS), counter(STALE)
    with caplog.at_level(logging.WARNING, logger="lawc.collectors.nl_bwb"):
        got = await sweep(online, api_for(kit, rows))
    assert got == [f"BWBR1_{DAY}_10", "BWBR2_2026-06-01_0"]
    assert counter(SPLITS) == splits + 1
    assert counter(STALE) == stale + 1
    assert any("BWBR1" in r.getMessage() and "split" in r.getMessage() for r in caplog.records)


async def test_a_higher_label_returning_later_is_yielded(
    online: "MakeCollector", kit: "type[Kit]", pin_today: Callable[[date], None]
) -> None:
    rows = [
        row("BWBR1", f"{DAY}_10"),
        row("BWBR2", "2026-06-01_0"),
        row("BWBR1", f"{DAY}_11"),
        row("BWBR1", "2026-07-01_0"),
    ]
    splits, stale = counter(SPLITS), counter(STALE)
    got = await sweep(online, api_for(kit, rows))
    assert got == [
        f"BWBR1_{DAY}_10",
        "BWBR2_2026-06-01_0",
        f"BWBR1_{DAY}_11",
        "BWBR1_2026-07-01_0",
    ]
    assert counter(SPLITS) == splits + 1
    assert counter(STALE) == stale


async def test_the_regulation_buffer_is_capped_at_2000_records() -> None:
    assert bwb_collector.REGULATION_BUFFER_CAP == 2000


async def test_a_regulation_over_the_cap_flushes_and_later_stale_labels_are_skipped(
    online: "MakeCollector",
    kit: "type[Kit]",
    pin_today: Callable[[date], None],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(bwb_collector, "REGULATION_BUFFER_CAP", 3)
    rows = [row("BWBR1", f"{DAY}_{n}") for n in (2, 5, 6, 4, 7)]
    stale, splits = counter(STALE), counter(SPLITS)
    with caplog.at_level(logging.WARNING, logger="lawc.collectors.nl_bwb"):
        got = await sweep(online, api_for(kit, rows))
    # The first three are flushed sorted at the cap; _4 is then below _6 and skipped; _7 follows.
    assert got == [f"BWBR1_{DAY}_{n}" for n in (2, 5, 6, 7)]
    assert counter(STALE) == stale + 1
    assert counter(SPLITS) == splits + 1  # the next record of the flushed regulation
    assert any("buffer" in r.getMessage() for r in caplog.records)
    assert any("BWBR1" in r.getMessage() and "split" in r.getMessage() for r in caplog.records)


async def test_past_the_map_cap_the_sweep_logs_once_and_stops_recording(
    online: "MakeCollector",
    kit: "type[Kit]",
    pin_today: Callable[[date], None],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(bwb_collector, "SPLIT_MAP_CAP", 1)
    rows = [
        row("BWBR1", f"{DAY}_0"),
        row("BWBR2", f"{DAY}_10"),
        row("BWBR3", "2026-06-01_0"),
        row("BWBR2", f"{DAY}_9"),
    ]
    with caplog.at_level(logging.WARNING, logger="lawc.collectors.nl_bwb"):
        got = await sweep(online, api_for(kit, rows))
    # BWBR1 fills the map; BWBR2 is not recorded, so its late _9 is no longer caught.
    assert got == [f"BWBR1_{DAY}_0", f"BWBR2_{DAY}_10", "BWBR3_2026-06-01_0", f"BWBR2_{DAY}_9"]
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1
    assert "stops recording" in errors[0].getMessage()


def kinds(refs: list[DocRef]) -> dict[str, DocRefKind]:
    return {ref.expression_native_id or "": ref.kind for ref in refs}


async def test_a_deleted_lower_label_returning_after_a_higher_one_is_withdrawn(
    online: "MakeCollector", kit: "type[Kit]", pin_today: Callable[[date], None]
) -> None:
    rows = [
        row("BWBR1", f"{DAY}_10"),
        row("BWBR2", "2026-06-01_0"),
        {**row("BWBR1", f"{DAY}_9"), "deleted": "true"},
    ]
    stale = counter(STALE)
    refs = await sweep_refs(online, api_for(kit, rows))
    by_id = kinds(refs)
    assert by_id[f"BWBR1_{DAY}_9"] == DocRefKind.WITHDRAWN
    assert by_id[f"BWBR1_{DAY}_10"] != DocRefKind.WITHDRAWN
    assert counter(STALE) == stale


async def test_a_withdrawn_higher_label_does_not_hide_a_live_lower_one(
    online: "MakeCollector", kit: "type[Kit]", pin_today: Callable[[date], None]
) -> None:
    rows = [
        {**row("BWBR1", f"{DAY}_10"), "deleted": "true"},
        row("BWBR2", "2026-06-01_0"),
        row("BWBR1", f"{DAY}_9"),
    ]
    stale = counter(STALE)
    refs = await sweep_refs(online, api_for(kit, rows))
    by_id = kinds(refs)
    assert by_id[f"BWBR1_{DAY}_10"] == DocRefKind.WITHDRAWN
    assert f"BWBR1_{DAY}_9" in by_id
    assert by_id[f"BWBR1_{DAY}_9"] != DocRefKind.WITHDRAWN
    assert counter(STALE) == stale


async def test_a_withdrawal_comes_out_in_label_order_with_live_labels(
    online: "MakeCollector", kit: "type[Kit]", pin_today: Callable[[date], None]
) -> None:
    rows = [{**row("BWBR1", f"{DAY}_1"), "deleted": "true"}, row("BWBR1", f"{DAY}_0")]
    refs = await sweep_refs(online, api_for(kit, rows))
    assert [ref.expression_native_id for ref in refs] == [f"BWBR1_{DAY}_0", f"BWBR1_{DAY}_1"]
    assert [ref.kind for ref in refs][1] == DocRefKind.WITHDRAWN
    assert refs[0].kind != DocRefKind.WITHDRAWN


def test_label_order_treats_a_non_ascii_digit_as_non_numeric() -> None:
    assert label_order("2026-05-01_\u00b2") == ("2026-05-01_\u00b2", -1)
