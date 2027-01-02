"""End-to-end tests for Fetcher: httpx2.MockTransport in place of the network.

No test makes a live request. Each one scripts the source's answers in a handler and
asserts both the result and what was sent.
"""

import asyncio
import errno
import gzip
import hashlib
import io
import logging
import tempfile
import tracemalloc
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path
from typing import Any, NoReturn
from unittest.mock import AsyncMock

import httpx2
import pytest
from prometheus_client import CollectorRegistry

from lawc.blobstore import InMemoryBlobStore, StoredBlob, sha256_hex
from lawc.config import get_settings
from lawc.fetch import (
    ExpectedDigests,
    Fetcher,
    FetchMetrics,
    FetchOutcome,
    FetchResult,
    HashMismatchError,
    HostNotAllowedError,
    HostPolicy,
    ManualClock,
    PriorSnapshot,
    RetryPolicy,
    user_agent,
)
from lawc.fetch import fetcher as fetcher_module
from lawc.fetch.errors import HostClosedError, PauseTooLongError
from lawc.fetch.fetcher import verify_body
from lawc.fetch.pace import (
    RUN_PATIENCE,
    SHORT_PATIENCE,
    Answer,
    MemoryPace,
    Patience,
    Turn,
)
from lawc.fetch.result import Integrity, IntegrityMismatch

SRU = "zoekservice.overheid.nl"
CELLAR = "publications.europa.eu"
SRU_URL = f"https://{SRU}/sru/Search?query=dcterms.modified%3E%3D2026-12-12"
SRU_BODY = (
    b'<?xml version="1.0" encoding="UTF-8"?>'
    b'<sru:searchRetrieveResponse xmlns:sru="http://docs.oasis-open.org/ns/search-ws/sruResponse">'
    b"<sru:numberOfRecords>63</sru:numberOfRecords></sru:searchRetrieveResponse>"
)


def fast(accept: str = "application/xml", **kwargs: Any) -> HostPolicy:
    """A policy whose limits never make a test wait, unless the test is about waiting."""
    return HostPolicy(
        accept=accept, rate_per_second=1000.0, burst=1000, max_concurrency=10, **kwargs
    )


Handler = Callable[[httpx2.Request], Awaitable[httpx2.Response]]


class Harness:
    """A Fetcher wired to a scripted handler, an in-memory store and a manual clock."""

    def __init__(
        self,
        handler: Handler,
        policies: dict[str, HostPolicy] | None = None,
        *,
        jitter: float = 1.0,
        patience: Patience = SHORT_PATIENCE,
    ) -> None:
        self.calls: list[httpx2.Request] = []
        self.clock = ManualClock()
        self.store = InMemoryBlobStore()
        self.registry = CollectorRegistry()

        async def recording(request: httpx2.Request) -> httpx2.Response:
            self.calls.append(request)
            return await handler(request)

        self.pace = MemoryPace(self.clock, patience)
        self.fetcher = Fetcher(
            policies or {SRU: fast("application/xml")},
            self.store,
            transport=httpx2.MockTransport(recording),
            clock=self.clock,
            rng=lambda: jitter,
            metrics=FetchMetrics(self.registry),
            pace=self.pace,
        )

    def sample(self, name: str, **labels: str) -> float:
        return self.registry.get_sample_value(name, labels) or 0.0


def respond(status: int, body: bytes = b"", headers: dict[str, str] | None = None) -> Handler:
    async def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(status, content=body, headers=headers)

    return handler


def sequence(*responses: httpx2.Response | Exception) -> Handler:
    remaining = list(responses)

    async def handler(request: httpx2.Request) -> httpx2.Response:
        item = remaining.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    return handler


# --- success, headers and storage -----------------------------------------------------


async def test_ok_stores_the_body_and_reports_its_address() -> None:
    h = Harness(
        respond(
            200,
            SRU_BODY,
            {
                "content-type": "application/xml",
                "etag": '"v1"',
                "last-modified": "Fri, 11 Dec 2026 10:00:00 GMT",
            },
        )
    )
    async with h.fetcher:
        result = await h.fetcher.fetch(SRU_URL)
    digest = sha256_hex(SRU_BODY)
    assert result.outcome is FetchOutcome.OK
    assert result.ok
    assert result.status == 200
    assert result.blob == StoredBlob(
        sha256=digest, key=h.store.key_for(digest), size=len(SRU_BODY), created=True
    )
    assert result.body == SRU_BODY
    assert result.content_type == "application/xml"
    assert result.etag == '"v1"'
    assert result.last_modified == "Fri, 11 Dec 2026 10:00:00 GMT"
    assert result.attempts == 1
    assert result.url == result.final_url == SRU_URL
    assert result.fetched_at.tzinfo is UTC
    assert await h.store.get(digest) == SRU_BODY


async def test_the_final_responses_headers_come_through_lower_cased() -> None:
    """W32: a collector can read a header the fetch layer has no field for (CELLAR's
    `X-SQL-State` on a partial SPARQL answer). Headers never decide equality."""
    h = Harness(
        respond(
            200,
            SRU_BODY,
            {"Content-Type": "application/xml", "X-SQL-State": "S1TAT", "X-SQL-Message": "RC1"},
        )
    )
    async with h.fetcher:
        result = await h.fetcher.fetch(SRU_URL)
    assert result.headers["x-sql-state"] == "S1TAT"
    assert result.headers["x-sql-message"] == "RC1"
    assert result.headers["content-type"] == "application/xml"
    assert all(name == name.lower() for name in result.headers)
    assert replace(result, headers={}) == result
    assert (
        FetchResult(
            url=SRU_URL,
            final_url=SRU_URL,
            outcome=FetchOutcome.OK,
            status=200,
            reason="",
            attempts=1,
            fetched_at=result.fetched_at,
        ).headers
        == {}
    )


async def test_sends_the_honest_user_agent_and_the_hosts_accept_header() -> None:
    policy = fast("application/xml", default_headers={"Accept-Language": "nl"})
    h = Harness(respond(200, b"<x/>"), {SRU: policy})
    async with h.fetcher:
        await h.fetcher.fetch(SRU_URL)
    sent = h.calls[0].headers
    assert sent["user-agent"] == user_agent(get_settings())
    assert sent["user-agent"].startswith("Constanto/")
    assert sent["accept"] == "application/xml"
    assert sent["accept-language"] == "nl"


async def test_per_request_headers_override_accept_but_never_the_user_agent() -> None:
    h = Harness(respond(200, b"{}"))
    async with h.fetcher:
        await h.fetcher.fetch(SRU_URL, headers={"Accept": "application/json"})
        assert h.calls[0].headers["accept"] == "application/json"
        with pytest.raises(ValueError, match="User-Agent"):
            await h.fetcher.fetch(SRU_URL, headers={"user-agent": "Mozilla/5.0"})


# --- F13: the 406 with a valid body ---------------------------------------------------


async def test_406_with_a_valid_sru_body_is_not_success_and_is_not_stored() -> None:
    h = Harness(respond(406, SRU_BODY, {"content-type": "text/xml"}))
    async with h.fetcher:
        result = await h.fetcher.fetch(SRU_URL)
    assert result.outcome is FetchOutcome.ERROR
    assert not result.ok
    assert result.status == 406
    assert result.blob is None
    assert result.body == SRU_BODY  # kept for the incident bundle, not stored as a snapshot
    assert h.store.writes == 0
    assert len(h.calls) == 1  # a 406 is not retried


async def test_406_is_success_when_the_source_declares_it() -> None:
    policy = fast("application/xml", accept_statuses=frozenset({406}))
    h = Harness(respond(406, SRU_BODY, {"content-type": "text/xml"}), {SRU: policy})
    async with h.fetcher:
        result = await h.fetcher.fetch(SRU_URL)
    assert result.outcome is FetchOutcome.OK
    assert result.status == 406
    assert result.blob is not None
    assert h.store.writes == 1


# --- F1, F2: blocked ------------------------------------------------------------------


