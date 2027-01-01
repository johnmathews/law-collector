"""Delivering one webhook: claim it, sign it, send it, record the attempt, plan the next.

A delivery job (`lawc.webhooks.jobs`) calls `deliver(runtime, delivery_id)`
(docs/webhooks.md §4):

1. **Claim.** One transaction takes the watch's advisory lock (`WATCH_LOCK_CLASS`,
   without waiting), then locks the watch's row and the delivery's. It goes on only
   while the delivery is pending and due, its watch active, undeleted and of an
   unrevoked key, and its event still served by the change feed (else the delivery is
   cancelled: the watch stopped, or the event's work or version was withdrawn since). A
   delivery whose attempts are all used (the last never recorded) is failed there, with
   the disable rule below. A watch with a request in flight (its advisory lock taken, or
   its lease `sending_until` running) is **busy**: the claim ends without sending or
   counting an attempt. A watch whose breaker is open (`paused_until`) is **paused**: the
   delivery waits for the pause's end, without using an attempt. Otherwise the claim
   counts the attempt and puts a lease on the delivery (`next_attempt_at`) and on the
   watch (`sending_until`), so neither a second job for the delivery nor a job for
   another delivery of the watch sends until this attempt is recorded.
2. **Send.** Check the URL and pin the request to an address the guard accepts
   (`lawc.webhooks.targets`), sign `endpoint_id.webhook-id.webhook-timestamp.body` and
   POST it: no redirects followed, no proxy from the environment, and the response body
   never read, all within the runtime's timeout, resolving the name included. Any error
   is a failed attempt, an unforeseen one named by its type alone, so nothing after the
   claim can leave the delivery stuck.
3. **Record.** One transaction writes the attempt and moves the delivery on: succeeded
   on a 2xx; failed on a 410 (and the watch disabled) or after the last attempt; else
   pending again at the next time on the schedule, with ±10% jitter, later if the
   receiver's Retry-After asks (at most 24 hours). After the last attempt, a watch with
   no success since that delivery was created is disabled. It clears the watch's lease
   and moves its breaker: a success closes it; `BREAKER_THRESHOLD` failed requests in a
   row pause the watch (`breaker_pause`), and every pending delivery of the watch waits
   for the pause's end.
4. **Hand on.** The job then queues the watch's next delivery (`hand_on`): its oldest
   due one, or the next to fall due, at its time. So a watch's backlog goes out one
   request after another, and the dispatcher's run each minute is only the safety net.

The `webhook-id` is the delivery's, fixed at creation, so every attempt carries the
same one; `webhook-timestamp` is set per attempt.
"""

import asyncio
import logging
import random
import time
import traceback
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Literal

import httpx2
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from lawc import __version__
from lawc.db.models.api import ApiKey
from lawc.db.models.webhooks import (
    DeliveryStatus,
    Watch,
    WatchStatus,
    WebhookAttempt,
    WebhookDelivery,
)
from lawc.product import PRODUCT
from lawc.webhooks.dispatch import Defer, served_events
from lawc.webhooks.metrics import (
    ATTEMPTS,
    ATTEMPTS_HELD,
    DELIVERIES_FINISHED,
    WATCHES_DISABLED,
    WATCHES_PAUSED,
)
from lawc.webhooks.runtime import WebhookRuntime
from lawc.webhooks.targets import PinnedTarget, TargetRefusedError, ascii_host, check_url, pin
from lawc.webhooks.watches import cancel_pending

log = logging.getLogger("lawc.webhooks")

