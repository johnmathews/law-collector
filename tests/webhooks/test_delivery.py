"""Delivery: the signed request, retries with jitter, disabling, and what a receiver sees."""

import asyncio
import base64
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from random import Random
from typing import TYPE_CHECKING

import httpx2
import pytest
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from fastapi.testclient import TestClient
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from standardwebhooks import WebhookAsymmetric
from standardwebhooks.webhooks import WebhookVerificationError

from lawc import __version__
from lawc.db.models.webhooks import DeliveryStatus, Watch, WebhookAttempt, WebhookDelivery
from lawc.webhooks import delivery as delivery_module
from lawc.webhooks.delivery import (
    LEASE,
    MAX_ATTEMPTS,
    RETRY_DELAYS,
    AttemptResult,
    deliver,
    retry_delay,
)
from lawc.webhooks.dispatch import dispatch
from lawc.webhooks.runtime import WebhookRuntime

if TYPE_CHECKING:
    from tests.webhooks.conftest import (
        CreateWatch,
        Deferred,
        FakeResolver,
        MakeRuntime,
        MovingClock,
        Receiver,
        Rows,
        Seeder,
    )


async def _one_delivery(
    seed: "Seeder", runtime: WebhookRuntime, deferred: "Deferred", native_id: str = "A"
) -> int:
    await seed.toy({"native_id": native_id})
    summary = await dispatch(runtime, deferred)
    [delivery_id] = summary.created
    return delivery_id


def _public_key(public_key: str) -> Ed25519PublicKey:
    return Ed25519PublicKey.from_public_bytes(base64.b64decode(public_key.removeprefix("whpk_")))


def _signature_holds(request: httpx2.Request, endpoint_id: str, public_key: str) -> bool:
    """Checks a request's `v2a` signature with the official library's signed-content hash,
    at the request's own timestamp (the verifier's five-minute window is checked
    separately, on a fresh request)."""
    timestamp = datetime.fromtimestamp(int(request.headers["webhook-timestamp"]), tz=UTC)
    digest = WebhookAsymmetric.signed_content_hash(
        endpoint_id, request.headers["webhook-id"], timestamp, request.content
    )
    version, _, encoded = request.headers["webhook-signature"].partition(",")
    assert version == "v2a"
    try:
        _public_key(public_key).verify(base64.b64decode(encoded), digest)
    except InvalidSignature:
        return False
    return True


async def test_the_official_verifier_accepts_a_delivery(
    seed: "Seeder",
    create_watch: "CreateWatch",
    runtime: WebhookRuntime,
    deferred: "Deferred",
    receiver: "Receiver",
) -> None:
    """Acceptance (W15): the official Standard Webhooks verifier accepts the signature."""
    watch = await create_watch()
    delivery_id = await _one_delivery(seed, runtime, deferred)
    result = await deliver(runtime, delivery_id)
    assert result is not None and result.outcome == "succeeded"

    [request] = receiver.requests
    verifier = WebhookAsymmetric(watch["endpoint_id"], [runtime.signing_key.public_key])
    event = verifier.verify(request.content, dict(request.headers))
    assert event["type"] == "change.added" and event["watch_id"] == watch["id"]
    # The watch's endpoint id is part of the signature: another watch's verifier refuses it.
    other = await create_watch()
    with pytest.raises(WebhookVerificationError):
        WebhookAsymmetric(other["endpoint_id"], [runtime.signing_key.public_key]).verify(
            request.content, dict(request.headers)
        )


