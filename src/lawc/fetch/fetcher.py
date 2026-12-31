"""`Fetcher`: the one way law-collector code makes an HTTP request (ADR-0005).

A Fetcher is built per run with the HostPolicy of every host the run may contact, and
refuses any other host, redirects included. For each URL it paces the request
(`HostLimiter`), retries transient failures with jittered backoff, sends conditional
headers when the caller's prior snapshot is still stored, classifies the response
(`classify`), verifies declared hashes (`verify_body`), stores successful bodies in the
BlobStore, and records metrics. When a request may go out is the `Pace`'s decision
(`lawc.fetch.pace`): after a bot challenge it closes the host, so nothing asks it again.
"""

import asyncio
import contextlib
import hashlib
import logging
import math
import random
import re
import tempfile
from collections.abc import Awaitable, Callable, Collection, Iterator, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from types import TracebackType
from typing import Self

import httpx2

from lawc import __version__
from lawc.blobstore import BlobStore, StoredBlob, sha256_hex
from lawc.fetch.classify import SNIFF_BYTES, challenge, classify, refuses
from lawc.fetch.clock import Clock, SystemClock
from lawc.fetch.errors import (
    HashMismatchError,
    HostClosedError,
    HostNotAllowedError,
    PauseTooLongError,
)
from lawc.fetch.metrics import FetchMetrics, default_metrics
from lawc.fetch.pace import Answer, MemoryPace, Pace
from lawc.fetch.policy import HostPolicy
from lawc.fetch.result import (
    ExpectedDigests,
    FetchOutcome,
    FetchResult,
    Integrity,
    IntegrityMismatch,
    PriorSnapshot,
    Verification,
)

logger = logging.getLogger("lawc.fetch")

PROJECT_URL = "https://github.com/johnmathews/law-collector"
USER_AGENT = f"law-collector/{__version__} (+{PROJECT_URL})"
_REDIRECTS = frozenset({301, 302, 303, 307, 308})
SPOOL_BYTES = 32 * 1024 * 1024
"""A body larger than this is gathered in a temporary file, not in memory."""
_BYTE_COUNT = re.compile(r"[0-9]{1,18}")
REFUSAL_BODY_SECONDS = 5.0
"""How long the body of a refusal may take: it is evidence, and decides nothing."""
MAX_PAUSE_SECONDS = 7 * 24 * 3600.0
"""A longer `Retry-After` counts as this: nobody waits it out, and a new answer renews it."""


class _BodyRefusedError(Exception):
    """A body that is not taken: over the host's limit, or no room to gather it."""


@dataclass(slots=True)
class _Response:
    """The last response (or network failure) of one hop, after its retries."""

    url: httpx2.URL
    attempts: int
    status: int | None = None
    headers: httpx2.Headers = field(default_factory=httpx2.Headers)
    body: bytes | None = None
    outcome: FetchOutcome = FetchOutcome.ERROR
    reason: str = ""
    retryable: bool = False
    bot_check: bool = False
    first_byte: float | None = None
    following: httpx2.URL | None = None
    """Where to go on, for a redirect that is followed."""