# The delay before attempts 2 to 10: the Standard Webhooks example schedule, about three
# days in all.
RETRY_DELAYS: tuple[timedelta, ...] = (
    timedelta(seconds=5),
    timedelta(minutes=5),
    timedelta(minutes=30),
    timedelta(hours=2),
    timedelta(hours=5),
    timedelta(hours=10),
    timedelta(hours=14),
    timedelta(hours=20),
    timedelta(hours=24),
)
MAX_ATTEMPTS = len(RETRY_DELAYS) + 1
JITTER = 0.1
MAX_RETRY_AFTER = timedelta(hours=24)
# How long a claimed attempt keeps others off the delivery and its watch: well past the
# timeout (at most 30 seconds).
LEASE = timedelta(minutes=2)
CONNECT_TIMEOUT_SECONDS = 5.0
# An identifier, not the product's name: receivers may filter their traffic on it.
USER_AGENT = f"law-collector-webhooks/{__version__}"
# The breaker: after this many failed requests in a row a watch is paused, first for
# BREAKER_FIRST_PAUSE, doubling with each further failure up to BREAKER_MAX_PAUSE (each
# ±10%). A success closes it.
BREAKER_THRESHOLD = 5
BREAKER_FIRST_PAUSE = timedelta(minutes=1)
BREAKER_MAX_PAUSE = timedelta(hours=1)
# The first key of a watch's advisory lock, "lawh": its own key space beside the run
# lock's "lawc", the publish lock's "lawp" and the change feed writer's hashtext('lawc').
WATCH_LOCK_CLASS = int.from_bytes(b"lawh", "big")
_INT4 = 2**31

Outcome = Literal["succeeded", "failed", "refused"]


def retry_delay(attempts_done: int, rng: random.Random) -> timedelta | None:
    """The jittered wait after `attempts_done` failed attempts; None when none is left."""
    if attempts_done >= MAX_ATTEMPTS:
        return None
    base = RETRY_DELAYS[attempts_done - 1]
    return base * rng.uniform(1 - JITTER, 1 + JITTER)


def breaker_pause(failures: int, rng: random.Random) -> timedelta | None:
    """How long a watch with `failures` failed requests in a row is paused (jittered);
    None while it has fewer than `BREAKER_THRESHOLD`."""
    if failures < BREAKER_THRESHOLD:
        return None
    # 2**6 minutes is past the cap already: no larger power is ever needed.
    doublings = min(failures - BREAKER_THRESHOLD, 6)
    base: timedelta = min(BREAKER_FIRST_PAUSE * (1 << doublings), BREAKER_MAX_PAUSE)
    return base * rng.uniform(1 - JITTER, 1 + JITTER)


def watch_lock_key(watch_id: int) -> int:
    """The second key of a watch's advisory lock: its id folded into Postgres' int4. Two
    watches that share a key (2**31 ids apart) only ever make each other wait a turn."""
    return watch_id % _INT4


@dataclass(frozen=True, slots=True)
class AttemptResult:
    """What one attempt did, and where the delivery stands after it."""

    delivery_id: int
    number: int
    outcome: Outcome
    status_code: int | None
    error: str | None
    delivery_status: DeliveryStatus
    # When the next attempt is due; None when the delivery is over.
    next_attempt_at: datetime | None


@dataclass(frozen=True, slots=True)
class _Claim:
    """A claimed attempt: what to send, and the watch's lease to clear when recorded."""

    delivery_id: int
    watch_id: int
    number: int
    message_id: str
    payload: bytes
    endpoint_id: str
    url: str
    lease_until: datetime


@dataclass(frozen=True, slots=True)
class _Busy:
    """Another request of the watch is in flight: nothing sent, and nothing to hand on
    (that request's job does when it is done)."""


@dataclass(frozen=True, slots=True)
class _NotSent:
    """Nothing sent: the delivery was finished, ended now, or is not due yet. The job
    hands the watch on; when the delivery waits (`due_at`), it keeps a job for then."""

    watch_id: int
    due_at: datetime | None = None
    first: bool = False


_ClaimResult = _Claim | _Busy | _NotSent | None


@dataclass(frozen=True, slots=True)
class _Sent:
    outcome: Outcome
    status_code: int | None
    error: str | None
    duration_ms: int
    webhook_timestamp: int
    attempted_at: datetime
    gone: bool = False
    retry_after: timedelta | None = None