async def test_waf_202_is_blocked_not_retried_and_trips_the_host(
    caplog: pytest.LogCaptureFixture,
) -> None:
    policies = {CELLAR: fast("application/sparql-results+json")}
    h = Harness(respond(202, b"", {"x-amzn-waf-action": "challenge"}), policies)
    url = f"https://{CELLAR}/webapi/rdf/sparql"
    with caplog.at_level(logging.WARNING, logger="lawc.fetch"):
        async with h.fetcher:
            first = await h.fetcher.fetch(url)
            with pytest.raises(HostClosedError, match="challenge"):
                await h.fetcher.fetch(url)
    assert first.outcome is FetchOutcome.BLOCKED
    assert first.status == 202
    assert first.blob is None
    assert h.store.writes == 0
    # Never hammer a challenge: no retry, and later requests to the host are not sent.
    assert len(h.calls) == 1
    assert h.sample("lawc_fetch_results_total", host=CELLAR, outcome="blocked") == 2
    assert any(r.levelno == logging.WARNING and "blocked" in r.getMessage() for r in caplog.records)


async def test_even_geduld_page_with_status_200_is_blocked() -> None:
    page = b"<html><head><title>Even geduld - Wettenbank</title></head></html>"
    h = Harness(respond(200, page, {"content-type": "text/html"}))
    async with h.fetcher:
        result = await h.fetcher.fetch(SRU_URL)
    assert result.outcome is FetchOutcome.BLOCKED
    assert h.store.writes == 0


async def test_403_is_blocked_not_gone() -> None:
    h = Harness(respond(403, b"Forbidden"))
    async with h.fetcher:
        result = await h.fetcher.fetch(SRU_URL)
    assert result.outcome is FetchOutcome.BLOCKED


@pytest.mark.parametrize("status", [401, 402, 200])
async def test_a_login_is_asked_for_once_and_closes_the_host_without_being_a_bot_check(
    status: int,
) -> None:
    page = b'<html><body><input type="password"/></body></html>'
    h = Harness(respond(status, page, {"content-type": "text/html"}))
    heard: list[Answer] = []
    answered = h.pace.answered

    async def listen(host: str, policy: HostPolicy, turn: Turn, answer: Answer) -> None:
        heard.append(answer)
        await answered(host, policy, turn, answer)

    h.pace.answered = listen  # type: ignore[method-assign]
    async with h.fetcher:
        result = await h.fetcher.fetch(SRU_URL)
        with pytest.raises(HostClosedError):
            await h.fetcher.fetch(SRU_URL)
    assert result.outcome is FetchOutcome.BLOCKED
    assert len(h.calls) == 1
    assert h.store.writes == 0
    assert [answer.bot_check for answer in heard] == [False]


async def test_a_web_page_in_place_of_a_document_is_not_stored_nor_asked_for_twice() -> None:
    page = b"<html><head><title>Maintenance</title></head><body>Back soon.</body></html>"
    h = Harness(respond(200, page, {"content-type": "text/html"}))
    async with h.fetcher:
        result = await h.fetcher.fetch(SRU_URL)
        again = await h.fetcher.fetch(SRU_URL)  # the host stays open
    assert (result.outcome, again.outcome) == (FetchOutcome.ERROR, FetchOutcome.ERROR)
    assert "title 'Maintenance'" in result.reason
    assert result.attempts == 1
    assert h.store.writes == 0


async def test_the_accept_header_of_the_request_says_whether_html_was_asked_for() -> None:
    page = b"<html><body>As asked.</body></html>"
    h = Harness(respond(200, page, {"content-type": "text/html"}))
    async with h.fetcher:
        result = await h.fetcher.fetch(SRU_URL, headers={"Accept": "text/html"})
    assert result.outcome is FetchOutcome.OK


async def test_410_is_gone_and_404_is_not_found() -> None:
    h = Harness(sequence(httpx2.Response(410), httpx2.Response(404)))
    async with h.fetcher:
        assert (await h.fetcher.fetch(SRU_URL)).outcome is FetchOutcome.GONE
        assert (await h.fetcher.fetch(SRU_URL)).outcome is FetchOutcome.NOT_FOUND


# --- 204 No Content ---------------------------------------------------------------------


async def test_a_204_is_no_content_not_retried_and_stores_nothing() -> None:
    h = Harness(respond(204))
    async with h.fetcher:
        result = await h.fetcher.fetch(SRU_URL)
    assert result.outcome is FetchOutcome.NO_CONTENT
    assert not result.ok
    assert result.status == 204
    assert result.blob is None
    assert h.store.writes == 0
    assert len(h.calls) == 1  # not retried
    assert h.sample("lawc_fetch_results_total", host=SRU, outcome="no_content") == 1
    assert h.sample("lawc_fetch_results_total", host=SRU, outcome="error") == 0


async def test_a_redirect_to_an_empty_root_is_no_content_at_the_root() -> None:
    # BWB's repository: a day without an event file answers 301 to the root, which
    # answers 204 (lane a, 2026-12-14). The collector reads the root in final_url.
    repo = "repository.officiele-overheidspublicaties.nl"
    url = f"https://{repo}/bwb/_events/2026-12-12.xml"
    h = Harness(
        sequence(
            httpx2.Response(301, headers={"location": f"https://{repo}/"}),
            httpx2.Response(204),
        ),
        {repo: fast("application/xml")},
    )
    async with h.fetcher:
        result = await h.fetcher.fetch(url)
    assert result.outcome is FetchOutcome.NO_CONTENT
    assert result.final_url == f"https://{repo}/"
    assert h.store.writes == 0


# --- conditional GET ------------------------------------------------------------------


async def test_304_reuses_the_stored_blob_without_refetching() -> None:
    old = b"<toestand versie='1'/>"
    lm = "Thu, 10 Dec 2026 08:00:00 GMT"
    h = Harness(respond(304, b"", {"etag": '"v1"'}))
    stored = await h.store.put(old)
    async with h.fetcher:
        result = await h.fetcher.fetch(
            SRU_URL, prior=PriorSnapshot(sha256=stored.sha256, etag='"v1"', last_modified=lm)
        )
    sent = h.calls[0].headers
    assert sent["if-none-match"] == '"v1"'
    assert sent["if-modified-since"] == lm
    assert result.outcome is FetchOutcome.NOT_MODIFIED
    assert result.ok
    assert result.blob == StoredBlob(
        sha256=stored.sha256, key=stored.key, size=len(old), created=False
    )
    assert result.body is None
    assert result.etag == '"v1"'
    assert result.last_modified == lm  # kept from the prior when the 304 does not repeat it
    assert h.store.writes == 1  # only the seed


async def test_validators_are_not_sent_when_the_prior_blob_is_missing() -> None:
    h = Harness(respond(200, b"<new/>"))
    async with h.fetcher:
        result = await h.fetcher.fetch(
            SRU_URL, prior=PriorSnapshot(sha256=sha256_hex(b"lost"), etag='"v1"')
        )
    assert "if-none-match" not in h.calls[0].headers
    assert result.outcome is FetchOutcome.OK
    assert result.blob is not None


async def test_a_304_to_an_unconditional_request_is_an_error() -> None:
    h = Harness(respond(304))
    async with h.fetcher:
        result = await h.fetcher.fetch(SRU_URL)
    assert result.outcome is FetchOutcome.ERROR


async def test_a_changed_document_under_validators_is_stored_as_new() -> None:
    h = Harness(respond(200, b"<v2/>", {"etag": '"v2"'}))
    stored = await h.store.put(b"<v1/>")
    async with h.fetcher:
        result = await h.fetcher.fetch(
            SRU_URL, prior=PriorSnapshot(sha256=stored.sha256, etag='"v1"')
        )
    assert result.outcome is FetchOutcome.OK
    assert result.blob is not None
    assert result.blob.sha256 == sha256_hex(b"<v2/>")
    assert result.etag == '"v2"'


# --- declared hashes ------------------------------------------------------------------