class Fetcher:
    """Fetch documents from the hosts in `policies`, politely, into `blobstore`.

    Use one per run, as an async context manager (or call `aclose`). `transport`,
    `clock`, `rng` and `metrics` exist for tests; production passes none of them.

    `pace` decides when a request may go out. Every caller that asks a real portal gives the
    shared one (`lawc.fetch.shared.SharedPace`). The default knows this Fetcher alone.
    """

    def __init__(
        self,
        policies: Mapping[str, HostPolicy],
        blobstore: BlobStore,
        *,
        transport: httpx2.AsyncBaseTransport | None = None,
        clock: Clock | None = None,
        rng: Callable[[], float] = random.random,
        metrics: FetchMetrics | None = None,
        max_redirects: int = 5,
        pace: Pace | None = None,
    ) -> None:
        self._clock = clock or SystemClock()
        self._policies = {host.lower(): policy for host, policy in policies.items()}
        self._pace = pace or MemoryPace(self._clock)
        self._store = blobstore
        self._rng = rng
        self._metrics = metrics or default_metrics()
        self._max_redirects = max_redirects
        self._client = httpx2.AsyncClient(
            transport=transport,
            follow_redirects=False,  # followed by hand, so every hop is checked and paced
            headers={"User-Agent": USER_AGENT},
        )

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    def _policy(self, url: httpx2.URL) -> tuple[str, HostPolicy]:
        host = url.host.lower()
        policy = self._policies.get(host)
        if policy is None:
            msg = f"no fetch policy for host {host!r}; refusing to contact it ({url})"
            raise HostNotAllowedError(msg)
        return host, policy

    async def fetch(
        self,
        url: str,
        *,
        prior: PriorSnapshot | None = None,
        expected: ExpectedDigests | None = None,
        headers: Mapping[str, str] | None = None,
        incomplete_if: Collection[str] = (),
    ) -> FetchResult:
        """GET `url` and return its outcome. Raises only for caller mistakes and hashes.

        - `prior`: the snapshot stored last time. If its blob is still in the store, its
          validators go out as If-None-Match / If-Modified-Since, and a 304 returns that
          blob as `not_modified`.
        - `expected`: hashes (and a size) the source declares, checked by `verify_body`:
          a mismatch raises HashMismatchError and nothing is stored, unless the declared
          size disagrees too, when the body is kept as `unverified` (a stale record).
        - `headers`: per-request headers (e.g. a different Accept for content
          negotiation). They cannot set the User-Agent.
        - `incomplete_if`: response header names that mark an answer as cut short (CELLAR's
          `X-SQL-State` on a partial SPARQL answer). A success carrying any of them is an
          `error`, retried as a server error is, under the host's retry policy; its body
          is kept as evidence and never stored.

        Raises HostNotAllowedError for a host without a policy, ValueError for a non-HTTP
        URL or a User-Agent header, and FetchStoppedError when no request may go out now:
        the host is closed, it asked for a longer pause than this caller waits, or its pace
        cannot be read.
        """
        target = httpx2.URL(url)
        if target.scheme not in {"http", "https"}:
            msg = f"only http and https URLs can be fetched, got {url!r}"
            raise ValueError(msg)
        host, _ = self._policy(target)
        extra = dict(headers or {})
        if any(name.lower() == "user-agent" for name in extra):
            msg = "the User-Agent is set by the fetch layer and cannot be overridden"
            raise ValueError(msg)

        prior_blob: StoredBlob | None = None
        if prior is not None:
            prior_blob = await self._store.head(prior.sha256)
            if prior_blob is not None:
                if prior.etag:
                    extra["If-None-Match"] = prior.etag
                if prior.last_modified:
                    extra["If-Modified-Since"] = prior.last_modified
        conditional = prior_blob is not None and (
            "If-None-Match" in extra or "If-Modified-Since" in extra
        )

        incomplete = frozenset(name.lower() for name in incomplete_if)
        try:
            response = await self._follow(
                target, extra, conditional=conditional, incomplete=incomplete
            )
        except HostClosedError as error:
            self._metrics.result(error.host, FetchOutcome.BLOCKED.value)
            raise
        except PauseTooLongError as error:
            self._metrics.result(error.host, FetchOutcome.THROTTLED.value)
            raise
        result = await self._finish(url, response, prior, prior_blob, expected)
        self._metrics.result(host, result.outcome.value)
        return result

    async def _follow(
        self,
        url: httpx2.URL,
        extra: dict[str, str],
        *,
        conditional: bool,
        incomplete: frozenset[str] = frozenset(),
    ) -> _Response:
        """Fetch `url`, following redirects to hosts that have a policy."""
        attempts = 0
        redirects = 0
        while True:
            response = await self._hop(
                url, extra, conditional=conditional, incomplete=incomplete, redirects=redirects
            )
            response.attempts += attempts
            attempts = response.attempts
            if response.following is None:
                return response
            redirects += 1
            url = response.following

    def _redirect(self, response: _Response, redirects: int) -> None:
        """Say on the response where its redirect leads, or why it is not followed."""
        location = response.headers.get("location")
        if not location:
            response.reason = f"HTTP {response.status} redirect without a Location header"
            return
        if redirects >= self._max_redirects:
            response.reason = f"too many redirects (more than {self._max_redirects})"
            return
        try:
            following = response.url.join(location)
        except httpx2.InvalidURL as error:
            response.reason = f"redirect to an impossible address: {error}"
            return
        if following.host.lower() in self._policies:
            response.following = following
        else:
            response.reason = (
                f"redirect to {following.host}, which has no fetch policy: {following}"
            )

    async def _hop(
        self,
        url: httpx2.URL,
        extra: dict[str, str],
        *,
        conditional: bool,
        incomplete: frozenset[str],
        redirects: int,
    ) -> _Response:
        """One URL, after `redirects` others, with retries. Returns the last response."""
        host, policy = self._policy(url)
        request_headers = {**policy.headers(), **extra}
        retry = policy.retry
        attempt = 0
        while True:
            attempt += 1
            response = await self._exchange(
                url, host, policy, request_headers, conditional, incomplete, redirects
            )
            response.attempts = attempt
            if attempt >= retry.max_attempts or not response.retryable:
                return response
            delay = _retry_after(response)
            if delay is None:
                cap = min(retry.max_delay_seconds, retry.base_delay_seconds * 2 ** (attempt - 1))
                delay = cap * self._rng()
                asked = False
            else:
                asked = True  # the pace waits: the pause is the whole host's
                if (refusal := self._pace.refuses_wait(host, delay)) is not None:
                    response.outcome = FetchOutcome.THROTTLED
                    response.reason += f"; Retry-After {delay:.0f}s {refusal}, so not retried"
                    return response
            logger.info(
                "retrying %s in %.2fs (%s)",
                url,
                delay,
                response.reason,
                extra={"host": host, "attempt": attempt, "status": response.status},
            )
            if not asked:
                await self._clock.sleep(delay)

    async def _exchange(
        self,
        url: httpx2.URL,
        host: str,
        policy: HostPolicy,
        headers: dict[str, str],
        conditional: bool,
        incomplete: frozenset[str],
        redirects: int,
    ) -> _Response:
        """One HTTP request at the host's pace. The pace hears of the answer before the place
        in flight is free, so nothing follows a refusal."""
        async with self._pace.slot(host, policy) as turn:

            async def tell(response: _Response) -> None:
                await self._pace.answered(host, policy, turn, _answer(response))

            response = await self._send(url, host, policy, headers, conditional, incomplete, tell)
            if response.outcome is not FetchOutcome.BLOCKED and response.status in _REDIRECTS:
                self._redirect(response, redirects)
            await tell(response)
        return response

    async def _send(
        self,
        url: httpx2.URL,
        host: str,
        policy: HostPolicy,
        headers: dict[str, str],
        conditional: bool,
        incomplete: frozenset[str],
        tell: Callable[[_Response], Awaitable[None]],
    ) -> _Response:
        """Send the request and read its body, up to the host's size limit.

        A refusal counts from its status and headers, or from the start of its page, and so
        does an answer that asks for less (a 429, a Retry-After). What happens to the rest of
        the body does not matter. `tell` is called here only when the fetch is cancelled
        meanwhile; the caller reports every answer that is returned."""
        started = self._clock.monotonic()
        accept = httpx2.Headers(headers).get("accept")
        raw: httpx2.Response | None = None
        first_byte: float | None = None
        start = bytearray()

        def said_so_far(broken_by: BaseException) -> _Response | None:
            if raw is None:
                return None
            outcome, reason = classify(
                raw.status_code,
                raw.headers,
                bytes(start),
                policy,
                conditional=conditional,
                accept=accept,
            )
            if half := outcome.is_success:  # the host declares this status: not with half a body
                outcome = FetchOutcome.ERROR
                reason = f"HTTP {raw.status_code} broke off in its body: {_named(broken_by)}"
            said = _Response(
                url=url,
                attempts=0,
                status=raw.status_code,
                headers=raw.headers,
                first_byte=first_byte,
                body=bytes(start),
                outcome=outcome,
                reason=reason,
                retryable=outcome is not FetchOutcome.BLOCKED
                and (half or raw.status_code in policy.retry.retry_statuses),
                bot_check=challenge(raw.headers, bytes(start)) is not None,
            )
            if not (outcome is FetchOutcome.BLOCKED or _answer(said).asks_for_less):
                return None
            self._metrics.exchange(host, raw.status_code, self._clock.monotonic() - started)
            return said

        body, refusal = b"", None
        try:
            async with self._client.stream(
                "GET", url, headers=headers, timeout=policy.timeouts.as_httpx()
            ) as raw:
                first_byte = self._clock.monotonic() - started
                evidence_only = refuses(raw.status_code, raw.headers)
                try:
                    async with asyncio.timeout(REFUSAL_BODY_SECONDS if evidence_only else None):
                        body = await _read_body(raw, policy.max_body_bytes, start)
                except _BodyRefusedError as error:
                    refusal = str(error)
        except (httpx2.RequestError, TimeoutError) as error:
            if (said := said_so_far(error)) is not None:
                return said
            self._metrics.exchange(host, None, self._clock.monotonic() - started)
            return _Response(url=url, attempts=0, reason=_named(error), retryable=True)
        except asyncio.CancelledError as stop:
            if (said := said_so_far(stop)) is not None:
                await tell(said)
            raise
        self._metrics.exchange(host, raw.status_code, self._clock.monotonic() - started)
        page = body or bytes(start)
        outcome, reason = classify(
            raw.status_code, raw.headers, page, policy, conditional=conditional, accept=accept
        )
        bot_check = challenge(raw.headers, page) is not None
        if refusal is not None:
            blocked = outcome is FetchOutcome.BLOCKED  # its headers say so, whatever its size
            return _Response(
                url=url,
                attempts=0,
                status=raw.status_code,
                headers=raw.headers,
                first_byte=first_byte,
                outcome=outcome if blocked else FetchOutcome.ERROR,
                reason=reason if blocked else refusal,
                bot_check=bot_check,
            )
        marked = [
            f"{name}: {raw.headers[name]}" for name in sorted(incomplete) if name in raw.headers
        ]
        if outcome is FetchOutcome.OK and marked:
            return _Response(
                url=url,
                attempts=0,
                status=raw.status_code,
                headers=raw.headers,
                first_byte=first_byte,
                body=body,
                outcome=FetchOutcome.ERROR,
                reason=f"HTTP {raw.status_code} answer marked incomplete ({'; '.join(marked)})",
                retryable=True,
            )
        return _Response(
            url=url,
            attempts=0,
            status=raw.status_code,
            headers=raw.headers,
            first_byte=first_byte,
            body=body,
            outcome=outcome,
            reason=reason,
            # Never retry a challenge: that is hammering a WAF.
            retryable=outcome is not FetchOutcome.BLOCKED
            and raw.status_code in policy.retry.retry_statuses,
            bot_check=bot_check,
        )

    async def _finish(
        self,
        url: str,
        response: _Response,
        prior: PriorSnapshot | None,
        prior_blob: StoredBlob | None,
        expected: ExpectedDigests | None,
    ) -> FetchResult:
        headers = response.headers
        result = FetchResult(
            url=url,
            final_url=str(response.url),
            outcome=response.outcome,
            status=response.status,
            reason=response.reason,
            attempts=response.attempts,
            fetched_at=datetime.now(UTC),
            body=response.body,
            content_type=headers.get("content-type"),
            etag=headers.get("etag"),
            last_modified=headers.get("last-modified"),
            headers={name.lower(): value for name, value in headers.items()},
        )
        if response.outcome is FetchOutcome.OK and response.body is not None:
            checked = verify_body(result.final_url, response.body, expected)
            blob = await self._store.put(response.body, content_type=result.content_type)
            return replace(
                result,
                blob=blob,
                sha512=checked.sha512,
                integrity=checked.integrity,
                mismatch=checked.mismatch,
            )
        if response.outcome is FetchOutcome.NOT_MODIFIED and prior is not None:
            return replace(
                result,
                blob=prior_blob,
                body=None,
                etag=result.etag or prior.etag,
                last_modified=result.last_modified or prior.last_modified,
            )
        host = response.url.host.lower()
        if response.outcome is FetchOutcome.BLOCKED:
            logger.warning(
                "fetch blocked: %s (%s)", response.url, response.reason, extra={"host": host}
            )
        else:
            logger.info(
                "fetch %s: %s (%s)",
                response.outcome.value,
                response.url,
                response.reason,
                extra={"host": host, "status": response.status},
            )
        return result