async def test_the_request_is_a_standard_webhook_to_the_checked_address(
    seed: "Seeder",
    create_watch: "CreateWatch",
    runtime: WebhookRuntime,
    deferred: "Deferred",
    receiver: "Receiver",
    db_rows: "Rows",
    moving_clock: "MovingClock",
) -> None:
    await create_watch(url="https://hooks.example.com/law?team=7")
    delivery_id = await _one_delivery(seed, runtime, deferred)
    await deliver(runtime, delivery_id)

    [request] = receiver.requests
    [delivery] = await db_rows(WebhookDelivery)
    assert request.method == "POST"
    assert str(request.url) == "https://93.184.215.14/law?team=7"
    assert request.headers["host"] == "hooks.example.com"
    assert request.extensions["sni_hostname"] == "hooks.example.com"
    assert request.headers["content-type"] == "application/json"
    assert request.headers["user-agent"] == f"law-collector-webhooks/{__version__}"
    assert request.headers["webhook-id"] == delivery.message_id
    assert abs(int(request.headers["webhook-timestamp"]) - moving_clock().timestamp()) < 5
    assert request.content == delivery.payload.encode()
    assert "authorization" not in request.headers and "cookie" not in request.headers


async def test_a_receiver_that_fails_three_times_then_succeeds_gets_exactly_one_delivery(
    client: TestClient,
    headers: dict[str, str],
    seed: "Seeder",
    create_watch: "CreateWatch",
    runtime: WebhookRuntime,
    deferred: "Deferred",
    receiver: "Receiver",
    moving_clock: "MovingClock",
    db_rows: "Rows",
) -> None:
    """Acceptance (W15): fails three times, then succeeds: exactly one successful delivery,
    with the same `webhook-id` throughout."""
    watch = await create_watch()
    receiver.script = [500, 503, httpx2.ConnectError("connection refused")]
    delivery_id = await _one_delivery(seed, runtime, deferred)

    results: list[AttemptResult] = []
    while True:
        result = await deliver(runtime, delivery_id, defer=deferred)
        assert result is not None
        results.append(result)
        if result.next_attempt_at is None:
            break
        # Not due yet: a second job for the same delivery sends nothing.
        assert await deliver(runtime, delivery_id, defer=deferred) is None
        moving_clock.advance(result.next_attempt_at - moving_clock())

    assert [r.outcome for r in results] == ["failed", "failed", "failed", "succeeded"]
    assert [r.status_code for r in results] == [500, 503, None, 200]
    assert len(receiver.requests) == 4
    ids = {request.headers["webhook-id"] for request in receiver.requests}
    [delivery] = await db_rows(WebhookDelivery)
    assert ids == {delivery.message_id}
    timestamps = [int(request.headers["webhook-timestamp"]) for request in receiver.requests]
    assert timestamps == sorted(timestamps) and len(set(timestamps)) == 4
    assert len({request.content for request in receiver.requests}) == 1
    for request in receiver.requests:
        assert _signature_holds(request, watch["endpoint_id"], runtime.signing_key.public_key)

    assert delivery.status is DeliveryStatus.SUCCEEDED and delivery.attempts == 4
    attempts = await db_rows(WebhookAttempt)
    assert [(a.number, a.status_code, a.succeeded) for a in attempts] == [
        (1, 500, False),
        (2, 503, False),
        (3, None, False),
        (4, 200, True),
    ]
    assert "connect" in (attempts[2].error or "").lower()
    # Each failure deferred the next attempt for its due time, as a retry; the early
    # second job asked for the same one (the queueing lock makes it one job).
    retries = [(delivery_id, r.next_attempt_at) for r in results[:3]]
    assert deferred.jobs[1:] == [job for job in retries for _ in range(2)]
    assert deferred.first == [True] + [False] * 6

    # Nothing more is sent: not by a late job, nor by the next dispatcher run.
    moving_clock.advance(timedelta(days=4))
    assert await deliver(runtime, delivery_id) is None
    deferred.jobs.clear()
    await dispatch(runtime, deferred)
    assert deferred.jobs == []
    assert len(receiver.requests) == 4

    [row] = await db_rows(Watch)
    assert row.last_delivered_at is not None and row.status == "active"

    # The client sees it, attempt by attempt.
    page = client.get(f"/v1/watches/{watch['id']}/deliveries", headers=headers).json()
    [listed] = page["data"]
    assert listed["webhook_id"] == delivery.message_id
    assert listed["status"] == "succeeded"
    assert [a["status_code"] for a in listed["attempts"]] == [500, 503, None, 200]
    assert listed["event"]["kind"] == "added"