async def test_a_matching_sha512_is_verified_and_reported() -> None:
    body = b"<toestand/>"
    sha512 = hashlib.sha512(body).hexdigest()
    h = Harness(respond(200, body))
    async with h.fetcher:
        result = await h.fetcher.fetch(SRU_URL, expected=ExpectedDigests(sha512=sha512.upper()))
    assert result.outcome is FetchOutcome.OK
    assert result.sha512 == sha512


async def test_a_sha512_mismatch_raises_and_stores_nothing() -> None:
    h = Harness(respond(200, b"<toestand/>"))
    wrong = hashlib.sha512(b"something else").hexdigest()
    async with h.fetcher:
        with pytest.raises(HashMismatchError) as caught:
            await h.fetcher.fetch(SRU_URL, expected=ExpectedDigests(sha512=wrong))
    assert caught.value.algorithm == "sha512"
    assert caught.value.expected == wrong
    assert caught.value.actual == hashlib.sha512(b"<toestand/>").hexdigest()
    assert caught.value.url == SRU_URL
    assert h.store.writes == 0


async def test_a_sha256_mismatch_raises() -> None:
    h = Harness(respond(200, b"<toestand/>"))
    async with h.fetcher:
        with pytest.raises(HashMismatchError, match="sha256"):
            await h.fetcher.fetch(SRU_URL, expected=ExpectedDigests(sha256=sha256_hex(b"other")))
    assert h.store.writes == 0


async def test_without_a_declared_sha512_none_is_computed() -> None:
    h = Harness(respond(200, b"<x/>"))
    async with h.fetcher:
        result = await h.fetcher.fetch(SRU_URL)
    assert result.sha512 is None


def test_expected_digests_reject_malformed_hex() -> None:
    with pytest.raises(ValueError, match="sha512"):
        ExpectedDigests(sha512="abc")
    with pytest.raises(ValueError, match="sha256"):
        ExpectedDigests(sha256="z" * 64)


def test_expected_digests_reject_a_negative_size() -> None:
    with pytest.raises(ValueError, match="size"):
        ExpectedDigests(sha512=hashlib.sha512(b"x").hexdigest(), size=-1)


# --- stale declarations (W34): a declared size and hash that both disagree ------------


async def test_a_matching_hash_and_size_is_verified() -> None:
    body = b"<toestand/>"
    expected = ExpectedDigests(sha512=hashlib.sha512(body).hexdigest(), size=len(body))
    h = Harness(respond(200, body))
    async with h.fetcher:
        result = await h.fetcher.fetch(SRU_URL, expected=expected)
    assert result.outcome is FetchOutcome.OK
    assert result.integrity is Integrity.VERIFIED
    assert result.mismatch is None
    assert result.sha512 == expected.sha512


async def test_a_stale_declaration_is_accepted_as_unverified() -> None:
    # The repository re-rendered the file; its manifest keeps the old size and hash.
    body = b"<toestand>re-rendered, and much longer than it was</toestand>"
    declared = hashlib.sha512(b"<toestand/>").hexdigest()
    h = Harness(respond(200, body, {"last-modified": "Wed, 18 Oct 2017 16:02:10 GMT"}))
    async with h.fetcher:
        result = await h.fetcher.fetch(
            SRU_URL, expected=ExpectedDigests(sha512=declared, size=len(b"<toestand/>"))
        )
    assert result.outcome is FetchOutcome.OK
    assert result.integrity is Integrity.UNVERIFIED
    assert result.mismatch == IntegrityMismatch(
        algorithm="sha512",
        declared_hash=declared,
        served_hash=hashlib.sha512(body).hexdigest(),
        declared_size=len(b"<toestand/>"),
        served_size=len(body),
    )
    assert result.sha512 == hashlib.sha512(body).hexdigest()
    assert result.blob is not None and await h.store.get(result.blob.sha256) == body


async def test_the_same_size_with_another_hash_still_raises() -> None:
    body = b"<toestand/>"
    other = b"<toestanD/>"  # same length, different bytes: not a stale manifest
    h = Harness(respond(200, body))
    async with h.fetcher:
        with pytest.raises(HashMismatchError):
            await h.fetcher.fetch(
                SRU_URL,
                expected=ExpectedDigests(sha512=hashlib.sha512(other).hexdigest(), size=len(body)),
            )
    assert h.store.writes == 0


async def test_without_a_declared_size_a_mismatch_raises_as_before() -> None:
    h = Harness(respond(200, b"<toestand>much longer</toestand>"))
    async with h.fetcher:
        with pytest.raises(HashMismatchError):
            await h.fetcher.fetch(
                SRU_URL, expected=ExpectedDigests(sha512=hashlib.sha512(b"<x/>").hexdigest())
            )
    assert h.store.writes == 0


async def test_a_stale_sha256_declaration_is_unverified_too() -> None:
    body = b"<toestand>longer</toestand>"
    h = Harness(respond(200, body))
    async with h.fetcher:
        result = await h.fetcher.fetch(
            SRU_URL, expected=ExpectedDigests(sha256=sha256_hex(b"<x/>"), size=4)
        )
    assert result.integrity is Integrity.UNVERIFIED
    assert result.mismatch is not None and result.mismatch.algorithm == "sha256"
    assert result.sha512 is None


async def test_without_a_declared_hash_integrity_is_none() -> None:
    h = Harness(respond(200, b"<x/>"))
    async with h.fetcher:
        plain = await h.fetcher.fetch(SRU_URL)
        size_only = await h.fetcher.fetch(SRU_URL, expected=ExpectedDigests(size=99))
    assert plain.integrity is Integrity.NONE
    assert size_only.integrity is Integrity.NONE
    assert plain.mismatch is None and size_only.mismatch is None


async def test_a_failed_fetch_has_no_integrity() -> None:
    h = Harness(respond(404, b"gone"))
    async with h.fetcher:
        result = await h.fetcher.fetch(
            SRU_URL, expected=ExpectedDigests(sha512=hashlib.sha512(b"x").hexdigest(), size=1)
        )
    assert result.outcome is FetchOutcome.NOT_FOUND
    assert result.integrity is Integrity.NONE


def test_verify_body_applies_the_same_rule_to_stored_bytes() -> None:
    body = b"<toestand>stored</toestand>"
    digest = hashlib.sha512(body).hexdigest()
    assert verify_body(SRU_URL, body, None).integrity is Integrity.NONE
    assert verify_body(SRU_URL, body, ExpectedDigests(sha512=digest)).integrity is (
        Integrity.VERIFIED
    )
    stale = verify_body(SRU_URL, body, ExpectedDigests(sha512="0" * 128, size=3))
    assert stale.integrity is Integrity.UNVERIFIED
    with pytest.raises(HashMismatchError):
        verify_body(SRU_URL, body, ExpectedDigests(sha512="0" * 128, size=len(body)))


# --- retries --------------------------------------------------------------------------


async def test_retries_server_errors_with_jittered_exponential_backoff() -> None:
    h = Harness(
        sequence(httpx2.Response(503), httpx2.Response(502), httpx2.Response(200, content=b"<x/>")),
        jitter=0.25,
    )
    async with h.fetcher:
        result = await h.fetcher.fetch(SRU_URL)
    assert result.outcome is FetchOutcome.OK
    assert result.attempts == 3
    # Full jitter: rng() * min(max_delay, base * 2**(n-1)), base 1 s.
    assert h.clock.sleeps == [0.25, 0.5]


PARTIAL = {"X-SQL-State": "S1TAT", "X-SQL-Message": "interrupted by result timeout"}


async def test_an_answer_marked_incomplete_is_retried_like_a_server_error() -> None:
    """W32: a 200 carrying a header the caller names in `incomplete_if` (CELLAR's
    `X-SQL-State` on a cut SPARQL answer) is an `error`, retried under the host's retry
    policy; a later whole answer is `ok`, one result, stored once."""
    h = Harness(
        sequence(
            httpx2.Response(200, content=b"cut", headers=PARTIAL),
            httpx2.Response(200, content=SRU_BODY),
        ),
        jitter=0.5,
    )
    async with h.fetcher:
        result = await h.fetcher.fetch(SRU_URL, incomplete_if=("x-sql-state",))
    assert result.outcome is FetchOutcome.OK
    assert result.attempts == 2
    assert result.body == SRU_BODY
    assert h.clock.sleeps == [0.5]
    assert await h.store.head(sha256_hex(b"cut")) is None


