"""`fetch`: the publication's XML as the raw snapshot, plus its metadata in the reference.

The XML holds the text but only a pointer to its metadata, so `fetch` downloads the
`metadata` manifestation too and hands its entries to `parse` through `hints`.
"""

from collections.abc import Callable
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING

import pytest

from lawc.collectors.base import CollectorError, DocRef, FetchFailedError
from lawc.collectors.nl_op.publication import parse_metadata

if TYPE_CHECKING:
    from tests.collectors.nl_op.conftest import Kit, MakeCollector, OpApi

SINCE = datetime(2026, 12, 11, tzinfo=UTC)


async def motion_ref(online: "MakeCollector", api: "OpApi") -> DocRef:
    async with online(api) as collector:
        refs: list[DocRef] = [ref async for ref in collector.discover(SINCE, route="event-files")]
    return next(ref for ref in refs if ref.native_id == "kst-21501-02-3517")


async def test_fetch_returns_the_xml_and_puts_the_metadata_in_the_hints(
    online: "MakeCollector", day_api: "OpApi", kit: "type[Kit]", pin_today: Callable[[date], None]
) -> None:
    ref = await motion_ref(online, day_api)
    async with online(day_api) as collector:
        raw = await collector.fetch(ref)
        document = collector.parse(raw)
    assert raw.body == kit.fixture_raw("kst_motion")  # byte for byte
    assert raw.source_url == ref.url
    assert raw.ref.hints["metadata"] == parse_metadata(
        kit.recorded("metadata-kst-21501-02-3517.xml")
    )
    assert {k: v for k, v in raw.ref.hints.items() if k != "metadata"} == ref.hints
    assert raw.ref.native_id == ref.native_id
    assert document.work.native_id == "kst-21501-02-3517"
    assert collector.declared_schema_version(raw) == document.expression.schema_version
    paths = day_api.paths("repository.officiele-overheidspublicaties.nl")
    assert paths[-2:] == [
        "/officielepublicaties/kst/21501-02/kst-21501-02-3517/1/xml/kst-21501-02-3517.xml",
        "/officielepublicaties/kst/21501-02/kst-21501-02-3517/1/metadata/metadata.xml",
    ]


async def test_missing_metadata_fails_the_fetch(
    online: "MakeCollector", day_api: "OpApi", pin_today: Callable[[date], None]
) -> None:
    ref = await motion_ref(online, day_api)
    del day_api.metadata["kst-21501-02-3517"]
    async with online(day_api) as collector:
        with pytest.raises(FetchFailedError):
            await collector.fetch(ref)


async def test_missing_xml_fails_the_fetch(
    online: "MakeCollector", day_api: "OpApi", pin_today: Callable[[date], None]
) -> None:
    ref = await motion_ref(online, day_api)
    del day_api.files["kst-21501-02-3517"]
    async with online(day_api) as collector:
        with pytest.raises(FetchFailedError):
            await collector.fetch(ref)


async def test_a_reference_without_its_collection_cannot_be_fetched(
    online: "MakeCollector", day_api: "OpApi"
) -> None:
    ref = DocRef(
        native_id="stb-2026-454", url="https://repository.officiele-overheidspublicaties.nl/x.xml"
    )
    async with online(day_api) as collector:
        with pytest.raises(CollectorError, match="hints"):
            await collector.fetch(ref)