def test_the_retry_schedule_spans_about_three_days_with_jitter() -> None:
    nominal = [
        timedelta(seconds=5),
        timedelta(minutes=5),
        timedelta(minutes=30),
        timedelta(hours=2),
        timedelta(hours=5),
        timedelta(hours=10),
        timedelta(hours=14),
        timedelta(hours=20),
        timedelta(hours=24),
    ]
    assert list(RETRY_DELAYS) == nominal
    assert MAX_ATTEMPTS == len(nominal) + 1 == 10
    assert sum(nominal, timedelta()) == timedelta(hours=75, minutes=35, seconds=5)
    rng = Random(1)  # noqa: S311 (seeded jitter)
    seen: set[timedelta] = set()
    for _ in range(50):
        for done, base in enumerate(nominal, start=1):
            delay = retry_delay(done, rng)
            assert delay is not None
            assert base * 0.9 <= delay <= base * 1.1
            seen.add(delay)
    assert len(seen) > len(nominal)  # jittered, not fixed
    assert retry_delay(MAX_ATTEMPTS, rng) is None


async def test_retry_after_pushes_the_next_attempt_later_but_at_most_a_day(
    seed: "Seeder",
    create_watch: "CreateWatch",
    runtime: WebhookRuntime,
    deferred: "Deferred",
    receiver: "Receiver",
    moving_clock: "MovingClock",
) -> None:
    await create_watch()
    receiver.script = [
        httpx2.Response(429, headers={"Retry-After": "3600"}),
        httpx2.Response(503, headers={"Retry-After": "99999999"}),
        httpx2.Response(503, headers={"Retry-After": "1"}),
    ]
    delivery_id = await _one_delivery(seed, runtime, deferred)

    first = await deliver(runtime, delivery_id)
    assert first is not None and first.next_attempt_at is not None
    assert first.next_attempt_at - moving_clock() >= timedelta(seconds=3599)
    moving_clock.advance(first.next_attempt_at - moving_clock())

    second = await deliver(runtime, delivery_id)
    assert second is not None and second.next_attempt_at is not None
    assert timedelta(hours=23) < second.next_attempt_at - moving_clock() <= timedelta(hours=24)
    moving_clock.advance(second.next_attempt_at - moving_clock())

    # A Retry-After shorter than the schedule does not make it sooner.
    third = await deliver(runtime, delivery_id)
    assert third is not None and third.next_attempt_at is not None
    assert third.next_attempt_at - moving_clock() >= timedelta(minutes=27)


async def _fail_until_done(
    runtime: WebhookRuntime, delivery_id: int, moving_clock: "MovingClock"
) -> list[AttemptResult]:
    results = []
    while True:
        result = await deliver(runtime, delivery_id)
        assert result is not None
        results.append(result)
        if result.next_attempt_at is None:
            return results
        moving_clock.advance(result.next_attempt_at - moving_clock())


async def test_a_watch_that_fails_for_three_days_is_disabled(
    seed: "Seeder",
    create_watch: "CreateWatch",
    runtime: WebhookRuntime,
    deferred: "Deferred",
    receiver: "Receiver",
    moving_clock: "MovingClock",
    db_rows: "Rows",
) -> None:
    await create_watch()
    receiver.default = 500
    first = await _one_delivery(seed, runtime, deferred, "A")
    second = await _one_delivery(seed, runtime, deferred, "B")

    results = await _fail_until_done(runtime, first, moving_clock)
    assert len(results) == MAX_ATTEMPTS
    assert results[-1].delivery_status is DeliveryStatus.FAILED

    [watch] = await db_rows(Watch)
    assert watch.status == "disabled" and watch.disabled_at is not None
    assert "10" in (watch.disabled_reason or "") and "500" in (watch.disabled_reason or "")
    deliveries = {row.id: row for row in await db_rows(WebhookDelivery)}
    assert deliveries[first].status is DeliveryStatus.FAILED
    assert deliveries[second].status is DeliveryStatus.CANCELLED
    # A cancelled delivery is never sent again.
    requests = len(receiver.requests)
    moving_clock.advance(timedelta(days=1))
    assert await deliver(runtime, second) is None
    assert len(receiver.requests) == requests