async def test_an_answer_incomplete_on_every_try_is_an_error_naming_the_header() -> None:
    h = Harness(respond(200, b"cut", PARTIAL), jitter=1.0)
    async with h.fetcher:
        result = await h.fetcher.fetch(SRU_URL, incomplete_if=("X-SQL-State",))
    assert result.outcome is FetchOutcome.ERROR
    assert result.attempts == 3
    assert result.status == 200
    assert "x-sql-state: S1TAT" in result.reason
    assert result.headers["x-sql-message"] == "interrupted by result timeout"
    assert result.blob is None
    assert await h.store.head(sha256_hex(b"cut")) is None
    assert h.sample("lawc_fetch_results_total", host=SRU, outcome="error") == 1


async def test_without_incomplete_if_the_header_means_nothing() -> None:
    h = Harness(respond(200, SRU_BODY, PARTIAL))
    async with h.fetcher:
        result = await h.fetcher.fetch(SRU_URL)
    assert result.outcome is FetchOutcome.OK
    assert result.attempts == 1


async def test_backoff_is_capped_at_the_maximum_delay() -> None:
    policy = fast(
        "*/*", retry=RetryPolicy(max_attempts=4, base_delay_seconds=10, max_delay_seconds=15)
    )
    h = Harness(respond(500), {SRU: policy})
    async with h.fetcher:
        result = await h.fetcher.fetch(SRU_URL)
    assert result.outcome is FetchOutcome.ERROR
    assert result.attempts == 4
    assert h.clock.sleeps == [10.0, 15.0, 15.0]


async def test_retry_after_seconds_is_honoured() -> None:
    h = Harness(
        sequence(
            httpx2.Response(429, headers={"retry-after": "7"}),
            httpx2.Response(200, content=b"<x/>"),
        )
    )
    async with h.fetcher:
        result = await h.fetcher.fetch(SRU_URL)
    assert result.outcome is FetchOutcome.OK
    assert h.clock.sleeps == [7.0]


async def test_a_retry_after_beyond_the_maximum_delay_stops_retrying() -> None:
    h = Harness(respond(429, b"", {"retry-after": "3600"}))
    async with h.fetcher:
        result = await h.fetcher.fetch(SRU_URL)
    assert result.outcome is FetchOutcome.THROTTLED
    assert result.attempts == 1
    assert "Retry-After" in result.reason
    assert h.clock.sleeps == []


async def test_a_server_error_with_a_retry_after_beyond_the_maximum_is_throttled_too() -> None:
    """W49: the EU answered 503 with `Retry-After: 1800` on 2026-12-26. A server that says
    when to come back is throttling, whatever retryable status it uses."""
    h = Harness(respond(503, b"", {"retry-after": "1800"}))
    async with h.fetcher:
        result = await h.fetcher.fetch(SRU_URL)
    assert result.outcome is FetchOutcome.THROTTLED
    assert (result.status, result.attempts) == (503, 1)
    assert "Retry-After 1800s" in result.reason
    assert h.clock.sleeps == []


# --- long waits (W49) -----------------------------------------------------------------


def unavailable(seconds: int, status: int = 503) -> httpx2.Response:
    return httpx2.Response(status, headers={"retry-after": str(seconds)})


@pytest.mark.parametrize("status", [429, 503])
async def test_a_long_retry_after_is_waited_out_and_the_request_sent_again(
    status: int, caplog: pytest.LogCaptureFixture
) -> None:
    h = Harness(
        sequence(unavailable(1800, status), httpx2.Response(200, content=SRU_BODY)),
        patience=RUN_PATIENCE,
    )
    with caplog.at_level("WARNING", logger="lawc.fetch"):
        async with h.fetcher:
            result = await h.fetcher.fetch(SRU_URL)
    assert result.outcome is FetchOutcome.OK
    assert result.attempts == 2
    assert h.clock.sleeps == [1800.0]
    # A silent run must say why it is silent, for how long, and what is left.
    (record,) = caplog.records
    assert f"waiting 1800s, as {SRU} asks" in record.getMessage()
    assert "9000s left" in record.getMessage()


async def test_a_long_retry_after_given_as_a_date_is_waited_out() -> None:
    later = format_datetime(datetime.now(UTC) + timedelta(seconds=1800), usegmt=True)
    h = Harness(
        sequence(
            httpx2.Response(503, headers={"retry-after": later}),
            httpx2.Response(200, content=SRU_BODY),
        ),
        patience=RUN_PATIENCE,
    )
    async with h.fetcher:
        result = await h.fetcher.fetch(SRU_URL)
    assert result.outcome is FetchOutcome.OK
    (slept,) = h.clock.sleeps
    assert 1790 < slept <= 1800


async def test_a_retry_after_beyond_the_longest_wait_is_not_retried() -> None:
    h = Harness(respond(503, b"", {"retry-after": "3601"}), patience=RUN_PATIENCE)
    async with h.fetcher:
        result = await h.fetcher.fetch(SRU_URL)
    assert result.outcome is FetchOutcome.THROTTLED
    assert "Retry-After 3601s exceeds the 3600s" in result.reason
    assert len(h.calls) == 1
    assert h.clock.sleeps == []


async def test_a_host_that_keeps_asking_for_long_waits_stops_the_caller() -> None:
    """Without a total, every document of a host that keeps answering 503 would cost two
    long waits. When it is used up nothing more is asked: the pause holds for every page."""
    h = Harness(respond(503, b"", {"retry-after": "3600"}), patience=RUN_PATIENCE)
    async with h.fetcher:
        first = await h.fetcher.fetch(f"{SRU_URL}&page=1")
        second = await h.fetcher.fetch(f"{SRU_URL}&page=2")
        with pytest.raises(PauseTooLongError, match="0s left of 10800s"):
            await h.fetcher.fetch(f"{SRU_URL}&page=3")
    assert sum(h.clock.sleeps) == 10800.0
    assert (first.outcome, first.attempts) == (FetchOutcome.ERROR, 3)  # its tries are spent
    assert (second.outcome, second.attempts) == (FetchOutcome.THROTTLED, 1)
    assert len(h.calls) == 4
    assert h.sample("lawc_fetch_results_total", host=SRU, outcome="throttled") == 2


async def test_by_default_nobody_waits_longer_than_a_minute() -> None:
    """The repair agent and the interactive commands use the same policies as a run, and
    must not sit silent for an hour."""
    h = Harness(respond(503, b"", {"retry-after": "1800"}))
    async with h.fetcher:
        result = await h.fetcher.fetch(SRU_URL)
        with pytest.raises(PauseTooLongError, match="1800s exceeds the 60s"):
            await h.fetcher.fetch(SRU_URL)
    assert result.outcome is FetchOutcome.THROTTLED
    assert len(h.calls) == 1
    assert h.clock.sleeps == []


@pytest.mark.parametrize("value", ["9" * 400, "99999999999"])
async def test_a_retry_after_of_years_counts_as_a_week(value: str) -> None:
    h = Harness(respond(503, b"", {"retry-after": value}))
    async with h.fetcher:
        result = await h.fetcher.fetch(SRU_URL)
    assert result.outcome is FetchOutcome.THROTTLED
    assert "Retry-After 604800s" in result.reason


@pytest.mark.parametrize("value", ["²", "-5", "1.5", "Sat, 99 Dec 2026 10:00:00 GMT"])
async def test_a_retry_after_that_says_nothing_falls_back_to_backoff(value: str) -> None:
    headers = [(b"retry-after", value.encode("latin-1"))]
    h = Harness(sequence(httpx2.Response(503, headers=headers), httpx2.Response(200)))
    async with h.fetcher:
        await h.fetcher.fetch(SRU_URL)
    assert h.clock.sleeps == [1.0]