def _finish(
    delivery: WebhookDelivery, status: DeliveryStatus, now: datetime, reason: str | None
) -> None:
    delivery.status = status
    delivery.finished_at = now
    delivery.next_attempt_at = None
    delivery.reason = reason
    DELIVERIES_FINISHED.labels(status=status.value).inc()


def _stopped_because(watch: Watch, key_revoked: bool) -> str | None:
    if watch.deleted_at is not None:
        return "The watch was deleted."
    if watch.status is WatchStatus.DISABLED:
        return "The watch is disabled."
    if key_revoked:
        return "The API key that created the watch was revoked."
    return None


WITHDRAWN_SINCE = (
    "Not sent: the event's work or version was withdrawn after the event was published, "
    "so the change feed no longer serves it. The withdrawal is delivered as its own "
    "change.withdrawn event."
)


def _disable(watch: Watch, now: datetime, reason: str, why: Literal["gone", "failing"]) -> None:
    watch.status = WatchStatus.DISABLED
    watch.disabled_at = now
    watch.disabled_reason = reason
    WATCHES_DISABLED.labels(reason=why).inc()
    log.warning("watch disabled", extra={"watch_id": watch.id, "reason": why})


async def _give_up(
    session: AsyncSession,
    delivery: WebhookDelivery,
    watch: Watch,
    now: datetime,
    *,
    reason: str,
    disabled_because: str,
) -> None:
    """Fail a delivery that has no attempt left, for `reason`. When nothing was delivered
    to its watch since the delivery was created, disable the watch: "Disabled on <day>:
    <disabled_because> ..." tells its owner why and what to do."""
    _finish(delivery, DeliveryStatus.FAILED, now, reason)
    no_success_since = (
        watch.last_delivered_at is None or watch.last_delivered_at < delivery.created_at
    )
    if watch.status is not WatchStatus.ACTIVE or not no_success_since:
        return
    day = now.astimezone(UTC).date().isoformat()
    _disable(
        watch,
        now,
        f"Disabled on {day}: {disabled_because} Fix the receiver, then create a new watch "
        "and catch up from GET /v1/changes.",
        "failing",
    )
    await cancel_pending(
        session, watch.id, now=now, reason="The watch was disabled.", keep=delivery.id
    )


