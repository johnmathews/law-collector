"""A `Verwijderd` is a withdrawal only once the publication's XML is really gone (W20).

The repository replaces a publication by removing its manifestations and adding them
again: `h-tk-20252026-57-6` in the recorded event file of 2026-12-14 was removed at
10:00:21 and added back at 10:00:23. A run that reads the event files between the two
events sees only the `Verwijderd`, and would tombstone a live work with a false
`withdrawn` event. So before it yields a withdrawal, discovery asks the fetch layer for
the publication's XML: 404 or 410 confirms it, and so does a redirect to the host root,
which is how the repository answers a removed or unknown file (2026-12-24, W45); a text
still served (200, or 304 to a conditional request) means a replacement in progress, and
anything else (a 5xx, a 429, a redirect elsewhere) leaves the question open. Neither of
those is withdrawn; each is counted in the shared skipped-items counter.

The recorded (trimmed) event file of 2026-12-11 removes the XML of two Staatscourant
notices, `stcrt-2026-29643` and `stcrt-2026-32012`; the mock serves neither by default
(404, as the source did on 2026-12-14). `file_redirects` gives the live repository's
answer of 2026-12-24 instead: 301 to the host root, which answers 204.
"""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING

import httpx2
import pytest
from prometheus_client import REGISTRY

from lawc.collectors.base import DocRef, DocRefKind
from lawc.fetch.errors import HostClosedError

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


async def test_a_verwijderd_whose_xml_redirects_to_the_host_root_is_withdrawn(
    online: "MakeCollector", day_api: "OpApi", pin_today: Callable[[date], None]
) -> None:
    # The live repository on 2026-12-24: a removed XML answers 301 to the host root, which
    # answers 204, exactly as an invented identifier does (W45). It never answers 404.
    day_api.file_redirects[VICTIM] = "/"
    day_api.file_redirects[OTHER] = "/"
    with deltas() as counted:
        refs = await discover(online, day_api)
    assert withdrawn(refs) == {VICTIM, OTHER}
    assert counted == {UNCONFIRMED: 0, CHECK_FAILED: 0}
    note = {ref.native_id: ref for ref in refs}[VICTIM].note
    assert note is not None
    assert "its XML redirects to the repository root, which answers 204" in note


async def test_a_verwijderd_whose_xml_redirects_elsewhere_is_not_withdrawn(
    online: "MakeCollector", day_api: "OpApi", pin_today: Callable[[date], None]
) -> None:
    # Only the host root means "no such file". A redirect to any other page, even an
    # empty one, leaves the question open.
    day_api.file_redirects[VICTIM] = "/officielepublicaties/"
    day_api.empty_paths.add("/officielepublicaties/")
    with deltas() as counted:
        refs = await discover(online, day_api)
    assert withdrawn(refs) == {OTHER}
    assert VICTIM not in {ref.native_id for ref in refs}
    assert counted == {UNCONFIRMED: 0, CHECK_FAILED: 1}


async def test_a_verwijderd_whose_xml_redirects_to_another_hosts_root_is_not_withdrawn(
    online: "MakeCollector", day_api: "OpApi", pin_today: Callable[[date], None]
) -> None:
    # The root must be the repository's own: SRU's host has a fetch policy too, and a
    # redirect there says nothing about the file.
    day_api.file_redirects[VICTIM] = "https://repository.overheid.nl/"
    with deltas() as counted:
        refs = await discover(online, day_api)
    assert withdrawn(refs) == {OTHER}
    assert counted == {UNCONFIRMED: 0, CHECK_FAILED: 1}


@pytest.mark.parametrize(
    ("root_status", "root_error"),
    [
        (503, None),
        (403, None),
        (200, None),
        (None, httpx2.ConnectError("connection refused")),
    ],
    ids=["503", "403", "200", "connect-error"],
)
async def test_a_redirect_to_a_root_that_does_not_answer_204_is_not_withdrawn(
    online: "MakeCollector",
    day_api: "OpApi",
    pin_today: Callable[[date], None],
    root_status: int | None,
    root_error: httpx2.TransportError | None,
) -> None:
    # Only the root's empty 204 means "no such file"; a root that fails, refuses or
    # serves a page leaves the question open (W45 review).
    day_api.file_redirects[VICTIM] = "/"
    if root_status is not None:
        day_api.root_status = root_status
    day_api.root_error = root_error
    with deltas() as counted:
        refs = await discover(online, day_api)
    assert withdrawn(refs) == {OTHER}  # OTHER is checked first, and answers 404
    assert counted == {UNCONFIRMED: 0, CHECK_FAILED: 1}


async def test_a_404_reached_through_a_redirect_to_another_host_is_not_withdrawn(
    online: "MakeCollector", day_api: "OpApi", pin_today: Callable[[date], None]
) -> None:
    day_api.file_redirects[VICTIM] = "https://repository.overheid.nl/elders"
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
    # 403 is `blocked`: the document may well exist. The host is closed then, so nothing asks
    # it for the withdrawal checked next: discovery breaks off, and the run with it (W61).
    day_api.file_status[OTHER] = 403  # discovery checks OTHER first
    refs: list[DocRef] = []
    with deltas() as counted:
        async with online(day_api) as collector:
            with pytest.raises(HostClosedError):
                async for ref in collector.discover(SINCE):
                    refs.append(ref)
    assert withdrawn(refs) == set()
    assert counted == {UNCONFIRMED: 0, CHECK_FAILED: 1}
    repository = day_api.paths("repository.officiele-overheidspublicaties.nl")
    assert [p for p in repository if "/xml/" in p] == [xml_path(OTHER)]