@pytest.mark.parametrize("zone", ["GMT", "-0000"])
async def test_a_retry_after_in_the_past_is_no_wait(zone: str) -> None:
    value = f"Mon, 01 Jan 2024 10:00:00 {zone}"
    h = Harness(
        sequence(httpx2.Response(503, headers={"retry-after": value}), httpx2.Response(200))
    )
    async with h.fetcher:
        result = await h.fetcher.fetch(SRU_URL)
    assert result.outcome is FetchOutcome.OK
    assert sum(h.clock.sleeps) == 0


@pytest.mark.parametrize(
    ("status", "headers"),
    [
        (403, {}),
        (202, {"x-amzn-waf-action": "challenge"}),
        (429, {"x-amzn-waf-action": "challenge"}),
        (503, {"x-amzn-waf-action": "challenge"}),
        (503, {"cf-mitigated": "challenge"}),
    ],
)
async def test_a_blocked_answer_is_never_waited_out(status: int, headers: dict[str, str]) -> None:
    h = Harness(respond(status, b"", {**headers, "retry-after": "1800"}), patience=RUN_PATIENCE)
    async with h.fetcher:
        first = await h.fetcher.fetch(SRU_URL)
        with pytest.raises(HostClosedError):
            await h.fetcher.fetch(f"{SRU_URL}&page=2")
    assert first.outcome is FetchOutcome.BLOCKED
    assert len(h.calls) == 1  # and the host is not asked again in this run
    assert h.clock.sleeps == []


async def test_an_unparseable_retry_after_falls_back_to_backoff() -> None:
    h = Harness(
        sequence(
            httpx2.Response(503, headers={"retry-after": "soon"}),
            httpx2.Response(200, content=b"<x/>"),
        )
    )
    async with h.fetcher:
        await h.fetcher.fetch(SRU_URL)
    assert h.clock.sleeps == [1.0]


async def test_network_errors_are_retried_then_reported_as_error() -> None:
    h = Harness(sequence(*(httpx2.ConnectError("refused") for _ in range(3))))
    async with h.fetcher:
        result = await h.fetcher.fetch(SRU_URL)
    assert result.outcome is FetchOutcome.ERROR
    assert result.status is None
    assert result.attempts == 3
    assert "ConnectError" in result.reason
    assert h.sample("lawc_fetch_requests_total", host=SRU, status_class="network") == 3


async def test_a_timeout_then_success_is_ok() -> None:
    h = Harness(sequence(httpx2.ReadTimeout("slow"), httpx2.Response(200, content=b"<x/>")))
    async with h.fetcher:
        result = await h.fetcher.fetch(SRU_URL)
    assert result.outcome is FetchOutcome.OK
    assert result.attempts == 2


# --- the acceptance criterion: rate limit under concurrency ---------------------------


async def test_rate_limit_holds_under_concurrent_fetches() -> None:
    policy = HostPolicy(accept="application/xml", rate_per_second=2.0, burst=1, max_concurrency=4)
    seen: list[float] = []
    h: Harness

    async def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(h.clock.monotonic())
        await asyncio.sleep(0)
        return httpx2.Response(200, content=request.url.query)

    h = Harness(handler, {SRU: policy})
    async with h.fetcher:
        results = await asyncio.gather(*(h.fetcher.fetch(f"{SRU_URL}&page={i}") for i in range(10)))
    assert all(r.outcome is FetchOutcome.OK for r in results)
    assert seen == [i * 0.5 for i in range(10)]


async def test_hosts_are_limited_independently() -> None:
    slow = HostPolicy(accept="*/*", rate_per_second=0.1, burst=1)
    quick = fast("*/*")
    h = Harness(respond(200, b"<x/>"), {SRU: slow, CELLAR: quick})
    async with h.fetcher:
        await h.fetcher.fetch(SRU_URL)
        for _ in range(5):
            await h.fetcher.fetch(f"https://{CELLAR}/resource/x")
    assert h.clock.sleeps == []


# --- hosts and redirects --------------------------------------------------------------


async def test_a_host_without_a_policy_is_refused_before_any_request() -> None:
    h = Harness(respond(200))
    async with h.fetcher:
        with pytest.raises(HostNotAllowedError, match=r"eur-lex\.europa\.eu"):
            await h.fetcher.fetch("https://eur-lex.europa.eu/robots.txt")
    assert h.calls == []


async def test_host_matching_ignores_case() -> None:
    h = Harness(respond(200, b"<x/>"))
    async with h.fetcher:
        result = await h.fetcher.fetch("https://ZoekService.Overheid.NL/sru/Search")
    assert result.ok


@pytest.mark.parametrize("url", ["ftp://zoekservice.overheid.nl/x", "zoekservice.overheid.nl/x"])
async def test_only_http_urls_are_fetched(url: str) -> None:
    h = Harness(respond(200))
    async with h.fetcher:
        with pytest.raises(ValueError, match="http"):
            await h.fetcher.fetch(url)


async def test_redirects_within_allowed_hosts_are_followed() -> None:
    # CELLAR content negotiation answers 303 See Other to the manifestation.
    policies = {CELLAR: fast("application/xml;notice=object")}
    target = f"https://{CELLAR}/resource/cellar/abc.0006.02/DOC_1"
    h = Harness(
        sequence(
            httpx2.Response(303, headers={"location": "/resource/cellar/abc.0006.02/DOC_1"}),
            httpx2.Response(200, content=b"<formex/>"),
        ),
        policies,
    )
    async with h.fetcher:
        result = await h.fetcher.fetch(f"https://{CELLAR}/resource/cellar/abc")
    assert result.outcome is FetchOutcome.OK
    assert result.final_url == target
    assert [str(c.url) for c in h.calls][1] == target
    assert h.calls[1].headers["accept"] == "application/xml;notice=object"


async def test_a_redirect_to_a_host_without_a_policy_is_not_followed() -> None:
    h = Harness(respond(302, b"", {"location": "https://eur-lex.europa.eu/legal-content/x"}))
    async with h.fetcher:
        result = await h.fetcher.fetch(SRU_URL)
    assert result.outcome is FetchOutcome.ERROR
    assert "eur-lex.europa.eu" in result.reason
    assert len(h.calls) == 1


async def test_a_redirect_to_an_address_with_a_password_is_not_followed() -> None:
    """It would go out as an Authorization header, and into our tables."""
    h = Harness(respond(302, b"", {"location": "https://jan:geheim@zoekservice.overheid.nl/x"}))
    async with h.fetcher:
        result = await h.fetcher.fetch(SRU_URL)
    assert result.outcome is FetchOutcome.ERROR
    assert "password" in result.reason
    assert "geheim" not in result.reason and "jan" not in result.reason
    assert len(h.calls) == 1


@pytest.mark.parametrize(
    ("asked", "location", "followed"),
    [
        ("https://portal.example.org/a", "https://portal.example.org:8443/b", False),
        ("https://portal.example.org/a", "http://portal.example.org:8080/b", False),
        ("https://portal.example.org/a", "https://other.example.org:8443/b", False),
        ("https://portal.example.org:8443/a", "https://other.example.org:8443/b", False),
        ("https://portal.example.org/a", "https://portal.example.org:443/b", True),
        # The EU's portal sends every document on to http, on its own host.
        ("https://portal.example.org/a", "http://portal.example.org/b", True),
        ("https://portal.example.org/a", "http://portal.example.org:80/b", True),
        ("http://portal.example.org:8080/a", "/b", True),
        ("https://portal.example.org/a", "https://other.example.org/b", True),
    ],
)
async def test_a_redirect_to_another_port_is_not_followed(
    asked: str, location: str, *, followed: bool
) -> None:
    """Behind it is another server than the one that the source names."""
    policies = dict.fromkeys(("portal.example.org", "other.example.org"), fast("application/json"))
    moved = httpx2.Response(302, headers={"location": location})
    h = Harness(sequence(moved, httpx2.Response(200, content=b"{}")), policies)
    async with h.fetcher:
        result = await h.fetcher.fetch(asked)
    assert result.outcome is (FetchOutcome.OK if followed else FetchOutcome.ERROR)
    assert ("another port" in result.reason) is not followed
    assert len(h.calls) == (2 if followed else 1)