async def _claim(runtime: WebhookRuntime, delivery_id: int) -> _ClaimResult:
    now = runtime.clock()
    async with runtime.session_factory.begin() as session:
        # A delivery's watch never changes, so it can be read before any lock.
        watch_id = await session.scalar(
            select(WebhookDelivery.watch_id).where(WebhookDelivery.id == delivery_id)
        )
        if watch_id is None:
            return None
        # One claim of a watch at a time, without waiting: the holder sends, or hands on.
        locked = await session.scalar(
            select(func.pg_try_advisory_xact_lock(WATCH_LOCK_CLASS, watch_lock_key(watch_id)))
        )
        if not locked:
            ATTEMPTS_HELD.labels(reason="busy").inc()
            return _Busy()
        # The watch's row, then the delivery's: the order deleting a watch takes them in.
        watch, revoked_at = (
            await session.execute(
                select(Watch, ApiKey.revoked_at)
                .join(ApiKey, ApiKey.id == Watch.api_key_id)
                .where(Watch.id == watch_id)
                .with_for_update(of=Watch)
            )
        ).one()
        delivery = await session.scalar(
            select(WebhookDelivery)
            .where(WebhookDelivery.id == delivery_id)
            .with_for_update(skip_locked=True)
        )
        if delivery is None:
            return _Busy()
        if delivery.status is not DeliveryStatus.PENDING:
            return _NotSent(watch_id)
        stopped = _stopped_because(watch, revoked_at is not None)
        if stopped is not None:
            _finish(delivery, DeliveryStatus.CANCELLED, now, stopped)
            await cancel_pending(session, watch.id, now=now, reason=stopped, keep=delivery.id)
            return _NotSent(watch_id)
        first = delivery.attempts == 0
        if delivery.next_attempt_at is not None and delivery.next_attempt_at > now:
            # Early: its time moved later (the watch was paused) since this job was queued.
            return _NotSent(watch_id, due_at=delivery.next_attempt_at, first=first)
        if not await served_events(session, [delivery.change_event_id]):
            _finish(delivery, DeliveryStatus.CANCELLED, now, WITHDRAWN_SINCE)
            return _NotSent(watch_id)
        if delivery.attempts >= MAX_ATTEMPTS:
            # The last attempt was claimed but its result never recorded (the worker died
            # mid-request, or the database went away): give up as after a failed tenth.
            await _give_up(
                session,
                delivery,
                watch,
                now,
                reason=(
                    f"All {MAX_ATTEMPTS} attempts were used; the last did not finish "
                    f"({PRODUCT} stopped while sending it)."
                ),
                disabled_because=(
                    f"none of the {MAX_ATTEMPTS} attempts of delivery {delivery.id} to "
                    f"{watch.url} succeeded (the last did not finish: {PRODUCT} stopped "
                    "while sending it)."
                ),
            )
            return _NotSent(watch_id)
        if watch.paused_until is not None and watch.paused_until > now:
            # The breaker is open: wait for the end of the pause, using no attempt.
            delivery.next_attempt_at = watch.paused_until
            ATTEMPTS_HELD.labels(reason="paused").inc()
            return _NotSent(watch_id, due_at=watch.paused_until, first=first)
        if watch.sending_until is not None and watch.sending_until > now:
            ATTEMPTS_HELD.labels(reason="busy").inc()
            return _Busy()
        lease_until = now + LEASE
        delivery.attempts += 1
        delivery.next_attempt_at = lease_until
        watch.sending_until = lease_until
        return _Claim(
            delivery_id=delivery.id,
            watch_id=watch_id,
            number=delivery.attempts,
            message_id=delivery.message_id,
            payload=delivery.payload.encode("utf-8"),
            endpoint_id=watch.endpoint_id,
            url=watch.url,
            lease_until=lease_until,
        )


def _retry_after(response: httpx2.Response, now: datetime) -> timedelta | None:
    """The wait a `Retry-After` header asks for: seconds in ASCII digits or an HTTP date;
    None for anything else (`'²'.isdigit()` is true, but `int('²')` raises)."""
    value = response.headers.get("retry-after", "").strip()
    if not value:
        return None
    if value.isascii() and value.isdigit():
        return timedelta(seconds=int(value)) if len(value) < 12 else MAX_RETRY_AFTER
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(when - now, timedelta(0))


def _short(text: str, limit: int = 200) -> str:
    return text if len(text) <= limit else text[: limit - 3] + "..."


async def _send(runtime: WebhookRuntime, claim: _Claim) -> _Sent:
    """One attempt; never raises (but for cancellation): an error law-collector did not
    foresee is a failed attempt naming its type, never its message, which could carry
    request data."""
    attempted_at = runtime.clock()
    timestamp = int(attempted_at.timestamp())
    started = time.perf_counter()

    def elapsed() -> int:
        return max(0, round((time.perf_counter() - started) * 1000))

    try:
        return await _attempt(runtime, claim, attempted_at, timestamp, elapsed)
    except Exception as unforeseen:
        name = type(unforeseen).__name__
        frames = traceback.extract_tb(unforeseen.__traceback__)
        log.warning(
            "webhook attempt failed unexpectedly",
            extra={
                "delivery_id": claim.delivery_id,
                "attempt": claim.number,
                "error_type": name,
                "where": [f"{frame.filename}:{frame.lineno}" for frame in frames[-5:]],
            },
        )
        error = (
            f"{PRODUCT} could not make this request because of an unexpected error on "
            f"its own side ({name}), not because of the receiver."
        )
        return _Sent("failed", None, error, elapsed(), timestamp, attempted_at)


