"""`Fetcher`: the one way law-collector code makes an HTTP request (ADR-0005).

A Fetcher is built per run with the HostPolicy of every host the run may contact, and
refuses any other host, redirects included. For each URL it paces the request
(`HostLimiter`), retries transient failures with jittered backoff, sends conditional
headers when the caller's prior snapshot is still stored, classifies the response
(`classify`), verifies declared hashes (`verify_body`), stores successful bodies in the
BlobStore, and records metrics. When a request may go out is the `Pace`'s decision
(`lawc.fetch.pace`): after a bot challenge it closes the host, so nothing asks it again.
A host's key (`lawc.fetch.keys`) is added here, and taken out of whatever comes back.
"""

import asyncio
import contextlib
import hashlib
import logging
import math
import random
import re
import tempfile
from collections import defaultdict
from collections.abc import Awaitable, Callable, Collection, Iterator, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from types import TracebackType
from typing import Self

import httpx2

from lawc.blobstore import BlobStore, StoredBlob, sha256_hex
from lawc.config import Settings, get_settings
from lawc.fetch.classify import SNIFF_BYTES, challenge, classify, refuses
from lawc.fetch.clock import Clock, SystemClock
from lawc.fetch.errors import (
    HashMismatchError,
    HostClosedError,
    HostNotAllowedError,
    PauseTooLongError,
)
from lawc.fetch.identity import user_agent
from lawc.fetch.keys import PortalKey, portal_keys
from lawc.fetch.metrics import FetchMetrics, default_metrics
from lawc.fetch.pace import SHORT_WAIT_SECONDS, Answer, MemoryPace, Pace, Turn
from lawc.fetch.policy import HostPolicy
from lawc.fetch.request import json_body, request_key, variant_of
from lawc.fetch.result import (
    ExpectedDigests,
    FetchOutcome,
    FetchResult,
    Integrity,
    IntegrityMismatch,
    PriorSnapshot,
    Verification,
)
from lawc.fetch.silence import SilenceLimit, Silences
from lawc.logging import HIDDEN

logger = logging.getLogger("lawc.fetch")

_REDIRECTS = frozenset({301, 302, 303, 307, 308})
_THIS_MACHINE = frozenset({"localhost", "127.0.0.1", "::1"})
SPOOL_BYTES = 32 * 1024 * 1024
"""A body larger than this is gathered in a temporary file, not in memory."""
_BYTE_COUNT = re.compile(r"[0-9]{1,18}")
REFUSAL_BODY_SECONDS = 5.0
"""How long the body of a refusal may take: it is evidence, and decides nothing."""
MAX_PAUSE_SECONDS = 7 * 24 * 3600.0
"""A longer `Retry-After` counts as this: nobody waits it out, and a new answer renews it."""


class _BodyRefusedError(Exception):
    """A body that is not taken: over the host's limit, or no room to gather it."""


@dataclass(frozen=True, slots=True)
class _Ask:
    """What is asked, the same for each try and each address on the way."""

    headers: Mapping[str, str]
    method: str = "GET"
    content: bytes | None = None
    conditional: bool = False
    incomplete: frozenset[str] = frozenset()


_OF_A_DOCUMENT: ContextVar[bool] = ContextVar("of_a_document", default=False)


@contextlib.contextmanager
def fetching_a_document() -> Iterator[None]:
    """What is asked within is asked for a document, also by the tasks that are started within. A
    host at its limit that still gives one is given up much later
    (docs/fetch-layer.md §3.5). Only a run that keeps copies says this."""
    token = _OF_A_DOCUMENT.set(True)
    try:
        yield
    finally:
        _OF_A_DOCUMENT.reset(token)


def _post(content: bytes) -> _Ask:
    return _Ask({"Content-Type": "application/json"}, method="POST", content=content)