ONLY = {"portal.example.org": fast("application/json", only_paths=("/api/list", "/api/content/"))}


@pytest.mark.parametrize(
    "path",
    [
        "/search/all",
        "/api/content",
        "/api/lists",
        "/api/list/more",
        "/API/content/a",
        "/api/content/../../search/all",
        "/api/content/%2e%2e/%2E%2E/search/all",
        "/api/content/%252e%252e/search",
        "/api/content/a%2f..%2f..%2fsearch",
        "/api/content/a%5C..%5C..%5Csearch",
        "/api/content/a\\..\\search",
        "/api/content/%2e/a",
        "//api/content/a",
        "?a=/api/content/a",
    ],
)
async def test_a_host_with_only_some_paths_is_asked_for_no_other(path: str) -> None:
    site = "https://portal.example.org"
    h = Harness(respond(302, b"", {"location": site + path}), ONLY)
    async with h.fetcher:
        with pytest.raises(ValueError, match="only_paths"):
            await h.fetcher.fetch(site + path)
        assert h.calls == []
        result = await h.fetcher.fetch(f"{site}/api/list?start=0")
    assert result.outcome is FetchOutcome.ERROR
    assert "only_paths" in result.reason
    assert len(h.calls) == 1


async def test_a_host_with_only_some_paths_is_asked_for_those() -> None:
    site = "https://portal.example.org"
    moved = httpx2.Response(301, headers={"location": "/api/content/new%20name/..a?x=../b"})
    h = Harness(sequence(moved, httpx2.Response(200, content=b"{}")), ONLY)
    async with h.fetcher:
        result = await h.fetcher.fetch(f"{site}/api/content/old")
    assert result.outcome is FetchOutcome.OK
    assert len(h.calls) == 2


async def test_a_redirect_without_location_is_an_error() -> None:
    h = Harness(respond(301))
    async with h.fetcher:
        result = await h.fetcher.fetch(SRU_URL)
    assert result.outcome is FetchOutcome.ERROR
    assert "Location" in result.reason


async def test_a_redirect_loop_stops() -> None:
    h = Harness(respond(302, b"", {"location": SRU_URL}))
    async with h.fetcher:
        result = await h.fetcher.fetch(SRU_URL)
    assert result.outcome is FetchOutcome.ERROR
    assert "redirects" in result.reason
    assert len(h.calls) == 6  # the first request and five redirects


# --- limits and metrics ---------------------------------------------------------------


async def test_a_body_over_the_limit_is_an_error_and_is_not_stored() -> None:
    policy = fast("*/*", max_body_bytes=10)
    h = Harness(respond(200, b"x" * 11), {SRU: policy})
    async with h.fetcher:
        result = await h.fetcher.fetch(SRU_URL)
    assert result.outcome is FetchOutcome.ERROR
    assert "10 bytes" in result.reason
    assert result.body is None
    assert h.store.writes == 0


async def test_a_body_over_the_limit_is_not_asked_for_again_whatever_its_status() -> None:
    """A 503 is tried again, but not one that is too large: that is so each time."""
    h = Harness(respond(503, b"x" * 11), {SRU: fast("*/*", max_body_bytes=10)})
    async with h.fetcher:
        result = await h.fetcher.fetch(SRU_URL)
    assert (len(h.calls), result.attempts) == (1, 1)
    assert "10 bytes" in result.reason


async def test_metrics_per_host_status_class_and_outcome() -> None:
    h = Harness(
        sequence(httpx2.Response(503), httpx2.Response(200, content=b"<x/>"), httpx2.Response(404))
    )
    async with h.fetcher:
        await h.fetcher.fetch(SRU_URL)
        await h.fetcher.fetch(SRU_URL)
    assert h.sample("lawc_fetch_requests_total", host=SRU, status_class="5xx") == 1
    assert h.sample("lawc_fetch_requests_total", host=SRU, status_class="2xx") == 1
    assert h.sample("lawc_fetch_requests_total", host=SRU, status_class="4xx") == 1
    assert h.sample("lawc_fetch_request_duration_seconds_count", host=SRU, status_class="2xx") == 1
    assert h.sample("lawc_fetch_results_total", host=SRU, outcome="ok") == 1
    assert h.sample("lawc_fetch_results_total", host=SRU, outcome="not_found") == 1


async def test_the_default_fetcher_uses_the_process_registry_and_a_real_transport() -> None:
    fetcher = Fetcher({SRU: HostPolicy(accept="*/*")}, InMemoryBlobStore())
    await fetcher.aclose()


async def test_a_prior_with_only_last_modified_sends_only_if_modified_since() -> None:
    h = Harness(respond(304))
    stored = await h.store.put(b"<v1/>")
    lm = "Thu, 10 Dec 2026 08:00:00 GMT"
    async with h.fetcher:
        result = await h.fetcher.fetch(
            SRU_URL, prior=PriorSnapshot(sha256=stored.sha256, last_modified=lm)
        )
    assert "if-none-match" not in h.calls[0].headers
    assert h.calls[0].headers["if-modified-since"] == lm
    assert result.outcome is FetchOutcome.NOT_MODIFIED
    assert result.etag is None


async def test_a_matching_sha256_alone_passes_without_computing_sha512() -> None:
    h = Harness(respond(200, b"<x/>"))
    async with h.fetcher:
        result = await h.fetcher.fetch(
            SRU_URL, expected=ExpectedDigests(sha256=sha256_hex(b"<x/>"))
        )
    assert result.outcome is FetchOutcome.OK
    assert result.sha512 is None


def test_default_metrics_are_created_once() -> None:
    from lawc.fetch.metrics import default_metrics

    assert default_metrics() is default_metrics()


@pytest.mark.parametrize("status", [429, 503])
async def test_a_challenge_with_a_retryable_status_is_still_not_retried(status: int) -> None:
    h = Harness(respond(status, b"", {"x-amzn-waf-action": "challenge", "retry-after": "1"}))
    async with h.fetcher:
        result = await h.fetcher.fetch(SRU_URL)
    assert result.outcome is FetchOutcome.BLOCKED
    assert len(h.calls) == 1
    assert h.clock.sleeps == []


# --- large bodies (W63) ---------------------------------------------------------------

MIB = 1024 * 1024
SMALL_PEAK = 6 * MIB  # the spool of these tests (1 MiB), a chunk, and the test's own noise