def _retry_after(response: _Response) -> float | None:
    """The pause a 429 or a server error asks for, in seconds, at most MAX_PAUSE_SECONDS."""
    value = response.headers.get("retry-after", "").strip()
    if not value or response.status is None or (response.status < 500 and response.status != 429):
        return None
    if value.isascii() and value.isdigit():
        return min(float(value) if len(value) <= 10 else math.inf, MAX_PAUSE_SECONDS)
    try:
        when = parsedate_to_datetime(value)
        if when.tzinfo is None:  # "-0000": a time in UTC that says nothing of its origin
            when = when.replace(tzinfo=UTC)
        seconds = (when - datetime.now(UTC)).total_seconds()
    except (TypeError, ValueError, OverflowError):
        return None
    return min(max(0.0, seconds), MAX_PAUSE_SECONDS)


def _named(error: BaseException) -> str:
    return f"{type(error).__name__}: {error}"


def _answer(response: _Response) -> Answer:
    refused = response.outcome is FetchOutcome.BLOCKED
    outcome, reason = response.outcome, response.reason
    if response.following is not None:
        outcome, reason = FetchOutcome.OK, ""  # as it should be: the fetch goes on from here
    return Answer(
        url=str(response.url),
        status=response.status,
        outcome=outcome,
        reason=reason,
        bot_check=response.bot_check,
        first_byte=response.first_byte,
        # A refusal closes the host. No other header may get in the way of that.
        retry_after=None if refused else _retry_after(response),
    )


