"""Classify a response into a FetchOutcome.

The order matters. A bot challenge is `blocked` whatever its status code, because a WAF
can answer 200, 202 or 403 (F1, F2). Then only 200, or a status the host declares, is
success; a valid-looking body under any other status is not (the BWB SRU 406, F13). A
204 the host does not declare is `no_content`: an empty answer, neither a success nor
an error to retry (plan §10).
"""

import re

import httpx2

from lawc.fetch.policy import HostPolicy
from lawc.fetch.result import FetchOutcome

# Interstitial pages, matched in an HTML <title> only, so a law text that happens to say
# "even geduld" is not mistaken for one. Lowercase.
CHALLENGE_TITLES = ("even geduld",)  # wetten.overheid.nl (F2)
_TITLE = re.compile(rb"<title[^>]*>\s*([^<]{0,200})", re.IGNORECASE)
SNIFF_BYTES = 64 * 1024
FORBIDDEN = "HTTP 403 Forbidden"
"""The reason of a plain 403. Any other `blocked` answer is a bot check."""


def _challenge_header(headers: httpx2.Headers) -> str | None:
    if "x-amzn-waf-action" in headers:
        return f"AWS WAF challenge (x-amzn-waf-action: {headers['x-amzn-waf-action']})"
    if headers.get("cf-mitigated", "").lower() == "challenge":
        return "Cloudflare challenge (cf-mitigated: challenge)"
    return None


def refuses(status: int, headers: httpx2.Headers) -> bool:
    """Whether the status and headers alone say `blocked`, before any of the body is read."""
    return status == 403 or _challenge_header(headers) is not None


def _challenge_page(headers: httpx2.Headers, body: bytes) -> str | None:
    head = body[:SNIFF_BYTES]
    starts_html = head.lstrip()[:14].lower().startswith((b"<!doctype html", b"<html"))
    if "html" not in headers.get("content-type", "").lower() and not starts_html:
        return None
    match = _TITLE.search(head)
    if match is None:
        return None
    title = match.group(1).decode("utf-8", errors="replace").strip()
    if title.lower().startswith(CHALLENGE_TITLES):
        return f"bot challenge page (title {title!r})"
    return None


def classify(
    status: int,
    headers: httpx2.Headers,
    body: bytes,
    policy: HostPolicy,
    *,
    conditional: bool,
) -> tuple[FetchOutcome, str]:
    """The outcome of one response, and a short reason (empty for success)."""
    challenge = _challenge_header(headers) or _challenge_page(headers, body)
    if challenge is not None:
        return FetchOutcome.BLOCKED, f"HTTP {status}: {challenge}"
    if status == 200 or status in policy.accept_statuses:
        return FetchOutcome.OK, ""
    if status == 204:
        return FetchOutcome.NO_CONTENT, "HTTP 204 No Content"
    if status == 304:
        if conditional:
            return FetchOutcome.NOT_MODIFIED, ""
        return FetchOutcome.ERROR, "HTTP 304 to a request that sent no validators"
    if status == 403:
        return FetchOutcome.BLOCKED, FORBIDDEN
    if status == 404:
        return FetchOutcome.NOT_FOUND, "HTTP 404 Not Found"
    if status == 410:
        return FetchOutcome.GONE, "HTTP 410 Gone"
    if status == 429:
        return FetchOutcome.THROTTLED, "HTTP 429 Too Many Requests"
    if status == 406:
        return (
            FetchOutcome.ERROR,
            f"HTTP 406 Not Acceptable for Accept {policy.accept!r}; the host does not "
            "declare 406 in accept_statuses",
        )
    return FetchOutcome.ERROR, f"HTTP {status} is not a success status for this host"