async def _post(
    runtime: WebhookRuntime, claim: _Claim, target: PinnedTarget, timestamp: int
) -> httpx2.Response:
    """Sign and POST the delivery to the pinned address; the response body is never read.
    An httpx2 timeout is raised as TimeoutError, like the attempt's own deadline."""
    signature = runtime.signing_key.sign(
        endpoint_id=claim.endpoint_id,
        message_id=claim.message_id,
        timestamp=timestamp,
        payload=claim.payload,
    )
    headers = {
        "Host": target.host_header,
        "Content-Type": "application/json",
        "User-Agent": USER_AGENT,
        "webhook-id": claim.message_id,
        "webhook-timestamp": str(timestamp),
        "webhook-signature": signature,
    }
    timeout = httpx2.Timeout(runtime.timeout, connect=min(CONNECT_TIMEOUT_SECONDS, runtime.timeout))
    async with httpx2.AsyncClient(
        transport=runtime.transport, follow_redirects=False, trust_env=False, timeout=timeout
    ) as client:
        request = client.build_request(
            "POST",
            target.url,
            content=claim.payload,
            headers=headers,
            extensions={"sni_hostname": target.server_name},
        )
        try:
            response = await client.send(request, stream=True)
        except httpx2.TimeoutException:
            raise TimeoutError from None
        # The body is never read: close without it.
        await response.aclose()
        return response


async def _attempt(
    runtime: WebhookRuntime,
    claim: _Claim,
    attempted_at: datetime,
    timestamp: int,
    elapsed: Callable[[], int],
) -> _Sent:
    seconds = f"{runtime.timeout:g} second{'' if runtime.timeout == 1 else 's'}"
    host = "the receiver's host"
    sending = False
    try:
        # One deadline for all of the attempt, resolving the name included: a slot is
        # never held longer than the timeout (docs/webhooks.md §4).
        async with asyncio.timeout(runtime.timeout):
            try:
                check_url(claim.url, allow_http=runtime.allow_http)
                host = ascii_host(httpx2.URL(claim.url))
                target = await pin(
                    claim.url, resolver=runtime.resolver, allow_private=runtime.allow_private
                )
            except TargetRefusedError as refused:
                return _Sent("refused", None, str(refused), elapsed(), timestamp, attempted_at)
            sending = True
            response = await _post(runtime, claim, target, timestamp)
    except TimeoutError:
        if sending:
            error = (
                f"The request to {host} timed out: no answer within {seconds} of the "
                "attempt's start (resolving the name, connecting, TLS and the answer all "
                "count)."
            )
        else:
            error = (
                f"Resolving {host} timed out: no address within {seconds}, the time an "
                "attempt has in all."
            )
        return _Sent("failed", None, error, elapsed(), timestamp, attempted_at)
    except httpx2.HTTPError as failure:
        error = f"{PRODUCT} could not connect to or talk to {host} ({type(failure).__name__})."
        return _Sent("failed", None, error, elapsed(), timestamp, attempted_at)

    code = response.status_code
    duration = elapsed()
    if 200 <= code < 300:
        return _Sent("succeeded", code, None, duration, timestamp, attempted_at)
    if 300 <= code < 400:
        location = _short(response.headers.get("location", "(none given)"))
        error = (
            f"The receiver answered HTTP {code}, a redirect to {location}; {PRODUCT} does "
            "not follow redirects. Update the watch's URL to the final address."
        )
        return _Sent("failed", code, error, duration, timestamp, attempted_at)
    if code == 410:
        error = f"The receiver answered HTTP 410 Gone, which asks {PRODUCT} to stop sending."
        return _Sent("failed", code, error, duration, timestamp, attempted_at, gone=True)
    error = f"The receiver answered HTTP {code}."
    return _Sent(
        "failed",
        code,
        error,
        duration,
        timestamp,
        attempted_at,
        retry_after=_retry_after(response, attempted_at),
    )


