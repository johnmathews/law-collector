"""Tests for HostPolicy, the per-host politeness settings W5's `source.toml` maps onto."""

import pytest
from pydantic import ValidationError

from lawc.fetch import HostPolicy, RetryPolicy, Timeouts


def test_accept_is_required() -> None:
    # F13: BWB SRU answers 406 without an Accept header, so every host must name one.
    with pytest.raises(ValidationError, match="accept"):
        HostPolicy()  # type: ignore[call-arg]


def test_defaults_are_polite() -> None:
    policy = HostPolicy(accept="application/xml")
    assert policy.rate_per_second == 1.0
    assert policy.burst == 1
    assert policy.crawl_delay_seconds == 0.0
    assert policy.max_concurrency == 2
    assert policy.accept_statuses == frozenset()
    assert policy.retry == RetryPolicy()
    assert policy.retry.max_attempts == 3
    assert policy.retry.retry_statuses == frozenset({429, 500, 502, 503, 504})
    assert policy.timeouts == Timeouts()


def test_headers_include_accept_and_defaults() -> None:
    policy = HostPolicy(accept="application/xml", default_headers={"Accept-Language": "nl"})
    assert policy.headers() == {"Accept": "application/xml", "Accept-Language": "nl"}


@pytest.mark.parametrize("name", ["User-Agent", "user-agent", "USER-AGENT"])
def test_the_user_agent_cannot_be_overridden(name: str) -> None:
    # An honest User-Agent is a project rule; a source config must not swap it for a browser's.
    with pytest.raises(ValidationError, match="User-Agent"):
        HostPolicy(accept="*/*", default_headers={name: "Mozilla/5.0"})


def test_accept_in_default_headers_is_refused_in_favour_of_the_field() -> None:
    with pytest.raises(ValidationError, match="accept"):
        HostPolicy(accept="application/xml", default_headers={"accept": "text/html"})


@pytest.mark.parametrize("status", [200, 304, 99, 600])
def test_accept_statuses_only_lists_non_success_statuses(status: int) -> None:
    with pytest.raises(ValidationError):
        HostPolicy(accept="*/*", accept_statuses=frozenset({status}))


def test_a_declared_406_is_kept() -> None:
    policy = HostPolicy(accept="application/xml", accept_statuses=frozenset({406}))
    assert 406 in policy.accept_statuses


@pytest.mark.parametrize(
    "kwargs",
    [
        {"rate_per_second": 0},
        {"burst": 0},
        {"crawl_delay_seconds": -1},
        {"max_concurrency": 0},
        {"max_body_bytes": 0},
        {"unknown_field": 1},
    ],
)
def test_rejects_invalid_values(kwargs: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        HostPolicy(accept="*/*", **kwargs)


def test_retry_policy_bounds() -> None:
    with pytest.raises(ValidationError):
        RetryPolicy(max_attempts=0)
    with pytest.raises(ValidationError):
        RetryPolicy(base_delay_seconds=2, max_delay_seconds=1)


@pytest.mark.parametrize(
    ("fields", "start"),
    [
        ({"rate_per_second": 0.67, "crawl_delay_seconds": 1.5}, 40),  # publications.europa.eu
        ({"rate_per_second": 2, "burst": 2}, 120),  # the Dutch document server
        ({"rate_per_second": 1}, 60),
        ({"rate_per_second": 0.75}, 45),
        ({"rate_per_second": 1 / 3}, 20),  # 19.999... in floating point
    ],
)
def test_the_start_rate_in_requests_per_minute(fields: dict[str, float], start: int) -> None:
    policy = HostPolicy(accept="*/*", **fields)
    assert policy.start_per_minute == start
    assert policy.ceiling == start  # without a ceiling the rate cannot go above its start


def test_a_ceiling_is_kept_and_never_below_the_start_rate() -> None:
    assert HostPolicy(accept="*/*", rate_per_second=2, ceiling_per_minute=180).ceiling == 180
    with pytest.raises(ValidationError, match="ceiling_per_minute"):
        HostPolicy(accept="*/*", rate_per_second=2, ceiling_per_minute=119)


def test_a_rate_below_one_a_minute_is_refused() -> None:
    """The shared pace counts in whole requests per minute, and must never round up."""
    with pytest.raises(ValidationError, match="1 request a minute"):
        HostPolicy(accept="*/*", crawl_delay_seconds=61)


def test_policy_is_immutable() -> None:
    policy = HostPolicy(accept="*/*")
    with pytest.raises(ValidationError):
        policy.rate_per_second = 5


def test_loads_from_a_plain_mapping_as_source_toml_will() -> None:
    policy = HostPolicy.model_validate(
        {
            "accept": "application/xml",
            "rate_per_second": 2,
            "burst": 4,
            "crawl_delay_seconds": 0.5,
            "max_concurrency": 3,
            "accept_statuses": [406],
            "retry": {"max_attempts": 5, "base_delay_seconds": 0.5},
            "timeouts": {"connect": 5, "read": 120},
        }
    )
    assert policy.accept_statuses == frozenset({406})
    assert policy.retry.max_attempts == 5
    assert policy.timeouts.read == 120