class Stream:
    """A body made while it is read. `sent` counts the chunks the Fetcher asked for."""

    def __init__(self, chunks: int, chunk: bytes = b"x" * (MIB // 4)) -> None:
        self.chunks = chunks
        self.chunk = chunk
        self.sent = 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for _ in range(self.chunks):
            self.sent += 1
            yield self.chunk


@pytest.fixture
def spools(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[Any]:
    """Bodies over 1 MiB go to a file in `tmp_path`; the list holds every spool made."""
    made: list[Any] = []
    real = tempfile.SpooledTemporaryFile

    def recording(*args: Any, **kwargs: Any) -> Any:
        made.append(real(*args, **kwargs))
        return made[-1]

    monkeypatch.setattr(fetcher_module, "SPOOL_BYTES", MIB)
    monkeypatch.setattr(tempfile, "SpooledTemporaryFile", recording)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    return made


async def peak_of(work: Awaitable[FetchResult]) -> tuple[FetchResult, int]:
    """The result, and the most memory Python held above the start while making it."""
    tracemalloc.start()
    try:
        before, _ = tracemalloc.get_traced_memory()
        tracemalloc.reset_peak()
        result = await work
        return result, tracemalloc.get_traced_memory()[1] - before
    finally:
        tracemalloc.stop()


async def test_a_declared_size_over_the_limit_is_refused_before_the_body_is_read() -> None:
    body = Stream(chunks=8)
    h = Harness(
        sequence(httpx2.Response(200, headers={"content-length": str(2 * MIB)}, content=body)),
        {SRU: fast("*/*", max_body_bytes=MIB)},
    )
    async with h.fetcher:
        result = await h.fetcher.fetch(SRU_URL)
    assert body.sent == 0
    assert result.outcome is FetchOutcome.ERROR
    assert result.attempts == 1
    assert result.reason == f"response body exceeds the {MIB} bytes limit (it states {2 * MIB})"
    assert h.store.writes == 0


@pytest.mark.parametrize("stated", [None, "10"], ids=["no size stated", "a size too small"])
async def test_a_body_that_grows_past_the_limit_is_refused_with_little_memory(
    spools: list[Any], tmp_path: Path, stated: str | None
) -> None:
    body = Stream(chunks=200)  # 50 MiB
    headers = {} if stated is None else {"content-length": stated}
    h = Harness(
        sequence(httpx2.Response(200, headers=headers, content=body)),
        {SRU: fast("*/*", max_body_bytes=20 * MIB)},
    )
    async with h.fetcher:
        result, peak = await peak_of(h.fetcher.fetch(SRU_URL))
    assert result.outcome is FetchOutcome.ERROR
    assert result.reason == f"response body exceeds the {20 * MIB} bytes limit"
    assert body.sent == 81  # it stops at the first chunk over the limit
    assert peak < SMALL_PEAK
    assert [spool.closed for spool in spools] == [True]
    assert list(tmp_path.iterdir()) == []


async def test_a_compressed_body_that_grows_past_the_limit_is_refused_with_little_memory(
    spools: list[Any],
) -> None:
    packed = gzip.compress(bytes(50 * MIB))
    assert len(packed) < MIB  # its Content-Length says nothing about the limit
    headers = {"content-encoding": "gzip", "content-length": str(len(packed))}
    h = Harness(
        sequence(httpx2.Response(200, headers=headers, content=Stream(1, packed))),
        {SRU: fast("*/*", max_body_bytes=20 * MIB)},
    )
    async with h.fetcher:
        result, peak = await peak_of(h.fetcher.fetch(SRU_URL))
    assert result.outcome is FetchOutcome.ERROR
    assert result.reason == f"response body exceeds the {20 * MIB} bytes limit"
    assert peak < SMALL_PEAK
    assert [spool.closed for spool in spools] == [True]


async def test_an_accepted_body_is_unchanged_and_held_once(spools: list[Any]) -> None:
    chunk = bytes(range(256)) * 1024  # 256 KiB
    whole = chunk * 80  # 20 MiB, through the file
    h = Harness(
        sequence(
            httpx2.Response(
                200, headers={"content-length": str(len(whole))}, content=Stream(80, chunk)
            )
        ),
        {SRU: fast("*/*", max_body_bytes=len(whole))},  # a body of exactly the limit is fine
    )
    put = AsyncMock(return_value=StoredBlob("0" * 64, "k", len(whole), created=True))
    h.store.put = put  # type: ignore[method-assign]
    async with h.fetcher:
        result, peak = await peak_of(h.fetcher.fetch(SRU_URL))
    assert result.outcome is FetchOutcome.OK
    assert result.body == whole
    put.assert_awaited_once_with(whole, content_type=None)
    assert peak < len(whole) + SMALL_PEAK
    assert [spool.closed for spool in spools] == [True]


@pytest.mark.parametrize("stated", ["abc", "", "-5", "²", "9" * 5000])
async def test_a_stated_size_that_is_no_number_means_nothing(stated: str) -> None:
    headers = [(b"content-length", stated.encode("latin-1"))]
    h = Harness(sequence(httpx2.Response(200, headers=headers, content=Stream(1, b"<x/>"))))
    async with h.fetcher:
        result = await h.fetcher.fetch(SRU_URL)
    assert result.outcome is FetchOutcome.OK
    assert result.body == b"<x/>"


async def test_a_304_that_states_the_documents_size_is_still_not_modified() -> None:
    h = Harness(
        sequence(httpx2.Response(304, headers={"content-length": str(2 * MIB)})),
        {SRU: fast("*/*", max_body_bytes=MIB)},
    )
    stored = await h.store.put(SRU_BODY)
    async with h.fetcher:
        result = await h.fetcher.fetch(SRU_URL, prior=PriorSnapshot(stored.sha256, etag='"v1"'))
    assert result.outcome is FetchOutcome.NOT_MODIFIED


async def test_a_bot_check_with_a_body_over_the_limit_is_still_blocked() -> None:
    headers = {"x-amzn-waf-action": "challenge", "content-length": str(2 * MIB)}
    h = Harness(
        sequence(httpx2.Response(202, headers=headers, content=Stream(1))),
        {SRU: fast("*/*", max_body_bytes=MIB)},
    )
    async with h.fetcher:
        first = await h.fetcher.fetch(SRU_URL)
        with pytest.raises(HostClosedError):
            await h.fetcher.fetch(SRU_URL)
    assert first.outcome is FetchOutcome.BLOCKED
    assert len(h.calls) == 1  # the host is not asked again


async def test_a_body_cut_off_by_the_network_is_retried_and_leaves_no_file(
    spools: list[Any], tmp_path: Path
) -> None:
    async def broken() -> AsyncIterator[bytes]:
        yield b"x" * (3 * MIB)
        raise httpx2.ReadError("the connection went away")

    h = Harness(
        sequence(httpx2.Response(200, content=broken()), httpx2.Response(200, content=b"<x/>"))
    )
    async with h.fetcher:
        result = await h.fetcher.fetch(SRU_URL)
    assert result.outcome is FetchOutcome.OK
    assert result.body == b"<x/>"
    assert result.attempts == 2
    assert [spool.closed for spool in spools] == [True, True]
    assert list(tmp_path.iterdir()) == []


async def test_a_cancelled_fetch_leaves_no_file(spools: list[Any], tmp_path: Path) -> None:
    waiting = asyncio.Event()

    async def stuck() -> AsyncIterator[bytes]:
        yield b"x" * (3 * MIB)
        waiting.set()
        await asyncio.Event().wait()

    h = Harness(sequence(httpx2.Response(200, content=stuck())))
    async with h.fetcher:
        task = asyncio.create_task(h.fetcher.fetch(SRU_URL))
        await waiting.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert [spool.closed for spool in spools] == [True]
    assert list(tmp_path.iterdir()) == []


class FullDisk(io.BytesIO):
    """A temporary file on a full disk: it fails on `at`, and again when it is closed."""

    def __init__(self, at: str) -> None:
        super().__init__()
        self.at = at

    def _fail(self) -> NoReturn:
        raise OSError(errno.ENOSPC, "No space left on device")

    def write(self, data: Any) -> int:
        return self._fail() if self.at == "write" else super().write(data)

    def seek(self, *args: Any) -> int:
        return self._fail() if self.at == "read" else super().seek(*args)

    def close(self) -> None:
        if not self.closed:
            super().close()
            self._fail()


@pytest.mark.parametrize("at", ["write", "read"])
async def test_a_full_disk_is_an_error_of_that_document_alone(
    monkeypatch: pytest.MonkeyPatch, at: str
) -> None:
    disks = [FullDisk(at), io.BytesIO()]
    monkeypatch.setattr(tempfile, "SpooledTemporaryFile", lambda *a, **k: disks.pop(0))
    h = Harness(sequence(*(httpx2.Response(200, content=b"<x/>") for _ in range(2))))
    async with h.fetcher:
        failed = await h.fetcher.fetch(SRU_URL)
        after = await h.fetcher.fetch(SRU_URL)
    assert failed.outcome is FetchOutcome.ERROR
    assert "No space left on device" in failed.reason
    assert "temporary file" in failed.reason
    assert failed.attempts == 1  # another try would fill the disk again
    assert failed.body is None
    assert after.outcome is FetchOutcome.OK


ODD_DATES = [
    "Mon, 01 Jan 2024 10:00:00 +99999999999999",
    "Mon, 01 Jan 99999999999999999999 10:00:00 GMT",
    "Fri, 31 Dec 9999 23:59:59 -2359",
    "Mon, 01 Jan 0001 00:00:00 +2359",
]


@pytest.mark.parametrize("value", ODD_DATES)
async def test_a_bot_check_closes_the_host_whatever_its_retry_after_says(value: str) -> None:
    headers = {"x-amzn-waf-action": "challenge", "retry-after": value}
    h = Harness(respond(503, b"", headers))
    async with h.fetcher:
        result = await h.fetcher.fetch(SRU_URL)
        with pytest.raises(HostClosedError):
            await h.fetcher.fetch(SRU_URL)
    assert (result.outcome, result.attempts) == (FetchOutcome.BLOCKED, 1)
    assert len(h.calls) == 1


@pytest.mark.parametrize("value", ODD_DATES)
async def test_an_impossible_date_in_retry_after_breaks_no_fetch(value: str) -> None:
    h = Harness(respond(503, b"", {"retry-after": value}))
    async with h.fetcher:
        result = await h.fetcher.fetch(SRU_URL)
    assert result.outcome in {FetchOutcome.ERROR, FetchOutcome.THROTTLED}


# --- a refusal whose body does not arrive whole (W61) ------------------------------------- #


class PartOfABody(httpx2.AsyncByteStream):
    """Sends `part`, and then fails with `error`, or sends nothing more for ever."""

    def __init__(self, part: bytes, error: Exception | None) -> None:
        self.part, self.error, self.started = part, error, asyncio.Event()

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self.part
        self.started.set()
        if self.error is not None:
            raise self.error
        await asyncio.Event().wait()


WAF = {"x-amzn-waf-action": "challenge"}
BROKEN = [
    httpx2.RemoteProtocolError("peer closed connection"),
    httpx2.ReadTimeout("too slow"),
    httpx2.DecodingError("incorrect header check"),
]


@pytest.mark.parametrize("error", BROKEN, ids=lambda error: type(error).__name__)
@pytest.mark.parametrize(("status", "headers"), [(403, {}), (202, WAF), (503, WAF)])
async def test_a_refusal_counts_when_its_body_breaks_off(
    status: int, headers: dict[str, str], error: Exception
) -> None:
    async def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(status, headers=headers, stream=PartOfABody(b"no", error))

    harness = Harness(handler)
    result = await harness.fetcher.fetch(SRU_URL)
    assert result.outcome is FetchOutcome.BLOCKED
    assert result.status == status
    assert result.body == b"no"  # what came, as evidence
    with pytest.raises(HostClosedError):
        await harness.fetcher.fetch(SRU_URL)
    assert len(harness.calls) == 1


async def test_a_refusal_does_not_wait_for_a_body_that_never_ends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(fetcher_module, "REFUSAL_BODY_SECONDS", 0.05)

    async def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(202, headers=WAF, stream=PartOfABody(b"no", None))

    async with asyncio.timeout(5):  # or a mistake here would hang the suite
        result = await Harness(handler).fetcher.fetch(SRU_URL)
    assert (result.outcome, result.body) == (FetchOutcome.BLOCKED, b"no")


PAGE = b"<!doctype html><title>Even geduld</title>"


@pytest.mark.parametrize(
    ("status", "headers", "part"),
    [(403, {}, b"no"), (202, WAF, b"no"), (200, {"content-type": "text/html"}, PAGE)],
)
async def test_a_fetch_cancelled_during_a_refusals_body_still_closes_the_host(
    status: int, headers: dict[str, str], part: bytes
) -> None:
    stream = PartOfABody(part, None)

    async def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(status, headers=headers, stream=stream)

    harness = Harness(handler)
    fetching = asyncio.create_task(harness.fetcher.fetch(SRU_URL))
    await stream.started.wait()
    fetching.cancel()
    with pytest.raises(asyncio.CancelledError):
        await fetching
    with pytest.raises(HostClosedError):
        await harness.fetcher.fetch(SRU_URL)
    assert len(harness.calls) == 1


REST = [(429, {}, None), (429, {"retry-after": "900"}, 900.0), (503, {"retry-after": "900"}, 900.0)]


def heard(harness: Harness, monkeypatch: pytest.MonkeyPatch) -> list[Answer]:
    """The answers that the pace hears of, from now on."""
    answers: list[Answer] = []
    hear = MemoryPace.answered

    async def listen(
        pace: MemoryPace, host: str, policy: HostPolicy, turn: Turn, answer: Answer
    ) -> None:
        answers.append(answer)
        await hear(pace, host, policy, turn, answer)

    monkeypatch.setattr(MemoryPace, "answered", listen)
    return answers


@pytest.mark.parametrize("error", [*BROKEN, None], ids=lambda error: type(error).__name__)
@pytest.mark.parametrize(("status", "headers", "seconds"), REST)
async def test_a_host_that_asks_for_less_is_heard_without_the_end_of_its_answer(
    status: int,
    headers: dict[str, str],
    seconds: float | None,
    error: Exception | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The connection breaks in the body, or (None) the run is stopped there."""
    stream = PartOfABody(b"busy", error)

    async def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(status, headers=headers, stream=stream)

    harness = Harness(handler, {SRU: fast(retry=RetryPolicy(max_attempts=1))})
    answers = heard(harness, monkeypatch)
    fetching = asyncio.create_task(harness.fetcher.fetch(SRU_URL))
    await stream.started.wait()
    if error is None:
        fetching.cancel()
    await asyncio.wait({fetching})
    assert [(answer.status, answer.retry_after) for answer in answers] == [(status, seconds)]
    assert fetching.cancelled() == (error is None)


@pytest.mark.parametrize(("status", "headers"), [(429, {}), (503, {"retry-after": "1"})])
async def test_an_answer_that_breaks_off_is_not_good_whatever_the_host_declares(
    status: int, headers: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Half a document must not be stored as a whole one. The next try brings all of it."""
    streams = [PartOfABody(b"<half", BROKEN[0]), PartOfABody(b"<half", BROKEN[0])]

    async def handler(request: httpx2.Request) -> httpx2.Response:
        if streams:
            return httpx2.Response(status, headers=headers, stream=streams.pop())
        return httpx2.Response(status, headers=headers, content=b"<whole/>")

    policy = fast(accept_statuses=(status,), retry=RetryPolicy(max_attempts=2, retry_statuses=()))
    harness = Harness(handler, {SRU: policy})
    answers = heard(harness, monkeypatch)
    broken = await harness.fetcher.fetch(SRU_URL)
    assert (broken.outcome, broken.blob, broken.attempts) == (FetchOutcome.ERROR, None, 2)
    assert "RemoteProtocolError" in broken.reason
    assert [answer.outcome for answer in answers] == [FetchOutcome.ERROR] * 2
    assert all(answer.asks_for_less for answer in answers)
    whole = await harness.fetcher.fetch(SRU_URL)
    assert (whole.outcome, whole.body) == (FetchOutcome.OK, b"<whole/>")


async def test_a_fetch_cancelled_in_a_plain_answer_reports_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stream = PartOfABody(b"<law", None)

    async def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, headers={"content-type": "application/xml"}, stream=stream)

    harness = Harness(handler)
    answers = heard(harness, monkeypatch)
    fetching = asyncio.create_task(harness.fetcher.fetch(SRU_URL))
    await stream.started.wait()
    fetching.cancel()
    await asyncio.wait({fetching})
    assert answers == []


async def test_a_challenge_page_counts_when_its_end_is_missing() -> None:
    async def handler(request: httpx2.Request) -> httpx2.Response:
        stream = PartOfABody(PAGE, httpx2.RemoteProtocolError("peer closed connection"))
        return httpx2.Response(200, headers={"content-type": "text/html"}, stream=stream)

    harness = Harness(handler)
    assert (await harness.fetcher.fetch(SRU_URL)).outcome is FetchOutcome.BLOCKED
    assert len(harness.calls) == 1


async def test_a_body_that_cannot_be_unpacked_is_an_error_and_is_tried_again() -> None:
    """It used to end the caller with httpx's own exception."""

    async def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, headers={"content-encoding": "gzip"}, content=b"not gzip")

    harness = Harness(handler)
    result = await harness.fetcher.fetch(SRU_URL)
    assert result.outcome is FetchOutcome.ERROR
    assert "DecodingError" in result.reason
    assert len(harness.calls) == 3