async def _pause_watch(
    session: AsyncSession, watch: Watch, delivery: WebhookDelivery, until: datetime
) -> None:
    """Open the watch's breaker until `until`: every pending delivery of the watch, this
    one included, waits for it (none earlier than its own time)."""
    watch.paused_until = until
    await session.execute(
        update(WebhookDelivery)
        .where(
            WebhookDelivery.watch_id == watch.id,
            WebhookDelivery.status == DeliveryStatus.PENDING,
            WebhookDelivery.next_attempt_at < until,
        )
        .values(next_attempt_at=until)
        .execution_options(synchronize_session=False)
    )
    if delivery.status is DeliveryStatus.PENDING and (
        delivery.next_attempt_at is None or delivery.next_attempt_at < until
    ):
        delivery.next_attempt_at = until
    WATCHES_PAUSED.inc()
    log.warning(
        "watch paused",
        extra={"watch_id": watch.id, "failures": watch.consecutive_failures, "until": until},
    )


async def _move_breaker(
    session: AsyncSession,
    runtime: WebhookRuntime,
    watch: Watch,
    delivery: WebhookDelivery,
    sent: _Sent,
    now: datetime,
) -> None:
    """A success closes the watch's breaker; a failure counts, and enough in a row pause it."""
    if sent.outcome == "succeeded":
        watch.consecutive_failures = 0
        watch.paused_until = None
        return
    watch.consecutive_failures += 1
    pause = breaker_pause(watch.consecutive_failures, runtime.rng)
    if pause is not None and watch.status is WatchStatus.ACTIVE and watch.deleted_at is None:
        await _pause_watch(session, watch, delivery, now + pause)


async def _record(runtime: WebhookRuntime, claim: _Claim, sent: _Sent) -> AttemptResult:
    now = runtime.clock()
    day = now.astimezone(UTC).date().isoformat()
    async with runtime.session_factory.begin() as session:
        # Deliveries and watches are never deleted (a deleted watch keeps its row). The
        # watch's row first, then the delivery's: the order every writer takes them in.
        watch = (
            await session.scalars(select(Watch).where(Watch.id == claim.watch_id).with_for_update())
        ).one()
        delivery = (
            await session.scalars(
                select(WebhookDelivery)
                .where(WebhookDelivery.id == claim.delivery_id)
                .with_for_update()
            )
        ).one()
        if watch.sending_until == claim.lease_until:
            watch.sending_until = None
        session.add(
            WebhookAttempt(
                delivery_id=delivery.id,
                number=claim.number,
                attempted_at=sent.attempted_at,
                webhook_timestamp=sent.webhook_timestamp,
                status_code=sent.status_code,
                error=sent.error,
                duration_ms=sent.duration_ms,
                succeeded=sent.outcome == "succeeded",
            )
        )
        ATTEMPTS.labels(outcome=sent.outcome).inc()
        if delivery.status is not DeliveryStatus.PENDING:
            # Cancelled while the request was in flight (the watch was deleted).
            pass
        elif sent.outcome == "succeeded":
            _finish(delivery, DeliveryStatus.SUCCEEDED, now, None)
            watch.last_delivered_at = now
        elif sent.gone:
            _finish(delivery, DeliveryStatus.FAILED, now, sent.error)
            if watch.status is WatchStatus.ACTIVE:
                _disable(
                    watch,
                    now,
                    f"Disabled on {day}: {watch.url} answered 410 Gone, which asks "
                    f"{PRODUCT} to stop sending. Create a new watch to start again.",
                    "gone",
                )
                await cancel_pending(
                    session, watch.id, now=now, reason="The watch was disabled.", keep=delivery.id
                )
        else:
            delay = retry_delay(claim.number, runtime.rng)
            if delay is None:
                await _give_up(
                    session,
                    delivery,
                    watch,
                    now,
                    reason=f"All {MAX_ATTEMPTS} attempts failed; the last: {sent.error}",
                    disabled_because=(
                        f"every request to {watch.url} failed for about three days (all "
                        f"{MAX_ATTEMPTS} attempts of delivery {delivery.id}; the last: "
                        f"{sent.error})"
                    ),
                )
            else:
                if sent.retry_after is not None:
                    delay = max(delay, min(sent.retry_after, MAX_RETRY_AFTER))
                delivery.next_attempt_at = now + delay
        await _move_breaker(session, runtime, watch, delivery, sent, now)
        result = AttemptResult(
            delivery_id=delivery.id,
            number=claim.number,
            outcome=sent.outcome,
            status_code=sent.status_code,
            error=sent.error,
            delivery_status=delivery.status,
            next_attempt_at=(
                delivery.next_attempt_at if delivery.status is DeliveryStatus.PENDING else None
            ),
        )
    log.info(
        "webhook attempt",
        extra={
            "delivery_id": claim.delivery_id,
            "attempt": claim.number,
            "outcome": sent.outcome,
            "status_code": sent.status_code,
            "duration_ms": sent.duration_ms,
        },
    )
    return result