async def test_one_failing_event_does_not_disable_a_watch_that_takes_others(
    seed: "Seeder",
    create_watch: "CreateWatch",
    runtime: WebhookRuntime,
    deferred: "Deferred",
    receiver: "Receiver",
    moving_clock: "MovingClock",
    db_rows: "Rows",
) -> None:
    await create_watch()
    poison = await _one_delivery(seed, runtime, deferred, "A")
    [poison_row] = await db_rows(WebhookDelivery)
    receiver.failing_ids.add(poison_row.message_id)
    first = await deliver(runtime, poison)
    assert first is not None and first.next_attempt_at is not None

    good = await _one_delivery(seed, runtime, deferred, "B")
    assert (await deliver(runtime, good)) is not None  # succeeds

    moving_clock.advance(first.next_attempt_at - moving_clock())
    results = await _fail_until_done(runtime, poison, moving_clock)
    assert results[-1].delivery_status is DeliveryStatus.FAILED
    [watch] = await db_rows(Watch)
    assert watch.status == "active"


async def test_410_gone_disables_the_watch_at_once(
    seed: "Seeder",
    create_watch: "CreateWatch",
    runtime: WebhookRuntime,
    deferred: "Deferred",
    receiver: "Receiver",
    db_rows: "Rows",
) -> None:
    await create_watch()
    receiver.script = [410]
    first = await _one_delivery(seed, runtime, deferred, "A")
    second = await _one_delivery(seed, runtime, deferred, "B")
    result = await deliver(runtime, first)
    assert result is not None
    assert (result.outcome, result.delivery_status, result.next_attempt_at) == (
        "failed",
        DeliveryStatus.FAILED,
        None,
    )
    [watch] = await db_rows(Watch)
    assert watch.status == "disabled" and "410" in (watch.disabled_reason or "")
    assert {row.id: row.status for row in await db_rows(WebhookDelivery)}[second] is (
        DeliveryStatus.CANCELLED
    )


async def test_a_redirect_is_not_followed(
    seed: "Seeder",
    create_watch: "CreateWatch",
    runtime: WebhookRuntime,
    deferred: "Deferred",
    receiver: "Receiver",
    db_rows: "Rows",
) -> None:
    await create_watch()
    receiver.script = [httpx2.Response(302, headers={"Location": "http://169.254.169.254/"})]
    result = await deliver(runtime, await _one_delivery(seed, runtime, deferred))
    assert result is not None and result.outcome == "failed" and result.status_code == 302
    assert len(receiver.requests) == 1
    [attempt] = await db_rows(WebhookAttempt)
    assert "redirect" in (attempt.error or "") and "not follow" in (attempt.error or "")


async def test_an_address_the_guard_refuses_is_a_failed_attempt_with_no_request(
    seed: "Seeder",
    create_watch: "CreateWatch",
    runtime: WebhookRuntime,
    deferred: "Deferred",
    receiver: "Receiver",
    resolver: "FakeResolver",
    db_rows: "Rows",
) -> None:
    await create_watch()
    resolver.answers["hooks.example.com"] = ["10.0.0.9"]
    result = await deliver(runtime, await _one_delivery(seed, runtime, deferred))
    assert result is not None and result.outcome == "refused" and result.status_code is None
    assert result.next_attempt_at is not None
    assert receiver.requests == []
    [attempt] = await db_rows(WebhookAttempt)
    assert "10.0.0.9" in (attempt.error or "") and not attempt.succeeded


async def test_a_timeout_is_a_failed_attempt(
    seed: "Seeder",
    create_watch: "CreateWatch",
    runtime: WebhookRuntime,
    deferred: "Deferred",
    receiver: "Receiver",
    db_rows: "Rows",
) -> None:
    await create_watch()
    receiver.script = [httpx2.ReadTimeout("slow")]
    result = await deliver(runtime, await _one_delivery(seed, runtime, deferred))
    assert result is not None and result.outcome == "failed"
    [attempt] = await db_rows(WebhookAttempt)
    assert "10 seconds" in (attempt.error or "")