@dataclass(frozen=True, slots=True)
class _Answered:
    """A request that its host answered: what to ask when the host seems dead."""

    url: httpx2.URL
    ask: _Ask
    redirects: int
    size: int
    document: bool = False
    """The file of a document came, and not a list or a 404: so the others can come too."""

    @property
    def rank(self) -> tuple[bool, int]:
        """The lowest is asked: a document before anything else, and then the smallest."""
        return (not self.document, self.size)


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

    `silence` says when a host that gives no answer is given up (`lawc.fetch.silence`): a run has
    such a limit, and by default there is none.

    `settings` (default: the process's) hold the contact in the User-Agent and the keys that
    the policies name. Raises PortalKeyError when a host's key is missing or is no key.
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
        settings: Settings | None = None,
        silence: SilenceLimit | None = None,
    ) -> None:
        settings = settings or get_settings()
        self._clock = clock or SystemClock()
        self._policies = {host.lower(): policy for host, policy in policies.items()}
        self._keys = portal_keys(self._policies, settings)
        self._pace = pace or MemoryPace(self._clock)
        self._silences = Silences(silence)
        self._answered: dict[str, _Answered] = {}
        self._asking_again: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._store = blobstore
        self._rng = rng
        self._metrics = metrics or default_metrics()
        self._max_redirects = max_redirects
        self._client = httpx2.AsyncClient(
            transport=transport,
            follow_redirects=False,  # followed by hand, so every hop is checked and paced
            headers={"User-Agent": user_agent(settings)},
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

    def _target(self, url: str) -> tuple[httpx2.URL, str]:
        """The address a caller asks for, and its host. Raises for one that is not asked."""
        target = httpx2.URL(url)
        if target.userinfo:
            # httpx2 would send it as an Authorization header. The message does not repeat it.
            msg = f"an address with a user name or a password is refused (host {target.host})"
            raise ValueError(msg)
        if target.scheme not in {"http", "https"}:
            msg = f"only http and https URLs can be fetched, got {url!r}"
            raise ValueError(msg)
        host, policy = self._policy(target)
        if not policy.may_ask(target):
            msg = f"only_paths of {host} does not name this address, so it is not asked: {url!r}"
            raise ValueError(msg)
        if host in self._keys and target.scheme != "https" and host not in _THIS_MACHINE:
            msg = f"{host} gets a key, which goes out over https only, got {url!r}"
            raise ValueError(msg)
        return target, host

    def _without_keys(self, text: str) -> str:
        """What a portal or a library said, without any key of ours."""
        for key in self._keys.values():
            text = key.hidden_in(text)
        return text

    def _shown_headers(self, answer: httpx2.Response) -> httpx2.Headers:
        """The answer's headers, without any key of ours."""
        raw = [*answer.headers.raw]
        for key in self._keys.values():
            raw = [(name, key.hidden_in_bytes(value)) for name, value in raw]
        if raw == answer.headers.raw:
            return answer.headers
        # A cookie with the key in it would go along to the portal's other hosts.
        self._client.cookies.clear()
        return httpx2.Headers(raw)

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
          negotiation). They cannot set the User-Agent, or Authorization: a host's key
          comes from the setting that its policy names.
        - `incomplete_if`: response header names that mark an answer as cut short (CELLAR's
          `X-SQL-State` on a partial SPARQL answer). A success carrying any of them is an
          `error`, retried as a server error is, under the host's retry policy; its body
          is kept as evidence and never stored.

        Raises HostNotAllowedError for a host without a policy, ValueError for a non-HTTP
        URL, one with a password in it, or a header that is not the caller's to set, and
        FetchStoppedError when no request may go out now: the host is closed, it asked for a
        longer pause than this caller waits, it gave no answer for too long, or its pace
        cannot be read.
        """
        target, host = self._target(url)
        extra = dict(headers or {})
        names = {name.lower() for name in extra}
        if "user-agent" in names:
            msg = "the User-Agent is set by the fetch layer and cannot be overridden"
            raise ValueError(msg)
        if "authorization" in names:
            msg = (
                "the Authorization header is set by the fetch layer, from the setting that the "
                "host's bearer_setting names"
            )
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
        ask = _Ask(extra, conditional=conditional, incomplete=incomplete)
        response = await self._answer_to(target, ask)
        result = await self._finish(url, response, prior, prior_blob, expected)
        self._metrics.result(host, result.outcome.value)
        return replace(result, variant=self.variant(url, headers))

    def variant(self, url: str, headers: Mapping[str, str] | None) -> str:
        """`FetchResult.variant` of a request for `url` with these headers of its own. Raises what
        `fetch` raises for an address that it does not ask."""
        if not headers:
            return ""
        _, policy = self._policy(self._target(url)[0])
        return variant_of({**policy.headers(), **headers}, policy.headers())

    async def post_json(self, url: str, body: object) -> FetchResult:
        """POST `body` as JSON to `url` and return the outcome, as `fetch` does for a GET.

        For a question that only reads: after a server error or a broken connection it is sent
        again, so the portal can get it twice. No redirect is followed, and no validators are
        sent. `FetchResult.request_key` is the key of its stored state.

        Raises what `fetch` raises, and ValueError or TypeError for a body JSON cannot hold.
        """
        target, host = self._target(url)
        response = await self._answer_to(target, _post(json_body(body)))
        result = await self._finish(url, response, None, None, None)
        self._metrics.result(host, result.outcome.value)
        return replace(result, request_key=request_key(url, body))

    async def _answer_to(self, url: httpx2.URL, ask: _Ask) -> _Response:
        """The last answer on the way, counting a request that could not go out."""
        try:
            return await self._follow(url, ask)
        except HostClosedError as error:
            self._metrics.result(error.host, FetchOutcome.BLOCKED.value)
            raise
        except PauseTooLongError as error:
            self._metrics.result(error.host, FetchOutcome.THROTTLED.value)
            raise

    async def _follow(self, url: httpx2.URL, ask: _Ask) -> _Response:
        """Fetch `url`, following redirects to hosts that have a policy."""
        attempts = 0
        redirects = 0
        while True:
            response = await self._hop(url, ask, redirects)
            response.attempts += attempts
            attempts = response.attempts
            if response.following is None:
                return response
            redirects += 1
            url = response.following

    def _redirect(self, response: _Response, ask: _Ask, redirects: int) -> None:
        """Say on the response where its redirect leads, or why it is not followed."""
        location = response.headers.get("location")
        if ask.method != "GET" or HIDDEN in (location or ""):
            # Also for a status that the host declares as content.
            response.outcome, response.retryable = FetchOutcome.ERROR, False
        if not location:
            response.reason = f"HTTP {response.status} redirect without a Location header"
            return
        if HIDDEN in location:
            response.reason = (
                f"HTTP {response.status}: redirect to an address with our key in it, not followed"
            )
            return
        if redirects >= self._max_redirects:
            response.reason = f"too many redirects (more than {self._max_redirects})"
            return
        try:
            following = response.url.join(location)
        except httpx2.InvalidURL as error:
            response.reason = f"redirect to an impossible address: {error}"
            return
        if ask.method != "GET":
            response.reason = (
                f"HTTP {response.status}: the portal sends this POST on to {following}, and a POST "
                "is not sent on. If the portal has moved, correct the address in source.toml"
            )
            return
        if following.userinfo:  # as in `_target`. The reason does not repeat it
            response.reason = (
                f"redirect to an address with a user name or a password (host {following.host})"
            )
            return
        same_host = following.host.lower() == response.url.host.lower()
        if following.port is not None and not (same_host and following.port == response.url.port):
            response.reason = f"redirect to another port: {following}"
            return
        policy = self._policies.get(following.host.lower())
        if policy is not None and policy.may_ask(following):
            response.following = following
        elif policy is not None:
            response.reason = f"redirect to an address that only_paths does not name: {following}"
        else:
            response.reason = (
                f"redirect to {following.host}, which has no fetch policy: {following}"
            )

    async def _hop(self, url: httpx2.URL, ask: _Ask, redirects: int) -> _Response:
        """One URL, after `redirects` others, with retries. Returns the last response, and notes
        whether it was an answer at all. A redirect that is followed on the same host says nothing
        yet: a portal can give it at once, and then no document."""
        host, started = url.host.lower(), self._clock.monotonic()
        response = await self._tries(url, ask, redirects)
        now = self._clock.monotonic()
        if response.following is not None and response.following.host.lower() == host:
            return response
        if _is_silence(response):
            self._silences.unanswered(host, started, now, response.reason)
        else:
            self._silences.answered(host, now)
            # Not a 429 or an answer that was cut short, nor a file too large to be read.
            if response.body is not None and not response.retryable:
                document = _OF_A_DOCUMENT.get() and response.outcome.is_success
                self._note_answer(_Answered(url, ask, redirects, len(response.body), document))
        return response

    def _note_answer(self, answered: _Answered) -> None:
        host = answered.url.host.lower()
        known = self._answered.get(host)
        if known is None or answered.rank <= known.rank:
            self._answered[host] = answered

    def answered_before(
        self,
        url: str,
        final_url: str,
        size: int | None,
        *,
        headers: Mapping[str, str] | None = None,
        posted: bytes | None = None,
    ) -> None:
        """An earlier run had an answer from `url`, which ended at `final_url`: to a GET with these
        `headers`, or to a POST of `posted` (`json_body`). It was a file of `size` bytes, or none.
        So that address can show whether its host is there. Nothing is sent now."""
        try:
            target, _ = self._target(final_url)
        except (HostNotAllowedError, ValueError, httpx2.InvalidURL):
            return  # a portal that source.toml does not name any more
        moved = target != httpx2.URL(url)
        ask = _Ask(dict(headers or {})) if posted is None else _post(posted)
        document = _OF_A_DOCUMENT.get() and size is not None
        self._note_answer(_Answered(target, ask, int(moved), size or 0, document))

    async def _make_sure_it_is_there(self, host: str, policy: HostPolicy) -> None:
        """At the limit, ask an address of the host that answered before once more, without
        retries: broken documents can follow each other at a portal that works, above all in a run
        that goes on from another and asks only what has no answer yet. Its answer starts the limit
        again, as often as the limit allows: more often when it is a document's file. Without one,
        or when no address is known, raises NoAnswerError; after a refusal HostClosedError.

        The answer goes nowhere: it is no document, and in no count of the run."""
        if not self._silences.at_the_limit(host):
            return
        async with self._asking_again[host]:  # one question, whoever else waits
            if not self._silences.at_the_limit(host):
                return
            known = self._answered.pop(host, None)
            if known is not None and not self._silences.for_the_last_time(
                host, document=known.document
            ):
                key = self._keys.get(host) if known.redirects == 0 else None
                async with self._pace.slot(host, policy) as turn:
                    response = await self._in_turn(
                        known.url, host, policy, known.ask, key, known.redirects, turn
                    )
                refused = response.outcome is FetchOutcome.BLOCKED
                there = not _is_silence(response)
                if refused:
                    so = f"now refuses us: {response.reason}"
                elif there:
                    so = "still does, so the run goes on"
                else:
                    so = f"now gives {response.reason}"
                logger.warning(
                    "%s gave no answer to several requests in a row; %s, which answered before, %s",
                    host,
                    known.url,
                    so,
                    extra={"host": host, "status": response.status},
                )
                if there:
                    self._silences.still_there(host, self._clock.monotonic())
                    given = known.document and response.outcome.is_success
                    self._note_answer(replace(known, document=given))
                if refused:
                    msg = f"{host} is closed: {response.reason}"
                    raise HostClosedError(host, msg, refusal=response.reason)
            self._silences.check(host)

    async def _tries(self, url: httpx2.URL, ask: _Ask, redirects: int) -> _Response:
        host, policy = self._policy(url)
        # Only to an address that we chose: after a redirect the portal did, also back here.
        key = self._keys.get(host) if redirects == 0 else None
        retry = policy.retry
        attempt = 0
        while True:
            attempt += 1
            response = await self._exchange(url, host, policy, ask, key, redirects)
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
        ask: _Ask,
        key: PortalKey | None,
        redirects: int,
    ) -> _Response:
        """One HTTP request at the host's pace, unless the host is given up."""
        while True:
            await self._make_sure_it_is_there(host, policy)
            async with self._pace.slot(host, policy) as turn:
                # Others may have waited in vain before this turn came. Without the turn then: the
                # question whether the host is there needs one.
                if not self._silences.at_the_limit(host):
                    return await self._in_turn(url, host, policy, ask, key, redirects, turn)

    async def _in_turn(
        self,
        url: httpx2.URL,
        host: str,
        policy: HostPolicy,
        ask: _Ask,
        key: PortalKey | None,
        redirects: int,
        turn: Turn,
    ) -> _Response:
        """Send one request. The pace hears of the answer before the place in flight is free, so
        nothing follows a refusal."""

        async def tell(response: _Response) -> None:
            await self._pace.answered(host, policy, turn, _answer(response))

        response = await self._send(url, host, policy, ask, key, tell)
        if response.outcome is not FetchOutcome.BLOCKED and response.status in _REDIRECTS:
            self._redirect(response, ask, redirects)
        await tell(response)
        return response

    async def _send(
        self,
        url: httpx2.URL,
        host: str,
        policy: HostPolicy,
        ask: _Ask,
        key: PortalKey | None,
        tell: Callable[[_Response], Awaitable[None]],
    ) -> _Response:
        """Send the request and read its body, up to the host's size limit.

        A refusal counts from its status and headers, or from the start of its page, and so
        does an answer that asks for less (a 429, a Retry-After). What happens to the rest of
        the body does not matter. `tell` is called here only when the fetch is cancelled
        meanwhile; the caller reports every answer that is returned.

        `key` goes along, and no key of ours is in what comes back: `judged` takes it out
        before anything reads the answer, since a reason quotes an answer and can cut it."""
        started = self._clock.monotonic()
        headers = {**policy.headers(), **ask.headers}
        accept = httpx2.Headers(headers).get("accept")
        if key is not None:
            headers["Authorization"] = key.header
        raw: httpx2.Response | None = None
        first_byte: float | None = None
        start = bytearray()

        def judged(answer: httpx2.Response, page: bytes) -> _Response:
            shown, held = self._shown_headers(answer), False
            for known in self._keys.values():
                if known.is_in(page):
                    page, held = known.hidden_in_bytes(page), True
            status = answer.status_code
            outcome, reason = classify(
                status, shown, page, policy, conditional=ask.conditional, accept=accept
            )
            bot_check = challenge(shown, page) is not None
            refused = outcome is FetchOutcome.BLOCKED
            if refused and key is not None and status == 401 and not bot_check:
                reason = f"HTTP 401: the key has expired or is refused ({key.setting})"
            retryable = not refused and status in policy.retry.retry_statuses
            if outcome is FetchOutcome.OK and held:
                outcome, retryable = FetchOutcome.ERROR, False
                reason = f"HTTP {status}: the answer holds our key, so it is not stored"
            return _Response(
                url=url,
                attempts=0,
                status=status,
                headers=shown,
                first_byte=first_byte,
                body=page,
                outcome=outcome,
                reason=reason,
                # Never retry a challenge: that is hammering a WAF.
                retryable=retryable,
                bot_check=bot_check,
            )

        def said_so_far(broken_by: BaseException) -> _Response | None:
            if raw is None:
                return None
            said = judged(raw, bytes(start))
            outcome = said.outcome
            if outcome.is_success:  # the host declares this status: not with half a body
                said.outcome, said.retryable = FetchOutcome.ERROR, True
                broken = self._without_keys(_named(broken_by))
                said.reason = f"HTTP {raw.status_code} broke off in its body: {broken}"
            if not (outcome is FetchOutcome.BLOCKED or _answer(said).asks_for_less):
                return None
            self._metrics.exchange(host, raw.status_code, self._clock.monotonic() - started)
            return said

        body, refusal = b"", None
        try:
            async with self._client.stream(
                ask.method,
                url,
                content=ask.content,
                headers=headers,
                timeout=policy.timeouts.as_httpx(),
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
            reason = self._without_keys(_named(error))
            return _Response(url=url, attempts=0, reason=reason, retryable=True)
        except asyncio.CancelledError as stop:
            if (said := said_so_far(stop)) is not None:
                await tell(said)
            raise
        self._metrics.exchange(host, raw.status_code, self._clock.monotonic() - started)
        response = judged(raw, body or bytes(start))
        if refusal is not None:
            response.body, response.retryable = None, False
            # Its headers say so, whatever its size.
            if response.outcome is not FetchOutcome.BLOCKED:
                response.outcome, response.reason = FetchOutcome.ERROR, refusal
            return response
        marked = [
            f"{name}: {response.headers[name]}"
            for name in sorted(ask.incomplete)
            if name in response.headers
        ]
        if response.outcome is FetchOutcome.OK and marked:
            response.outcome, response.retryable = FetchOutcome.ERROR, True
            response.reason = (
                f"HTTP {raw.status_code} answer marked incomplete ({'; '.join(marked)})"
            )
        return response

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


def _is_silence(response: _Response) -> bool:
    """No answer, or only a server error (`lawc.fetch.silence`). A host that asks for a long pause
    says that it will be back, and the caller's `Patience` already limits those."""
    answer = _answer(response)
    asks_for_time = (answer.retry_after or 0) > SHORT_WAIT_SECONDS
    return answer.strain and not asks_for_time and not response.outcome.is_success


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
