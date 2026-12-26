"""W9 acceptance criterion 4: no request goes to eur-lex.europa.eu.

EUR-Lex answers automated clients with a web firewall challenge (F1); the collector uses
CELLAR's machine interfaces on publications.europa.eu only. The guarantee is by
construction: `source.toml` gives no host policy to any eur-lex host, and the fetch layer
refuses a host without one, redirects included.
"""

from collections.abc import Callable
from datetime import datetime
from typing import TYPE_CHECKING

import httpx2
import pytest

from lawc.blobstore import InMemoryBlobStore
from lawc.collectors.base import DocRef, FetchFailedError
from lawc.collectors.registry import RegisteredSource
from lawc.fetch import Fetcher, FetchOutcome, HostNotAllowedError, ManualClock

if TYPE_CHECKING:
    from tests.collectors.eu_cellar.conftest import CellarApi, Kit, MakeCollector

EUR_LEX = "https://eur-lex.europa.eu/legal-content/EN/TXT/?uri=CELEX:32016R0679"
NOTICE = "642e787c-f503-11f1-a9c0-01aa75ed71a1"


def test_pin_the_only_host_with_a_policy_is_publications_europa_eu(
    eu_cellar: RegisteredSource,
) -> None:
    assert set(eu_cellar.config.hosts) == {"publications.europa.eu"}
    assert not [host for host in eu_cellar.config.host_policies() if "eur-lex" in host]
    assert not [url for url in eu_cellar.config.endpoints.values() if "eur-lex" in url]
    routes = eu_cellar.create().routes()
    assert {host for route in routes for host in route.hosts} == {"publications.europa.eu"}


def test_cellar_retries_three_times_after_a_real_pause(eu_cellar: RegisteredSource) -> None:
    """W32: a cut SPARQL answer (X-SQL-State) is asked again under this policy; a server
    that just hit its execution limit gets a wait of up to 5 s, then up to 10 s."""
    retry = eu_cellar.config.host_policies()["publications.europa.eu"].retry
    assert (retry.max_attempts, retry.base_delay_seconds) == (3, 5.0)


def test_cellar_is_waited_for_up_to_an_hour_and_three_hours_a_run(
    eu_cellar: RegisteredSource,
) -> None:
    """W49: on 2026-12-26 the SPARQL endpoint answered 503 with `Retry-After: 1800`, which
    ended a backfill after 3.5 hours."""
    retry = eu_cellar.config.host_policies()["publications.europa.eu"].retry
    assert (retry.max_long_wait_seconds, retry.long_wait_budget_seconds) == (3600, 10800)
    assert retry.max_delay_seconds == 60  # ordinary waits are unchanged


async def test_a_run_waits_out_the_503_that_ended_a_backfill(eu_cellar: RegisteredSource) -> None:
    """The answer of 2026-12-26, 18:59 CET, under the source's own settings."""
    answers = [httpx2.Response(503, headers={"Retry-After": "1800"}), httpx2.Response(200)]
    clock = ManualClock()
    async with Fetcher(
        eu_cellar.config.host_policies(),
        InMemoryBlobStore(),
        transport=httpx2.MockTransport(lambda request: answers.pop(0)),
        clock=clock,
        long_waits=True,
    ) as fetcher:
        result = await fetcher.fetch(eu_cellar.config.endpoint("sparql"))
    assert result.outcome is FetchOutcome.OK
    assert 1800 in clock.sleeps


def test_publications_europa_eu_is_asked_slowly_one_request_at_a_time(
    eu_cellar: RegisteredSource,
) -> None:
    """W37: after the WAF block of 2026-12-19 the owner halved the rate for every run:
    0.5 requests a second, no burst, one request at a time."""
    policy = eu_cellar.config.host_policies()["publications.europa.eu"]
    assert (policy.rate_per_second, policy.burst, policy.max_concurrency) == (0.5, 1, 1)


async def test_a_fetch_to_eur_lex_is_refused_before_any_request(
    eu_cellar: RegisteredSource,
) -> None:
    requests: list[httpx2.Request] = []

    def answer(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return httpx2.Response(200)

    transport = httpx2.MockTransport(answer)
    async with Fetcher(
        eu_cellar.config.host_policies(),
        InMemoryBlobStore(),
        transport=transport,
        clock=ManualClock(),
    ) as fetcher:
        with pytest.raises(HostNotAllowedError, match=r"eur-lex\.europa\.eu"):
            await fetcher.fetch(EUR_LEX)
    assert requests == []


async def test_a_redirect_to_eur_lex_is_refused_and_never_followed(
    online: "MakeCollector", kit: "type[Kit]", pin_now: Callable[[datetime], None]
) -> None:
    api: CellarApi = kit.Api(redirects={f"/resource/cellar/{NOTICE}": EUR_LEX})
    ref = DocRef(
        native_id=NOTICE,
        url=f"https://publications.europa.eu/resource/cellar/{NOTICE}",
        language="en",
        expression_native_id=f"{NOTICE}.en",
        accept="application/zip;mtype=fmx4",
        hints={
            "class": "official-journal-act",
            "language_code": "ENG",
            "format": "fmx4",
            "formats": ["fmx4"],
            "metadata": {},
        },
    )
    async with online(api) as collector:
        with pytest.raises(FetchFailedError) as failure:
            await collector.fetch(ref)
    assert failure.value.result.outcome is FetchOutcome.ERROR
    assert "no fetch policy" in failure.value.result.reason
    assert {request.url.host for request in api.requests} == {"publications.europa.eu"}