class _Exploding(httpx2.AsyncByteStream):
    async def __aiter__(self) -> AsyncIterator[bytes]:
        msg = "the response body was read"
        raise AssertionError(msg)
        yield b""  # pragma: no cover - makes this an async generator


async def test_the_response_body_is_never_read(
    seed: "Seeder",
    create_watch: "CreateWatch",
    runtime: WebhookRuntime,
    deferred: "Deferred",
    receiver: "Receiver",
) -> None:
    await create_watch()
    receiver.script = [httpx2.Response(200, stream=_Exploding())]
    result = await deliver(runtime, await _one_delivery(seed, runtime, deferred))
    assert result is not None and result.outcome == "succeeded"


async def test_two_jobs_for_one_delivery_send_it_once(
    seed: "Seeder",
    create_watch: "CreateWatch",
    make_runtime: "MakeRuntime",
    deferred: "Deferred",
    receiver: "Receiver",
) -> None:
    gate = asyncio.Event()
    entered = asyncio.Event()

    async def slow(request: httpx2.Request) -> httpx2.Response:
        receiver.requests.append(request)
        entered.set()
        await gate.wait()
        return httpx2.Response(200)

    runtime = make_runtime(transport=httpx2.MockTransport(slow))
    await create_watch()
    delivery_id = await _one_delivery(seed, runtime, deferred)
    first = asyncio.create_task(deliver(runtime, delivery_id))
    await entered.wait()
    assert await deliver(runtime, delivery_id) is None  # claimed by the first
    gate.set()
    result = await first
    assert result is not None and result.outcome == "succeeded"
    assert len(receiver.requests) == 1


async def test_a_deleted_watchs_pending_delivery_is_cancelled_not_sent(
    client: TestClient,
    headers: dict[str, str],
    seed: "Seeder",
    create_watch: "CreateWatch",
    runtime: WebhookRuntime,
    deferred: "Deferred",
    receiver: "Receiver",
    db_rows: "Rows",
) -> None:
    watch = await create_watch()
    delivery_id = await _one_delivery(seed, runtime, deferred)
    assert client.delete(f"/v1/watches/{watch['id']}", headers=headers).status_code == 204
    assert await deliver(runtime, delivery_id) is None
    assert receiver.requests == []
    [delivery] = await db_rows(WebhookDelivery)
    assert delivery.status is DeliveryStatus.CANCELLED


async def test_the_deliveries_list_pages_newest_first_and_filters_by_status(
    client: TestClient,
    headers: dict[str, str],
    seed: "Seeder",
    create_watch: "CreateWatch",
    runtime: WebhookRuntime,
    deferred: "Deferred",
    receiver: "Receiver",
) -> None:
    watch = await create_watch()
    receiver.script = [500]
    ids = [await _one_delivery(seed, runtime, deferred, f"D{n}") for n in range(3)]
    for delivery_id in ids:
        await deliver(runtime, delivery_id)  # the first fails (pending), the others succeed

    path = f"/v1/watches/{watch['id']}/deliveries"
    first = client.get(path, params={"limit": 2}, headers=headers).json()
    assert [d["id"] for d in first["data"]] == [ids[2], ids[1]]
    assert first["has_more"] is True
    second = client.get(
        path, params={"limit": 2, "cursor": first["next_cursor"]}, headers=headers
    ).json()
    assert [d["id"] for d in second["data"]] == [ids[0]]
    assert second["has_more"] is False and second["next_cursor"] is None

    pending = client.get(path, params={"status": "pending"}, headers=headers).json()
    [only] = pending["data"]
    assert only["id"] == ids[0] and only["next_attempt_at"] is not None
    assert only["attempts"][0]["status_code"] == 500

    refused = client.get(path, params={"cursor": "bm9wZQ"}, headers=headers)
    assert refused.status_code == 422
    assert json.loads(refused.text)["errors"][0]["location"] == "query.cursor"