def _stated_size(response: httpx2.Response) -> int | None:
    """The body's size by its Content-Length, or None. A 304 states the size of the
    document it does not send. For a compressed body it is the compressed size."""
    value = response.headers.get("content-length", "")
    if response.status_code == 304 or not _BYTE_COUNT.fullmatch(value):
        return None
    return int(value)


@contextlib.contextmanager
def _spool_errors() -> Iterator[None]:
    """A full disk costs one document, not the run."""
    try:
        yield
    except OSError as error:
        msg = f"no temporary file for the response body: {error}"
        raise _BodyRefusedError(msg) from error


async def _read_body(response: httpx2.Response, limit: int, start: bytearray) -> bytes:
    """The whole body, unpacked, or _BodyRefusedError once it is known to be over `limit`.
    `start` gets its first SNIFF_BYTES as they come, for when the rest does not.

    A size stated over the limit is refused unread. Any other body is counted while it is
    read, since the stated size can be missing, wrong or that of a compressed body. Above
    SPOOL_BYTES it is gathered in a temporary file, so a refused body never fills the
    memory, and an accepted one is held once. The file has no name (POSIX), so nothing of
    it is left after a refusal, an error, a cancelled run or a killed process.
    """
    stated = _stated_size(response)
    if stated is not None and stated > limit:
        msg = f"response body exceeds the {limit} bytes limit (it states {stated})"
        raise _BodyRefusedError(msg)
    size = 0
    spool = tempfile.SpooledTemporaryFile(max_size=SPOOL_BYTES)  # noqa: SIM115  (closed below)
    try:
        async for chunk in response.aiter_bytes():
            size += len(chunk)
            start += chunk[: SNIFF_BYTES - len(start)]
            if size > limit:
                msg = f"response body exceeds the {limit} bytes limit"
                raise _BodyRefusedError(msg)
            with _spool_errors():
                spool.write(chunk)
        with _spool_errors():
            spool.seek(0)
            return spool.read()
    finally:
        with contextlib.suppress(OSError):  # on a full disk the last flush fails here again
            spool.close()


