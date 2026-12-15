"""A `Verwijderd` is a withdrawal only once the publication's XML is really gone (W20).

The repository replaces a publication by removing its manifestations and adding them
again: `h-tk-20252026-57-6` in the recorded event file of 2026-12-14 was removed at
10:00:21 and added back at 10:00:23. A run that reads the event files between the two
events sees only the `Verwijderd`, and would tombstone a live work with a false
`withdrawn` event. So before it yields a withdrawal, discovery asks the fetch layer for
the publication's XML: 404 or 410 confirms it; a text still served (200, or 304 to a
conditional request) means a replacement in progress, and anything else (a 5xx, a 429)
leaves the question open. Neither of those is withdrawn; each is counted in the shared
skipped-items counter.

The recorded (trimmed) event file of 2026-12-11 removes the XML of two Staatscourant
notices, `stcrt-2026-29643` and `stcrt-2026-32012`; the mock serves neither by default
(404, as the source did on 2026-12-14).
"""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING

import httpx2
import pytest
from prometheus_client import REGISTRY

from lawc.collectors.base import DocRef, DocRefKind

if TYPE_CHECKING:
    from tests.collectors.nl_op.conftest import Kit, MakeCollector, OpApi

METRIC = "lawc_collector_skipped_items_total"
SINCE = datetime(2026, 12, 11, tzinfo=UTC)
VICTIM, OTHER = "stcrt-2026-29643", "stcrt-2026-32012"
UNCONFIRMED, CHECK_FAILED = "withdrawal_unconfirmed", "withdrawal_check_failed"


def value(reason: str) -> float:
    labels = {"source": "nl_op", "reason": reason, "collection": "stcrt"}
    return REGISTRY.get_sample_value(METRIC, labels) or 0.0


@contextmanager
def deltas() -> Iterator[dict[str, float]]:
    """How much each withdrawal reason moved (the counter is process-global)."""
    before = {reason: value(reason) for reason in (UNCONFIRMED, CHECK_FAILED)}
    result: dict[str, float] = {}
    yield result
    result.update({reason: value(reason) - count for reason, count in before.items()})


async def discover(online: "MakeCollector", api: "OpApi") -> list[DocRef]:
    async with online(api) as collector:
        return [ref async for ref in collector.discover(SINCE)]


def withdrawn(refs: list[DocRef]) -> set[str]:
    return {ref.native_id for ref in refs if ref.kind is DocRefKind.WITHDRAWN}


def xml_path(identifier: str) -> str:
    return f"/officielepublicaties/stcrt/2026/{identifier}/1/xml/{identifier}.xml"


async def test_a_verwijderd_whose_xml_still_answers_200_is_not_withdrawn(
    online: "MakeCollector",
    day_api: "OpApi",
    kit: "type[Kit]",
    pin_today: Callable[[date], None],
) -> None:
    # A replacement caught half-way: the event file says Verwijderd, the text is back.
    day_api.files[VICTIM] = kit.fixture_raw("stcrt_rectification")
    with deltas() as counted:
        refs = await discover(online, day_api)
    assert withdrawn(refs) == {OTHER}
    assert VICTIM not in {ref.native_id for ref in refs}
    assert counted == {UNCONFIRMED: 1, CHECK_FAILED: 0}


async def test_a_text_still_served_unchanged_304_is_not_withdrawn(
    online: "MakeCollector",
    day_api: "OpApi",
    kit: "type[Kit]",
    pin_today: Callable[[date], None],
) -> None:
    day_api.files[VICTIM] = kit.fixture_raw("stcrt_rectification")
    day_api.etags[f"xml:{VICTIM}"] = '"v1"'
    async with online(day_api) as collector:
        # The first discovery stores the XML's validators; the second asks conditionally.
        first = [ref async for ref in collector.discover(SINCE)]
        with deltas() as counted:
            second = [ref async for ref in collector.discover(SINCE)]
    assert withdrawn(first) == withdrawn(second) == {OTHER}
    assert counted == {UNCONFIRMED: 1, CHECK_FAILED: 0}


@pytest.mark.parametrize("status", [404, 410])
async def test_a_verwijderd_whose_xml_answers_404_or_410_is_withdrawn(
    online: "MakeCollector", day_api: "OpApi", pin_today: Callable[[date], None], status: int
) -> None:
    day_api.file_status[VICTIM] = status
    day_api.file_status[OTHER] = status
    with deltas() as counted:
        refs = await discover(online, day_api)
    assert withdrawn(refs) == {VICTIM, OTHER}
    assert counted == {UNCONFIRMED: 0, CHECK_FAILED: 0}
    # Asked through the fetch layer, once per withdrawal, on the repository host.
    repository = day_api.paths("repository.officiele-overheidspublicaties.nl")
    assert sorted(p for p in repository if "/xml/" in p) == [xml_path(VICTIM), xml_path(OTHER)]


@pytest.mark.parametrize("status", [500, 503, 429])
async def test_a_verwijderd_that_cannot_be_checked_is_not_withdrawn(
    online: "MakeCollector", day_api: "OpApi", pin_today: Callable[[date], None], status: int
) -> None:
    day_api.file_status[VICTIM] = status
    with deltas() as counted:
        refs = await discover(online, day_api)
    assert withdrawn(refs) == {OTHER}
    assert counted == {UNCONFIRMED: 0, CHECK_FAILED: 1}


async def test_a_confirmed_withdrawal_says_how_it_was_confirmed(
    online: "MakeCollector", day_api: "OpApi", pin_today: Callable[[date], None]
) -> None:
    refs = {ref.native_id: ref for ref in await discover(online, day_api)}
    note = refs[VICTIM].note
    assert note is not None
    assert "Verwijderd" in note and "2026-12-11" in note
    assert "its XML answers 404" in note


@pytest.mark.parametrize(
    "error",
    [
        httpx2.ConnectError("connection refused"),
        httpx2.ReadTimeout("timed out"),
    ],
    ids=["connect-error", "timeout"],
)
async def test_a_verwijderd_whose_check_fails_on_the_network_is_not_withdrawn(
    online: "MakeCollector",
    day_api: "OpApi",
    pin_today: Callable[[date], None],
    error: httpx2.TransportError,
) -> None:
    # The fetch layer retries, then gives up with `error`: the question stays open.
    day_api.file_errors[VICTIM] = error
    with deltas() as counted:
        refs = await discover(online, day_api)
    assert withdrawn(refs) == {OTHER}
    assert VICTIM not in {ref.native_id for ref in refs}
    assert counted == {UNCONFIRMED: 0, CHECK_FAILED: 1}


async def test_a_verwijderd_whose_check_is_refused_403_is_not_withdrawn(
    online: "MakeCollector", day_api: "OpApi", pin_today: Callable[[date], None]
) -> None:
    # 403 is `blocked`: the document may well exist. The fetch layer then contacts the
    # host no more in this run, so the withdrawal checked next cannot be confirmed
    # either: it is counted, not withdrawn, and not asked for.
    day_api.file_status[OTHER] = 403  # discovery checks OTHER first
    with deltas() as counted:
        refs = await discover(online, day_api)
    assert withdrawn(refs) == set()
    assert counted == {UNCONFIRMED: 0, CHECK_FAILED: 2}
    repository = day_api.paths("repository.officiele-overheidspublicaties.nl")
    assert [p for p in repository if "/xml/" in p] == [xml_path(OTHER)]