async def test_no_log_record_holds_the_private_key_or_a_payload(
    seed: "Seeder",
    create_watch: "CreateWatch",
    runtime: WebhookRuntime,
    deferred: "Deferred",
    caplog: pytest.LogCaptureFixture,
    db_rows: "Rows",
) -> None:
    caplog.set_level("DEBUG")
    await create_watch()
    await deliver(runtime, await _one_delivery(seed, runtime, deferred))
    [delivery] = await db_rows(WebhookDelivery)
    logged = "\n".join(f"{r.getMessage()} {r.__dict__}" for r in caplog.records)
    assert runtime.signing_key.secret not in logged
    assert delivery.payload not in logged


# --- nothing a client or receiver controls leaves a delivery stuck -------------------- #


async def test_an_internationalised_host_is_resolved_and_sent_in_its_ascii_form(
    seed: "Seeder",
    create_watch: "CreateWatch",
    runtime: WebhookRuntime,
    deferred: "Deferred",
    receiver: "Receiver",
    resolver: "FakeResolver",
) -> None:
    """`https://müller.de/hook` passed the URL check, but the request put the Unicode name
    in the `Host` header, which raised UnicodeEncodeError on every attempt: no attempt
    recorded, the delivery pending for ever."""
    await create_watch(url="https://müller.de/hook")
    # The Unicode name answers too, so only the request itself can fail on it.
    public = resolver.answers["hooks.example.com"]
    resolver.answers |= {"xn--mller-kva.de": public, "müller.de": public}
    result = await deliver(runtime, await _one_delivery(seed, runtime, deferred))

    assert result is not None and result.outcome == "succeeded"
    [request] = receiver.requests
    assert request.headers["host"] == "xn--mller-kva.de"
    assert request.extensions["sni_hostname"] == "xn--mller-kva.de"
    assert resolver.asked == ["xn--mller-kva.de"]


async def test_a_stored_url_whose_host_dns_cannot_carry_is_a_refused_attempt(
    seed: "Seeder",
    create_watch: "CreateWatch",
    runtime: WebhookRuntime,
    deferred: "Deferred",
    receiver: "Receiver",
    sessions: async_sessionmaker[AsyncSession],
    db_rows: "Rows",
) -> None:
    """A label over 63 characters: resolving it raised UnicodeError, which the guard did not
    catch. (Creating such a watch is refused now; this one was stored before.)"""
    watch = await create_watch()
    async with sessions.begin() as session:
        await session.execute(
            update(Watch)
            .where(Watch.id == watch["id"])
            .values(url=f"https://{'a' * 64}.example.com/hook")
        )
    result = await deliver(runtime, await _one_delivery(seed, runtime, deferred))

    assert result is not None and result.outcome == "refused"
    assert result.next_attempt_at is not None  # retried on the schedule, like any failure
    assert receiver.requests == []
    [attempt] = await db_rows(WebhookAttempt)
    assert "63" in (attempt.error or "")


async def test_a_retry_after_that_is_not_ascii_digits_is_ignored(
    seed: "Seeder",
    create_watch: "CreateWatch",
    runtime: WebhookRuntime,
    deferred: "Deferred",
    receiver: "Receiver",
    moving_clock: "MovingClock",
) -> None:
    """`Retry-After: ²`: `'²'.isdigit()` is true, `int('²')` raises ValueError."""
    await create_watch()
    receiver.script = [httpx2.Response(503, headers=[(b"Retry-After", b"\xb2")])]
    result = await deliver(runtime, await _one_delivery(seed, runtime, deferred))

    assert receiver.requests and result is not None
    assert (result.outcome, result.status_code) == ("failed", 503)
    assert result.next_attempt_at is not None
    # The schedule's 5 seconds (with jitter), not anything the header asked for.
    assert result.next_attempt_at - moving_clock() <= timedelta(seconds=6)