def verify_body(url: str, body: bytes, expected: ExpectedDigests | None) -> Verification:
    """Check `body` against the digests a source declared (docs/fetch-layer.md §4.1).

    - No hash declared: `none`.
    - Every declared hash matches: `verified`.
    - A declared hash differs and so does the declared size: `unverified`, with the
      mismatch. The source's record is stale (it changed the file and not the record);
      the bytes are what it serves now.
    - A declared hash differs and the size matches, or no size is declared: raises
      HashMismatchError. Same length and other bytes is not a stale record.
    """
    if expected is None or not expected.declares_a_hash:
        return Verification(Integrity.NONE)
    sha512 = hashlib.sha512(body).hexdigest() if expected.sha512 is not None else None
    declared: list[tuple[str, str, str]] = []
    if expected.sha256 is not None:
        declared.append(("sha256", expected.sha256, sha256_hex(body)))
    if expected.sha512 is not None and sha512 is not None:
        declared.append(("sha512", expected.sha512, sha512))
    for algorithm, wanted, served in declared:
        if served == wanted:
            continue
        if expected.size is None or expected.size == len(body):
            raise HashMismatchError(url, algorithm, wanted, served)
        mismatch = IntegrityMismatch(algorithm, wanted, served, expected.size, len(body))
        logger.info(
            "stale declaration: %s and size both differ for %s; kept as unverified",
            algorithm,
            url,
            extra={"declared_size": expected.size, "served_size": len(body)},
        )
        return Verification(Integrity.UNVERIFIED, sha512, mismatch)
    return Verification(Integrity.VERIFIED, sha512)