async def hand_on(runtime: WebhookRuntime, watch_id: int, defer: Defer) -> int | None:
    """Queue the job for the watch's next delivery: its oldest pending one due now, or,
    while the watch is paused, due by the pause's end (then queued for that time). Nothing
    while the watch has a request in flight (that request's job hands on when done) or is
    stopped. The delivery's id, or None when there is none.

    A delivery due later already has its job: each failed attempt queues its retry."""
    now = runtime.clock()
    async with runtime.session_factory() as session:
        watch = await session.get(Watch, watch_id)
        if (
            watch is None
            or watch.status is not WatchStatus.ACTIVE
            or watch.deleted_at is not None
            or (watch.sending_until is not None and watch.sending_until > now)
        ):
            return None
        start = max(now, watch.paused_until or now)
        row = (
            await session.execute(
                select(WebhookDelivery.id, WebhookDelivery.attempts)
                .where(
                    WebhookDelivery.watch_id == watch_id,
                    WebhookDelivery.status == DeliveryStatus.PENDING,
                    WebhookDelivery.next_attempt_at <= start,
                )
                .order_by(WebhookDelivery.id)
                .limit(1)
            )
        ).first()
    if row is None:
        return None
    delivery_id, attempts = row
    await defer(delivery_id, start if start > now else None, first=attempts == 0)
    return int(delivery_id)


async def deliver(
    runtime: WebhookRuntime, delivery_id: int, *, defer: Defer | None = None
) -> AttemptResult | None:
    """Make the delivery's next attempt if it is due; None when there was nothing to send
    (not due, its watch busy or paused, claimed by another job, already finished, or
    cancelled now).

    With `defer`, the job keeps the watch's deliveries moving: after a failed attempt
    with more to come it queues the next one for its time, a delivery that must wait
    keeps a job for then, and, unless another request of the watch is in flight, it
    hands the watch on to its next delivery (`hand_on`).
    """
    claim = await _claim(runtime, delivery_id)
    if claim is None or isinstance(claim, _Busy):
        return None
    if isinstance(claim, _NotSent):
        if defer is not None:
            if claim.due_at is not None:
                await defer(delivery_id, claim.due_at, first=claim.first)
            await hand_on(runtime, claim.watch_id, defer)
        return None
    sent = await _send(runtime, claim)
    result = await _record(runtime, claim, sent)
    if defer is not None:
        if result.next_attempt_at is not None:
            await defer(delivery_id, result.next_attempt_at, first=False)
        await hand_on(runtime, claim.watch_id, defer)
    return result