async def test_an_unforeseen_error_while_sending_is_a_recorded_failed_attempt(
    seed: "Seeder",
    create_watch: "CreateWatch",
    runtime: WebhookRuntime,
    deferred: "Deferred",
    receiver: "Receiver",
    db_rows: "Rows",
) -> None:
    await create_watch()
    receiver.script = [RuntimeError("request detail that must not be stored")]
    delivery_id = await _one_delivery(seed, runtime, deferred)
    deferred.jobs.clear()
    result = await deliver(runtime, delivery_id, defer=deferred)

    assert result is not None and result.outcome == "failed" and result.status_code is None
    assert result.delivery_status is DeliveryStatus.PENDING
    assert deferred.jobs == [(delivery_id, result.next_attempt_at)]
    [attempt] = await db_rows(WebhookAttempt)
    assert "RuntimeError" in (attempt.error or "")
    assert "detail" not in (attempt.error or "")


async def test_a_delivery_whose_attempts_are_all_used_is_failed_not_sent_again(
    seed: "Seeder",
    create_watch: "CreateWatch",
    runtime: WebhookRuntime,
    deferred: "Deferred",
    receiver: "Receiver",
    moving_clock: "MovingClock",
    monkeypatch: pytest.MonkeyPatch,
    db_rows: "Rows",
) -> None:
    """Each attempt is claimed, sent, and then never recorded (the database goes away, a
    worker dies): the claim must still stop after the tenth, and apply the disable rule."""
    await create_watch()
    delivery_id = await _one_delivery(seed, runtime, deferred)

    async def lost(*args: object, **kwargs: object) -> AttemptResult:
        msg = "the database went away"
        raise RuntimeError(msg)

    monkeypatch.setattr(delivery_module, "_record", lost)
    for _ in range(MAX_ATTEMPTS):
        with pytest.raises(RuntimeError, match="went away"):
            await deliver(runtime, delivery_id)
        moving_clock.advance(LEASE + timedelta(seconds=1))  # the lease runs out

    assert await deliver(runtime, delivery_id) is None
    assert len(receiver.requests) == MAX_ATTEMPTS
    [delivery] = await db_rows(WebhookDelivery)
    assert delivery.status is DeliveryStatus.FAILED and delivery.attempts == MAX_ATTEMPTS
    assert delivery.next_attempt_at is None and "10" in (delivery.reason or "")
    [watch] = await db_rows(Watch)
    assert watch.status == "disabled" and watch.disabled_reason
    moving_clock.advance(timedelta(days=1))
    assert await deliver(runtime, delivery_id) is None
    assert len(receiver.requests) == MAX_ATTEMPTS


# --- a work withdrawn since the event ---------------------------------------------- #


async def test_a_pending_delivery_of_a_work_withdrawn_since_is_cancelled_not_sent(
    seed: "Seeder",
    create_watch: "CreateWatch",
    runtime: WebhookRuntime,
    deferred: "Deferred",
    receiver: "Receiver",
    moving_clock: "MovingClock",
    db_rows: "Rows",
) -> None:
    """The feed stops serving a withdrawn work's events (F6); a delivery waiting to retry
    one must not go on sending its stored payload for days."""
    await create_watch()
    receiver.script = [500]
    added = await _one_delivery(seed, runtime, deferred, "A")
    first = await deliver(runtime, added)
    assert first is not None and first.next_attempt_at is not None

    await seed.toy(seed.withdrawal("A"))
    moving_clock.advance(first.next_attempt_at - moving_clock())
    assert await deliver(runtime, added) is None
    assert len(receiver.requests) == 1
    [row] = await db_rows(WebhookDelivery)
    assert row.status is DeliveryStatus.CANCELLED and row.next_attempt_at is None
    assert "withdrawn" in (row.reason or "")

    # The withdrawal itself is delivered.
    summary = await dispatch(runtime, deferred)
    [withdrawn] = summary.created
    result = await deliver(runtime, withdrawn)
    assert result is not None and result.outcome == "succeeded"
    assert json.loads(receiver.requests[-1].content)["type"] == "change.withdrawn"
