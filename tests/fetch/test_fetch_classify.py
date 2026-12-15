"""Tests for response classification: what a status, its headers and its body mean.

The rule: only 200, or a status the host explicitly declares, is success. A WAF or bot
challenge is `blocked`, never `gone` or `ok` (F1, F2), whatever its status code.
"""

import httpx2
import pytest

from lawc.fetch import FetchOutcome, HostPolicy
from lawc.fetch.classify import classify

POLICY = HostPolicy(accept="application/xml")
SRU_BODY = (
    b'<?xml version="1.0" encoding="UTF-8"?>'
    b'<sru:searchRetrieveResponse xmlns:sru="http://docs.oasis-open.org/ns/search-ws/sruResponse">'
    b"<sru:version>2.0</sru:version><sru:numberOfRecords>63</sru:numberOfRecords>"
    b"</sru:searchRetrieveResponse>"
)
EVEN_GEDULD = (
    b"<!DOCTYPE html><html><head><title>Even geduld - Wettenbank</title></head>"
    b"<body><script>/* challenge */</script></body></html>"
)


def _classify(
    status: int,
    headers: dict[str, str] | None = None,
    body: bytes = b"",
    policy: HostPolicy = POLICY,
    *,
    conditional: bool = False,
) -> FetchOutcome:
    outcome, _ = classify(
        status, httpx2.Headers(headers or {}), body, policy, conditional=conditional
    )
    return outcome


def test_200_is_ok() -> None:
    assert _classify(200, {"content-type": "application/xml"}, SRU_BODY) is FetchOutcome.OK


def test_406_with_a_valid_sru_body_is_not_success_by_default() -> None:
    outcome, reason = classify(
        406, httpx2.Headers({"content-type": "text/xml"}), SRU_BODY, POLICY, conditional=False
    )
    assert outcome is FetchOutcome.ERROR
    assert "406" in reason
    assert "Accept" in reason


def test_406_is_success_when_the_host_declares_it() -> None:
    policy = HostPolicy(accept="application/xml", accept_statuses=frozenset({406}))
    assert _classify(406, {"content-type": "text/xml"}, SRU_BODY, policy) is FetchOutcome.OK


def test_eur_lex_waf_202_is_blocked() -> None:
    # The exact response discovery recorded from https://eur-lex.europa.eu/robots.txt (F1).
    outcome, reason = classify(
        202,
        httpx2.Headers({"content-length": "0", "x-amzn-waf-action": "challenge"}),
        b"",
        POLICY,
        conditional=False,
    )
    assert outcome is FetchOutcome.BLOCKED
    assert "x-amzn-waf-action" in reason


@pytest.mark.parametrize("status", [200, 403, 405, 503])
def test_a_waf_action_header_blocks_whatever_the_status(status: int) -> None:
    assert _classify(status, {"x-amzn-waf-action": "captcha"}) is FetchOutcome.BLOCKED


def test_cloudflare_challenge_header_is_blocked() -> None:
    assert _classify(403, {"cf-mitigated": "challenge"}) is FetchOutcome.BLOCKED


@pytest.mark.parametrize("status", [200, 202, 503])
def test_the_even_geduld_interstitial_is_blocked(status: int) -> None:
    # F2: wetten.overheid.nl's challenge page. A 200 here must never count as content.
    outcome = _classify(status, {"content-type": "text/html; charset=utf-8"}, EVEN_GEDULD)
    assert outcome is FetchOutcome.BLOCKED


def test_the_interstitial_is_detected_without_a_content_type() -> None:
    assert _classify(200, {}, b"\n  " + EVEN_GEDULD) is FetchOutcome.BLOCKED


def test_dutch_law_text_saying_even_geduld_is_not_a_challenge() -> None:
    body = b"<?xml version='1.0'?><al>Even geduld is geen rechtsgrond.</al>"
    assert _classify(200, {"content-type": "application/xml"}, body) is FetchOutcome.OK


def test_403_is_blocked_not_gone() -> None:
    assert _classify(403) is FetchOutcome.BLOCKED


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (404, FetchOutcome.NOT_FOUND),
        (410, FetchOutcome.GONE),
        (429, FetchOutcome.THROTTLED),
        (500, FetchOutcome.ERROR),
        (503, FetchOutcome.ERROR),
        (401, FetchOutcome.ERROR),
        (201, FetchOutcome.ERROR),
        (202, FetchOutcome.ERROR),
        (204, FetchOutcome.NO_CONTENT),
        (301, FetchOutcome.ERROR),
    ],
)
def test_other_statuses(status: int, expected: FetchOutcome) -> None:
    assert _classify(status) is expected


def test_304_is_not_modified_only_for_a_conditional_request() -> None:
    assert _classify(304, conditional=True) is FetchOutcome.NOT_MODIFIED
    assert _classify(304, conditional=False) is FetchOutcome.ERROR


def test_ok_and_not_modified_are_the_only_successes() -> None:
    assert {o for o in FetchOutcome if o.is_success} == {FetchOutcome.OK, FetchOutcome.NOT_MODIFIED}


@pytest.mark.parametrize(
    "page",
    [
        b"<html><head><title>Staatscourant 2026, 123</title></head></html>",
        b"<!DOCTYPE html><html><body>no title</body></html>",
    ],
)
def test_an_ordinary_html_page_is_not_a_challenge(page: bytes) -> None:
    # Whether HTML is the right content for an API is the collector's question, not ours.
    assert _classify(200, {"content-type": "text/html"}, page) is FetchOutcome.OK


# --- 204 No Content (plan §10: the BWB repository root on a day without an event file) --- #


def test_204_is_no_content_not_an_error() -> None:
    outcome, reason = classify(204, httpx2.Headers(), b"", POLICY, conditional=False)
    assert outcome is FetchOutcome.NO_CONTENT
    assert reason == "HTTP 204 No Content"
    assert not outcome.is_success


def test_204_is_ok_when_the_host_declares_it() -> None:
    policy = HostPolicy(accept="application/xml", accept_statuses=frozenset({204}))
    assert _classify(204, policy=policy) is FetchOutcome.OK


def test_a_challenge_answered_with_204_is_still_blocked() -> None:
    assert _classify(204, {"cf-mitigated": "challenge"}) is FetchOutcome.BLOCKED
