"""One watch's slow or dead receiver never holds up another watch (docs/webhooks.md §4).

At most one request in flight per watch (an advisory lock and a lease on the watch), a
breaker that pauses a watch after five failed requests in a row, one job per watch
rather than per delivery, and an attempt that has 10 seconds in all.
"""

import asyncio
import time
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import TYPE_CHECKING

import httpx2
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lawc.api.auth import revoke_key
from lawc.config import Settings
from lawc.db.models.webhooks import DeliveryStatus, Watch, WebhookDelivery
from lawc.pipeline import PUBLISH_LOCK_CLASS
from lawc.runs.locking import RUN_LOCK_CLASS
from lawc.webhooks import delivery as delivery_module
from lawc.webhooks.delivery import deliver
from lawc.webhooks.dispatch import dispatch, fan_out
from lawc.webhooks.jobs import WEBHOOK_QUEUE
from lawc.webhooks.runtime import WebhookRuntime

if TYPE_CHECKING:
    from tests.webhooks.conftest import (
        CreateWatch,
        Deferred,
        FakeResolver,
        JobApp,
        MakeRuntime,
        MovingClock,
        QueueOn,
        Receiver,
        Rows,
        Seeder,
    )

RECEIVER_HOST = "hooks.example.com"  # conftest's receiver
RECEIVER_ADDRESS = "93.184.215.14"
DEAD_HOST = "dead.example.net"
DEAD_URL = f"https://{DEAD_HOST}/hook"
DEAD_ADDRESS = "93.184.215.15"
# docs/webhooks.md §4: the breaker opens after five failed requests in a row, for a minute.
BREAKER_AFTER = 5
FIRST_PAUSE = timedelta(minutes=1)


async def _deliveries(seed: "Seeder", runtime: WebhookRuntime, count: int) -> list[int]:
    """`count` new deliveries per watch, written by the dispatcher's fan-out (no jobs)."""
    await seed.toy(*({"native_id": f"D{n}"} for n in range(count)))
    return (await fan_out(runtime)).created


async def _watch(sessions: async_sessionmaker[AsyncSession], watch_id: int) -> Watch:
    async with sessions() as session:
        watch = await session.get(Watch, watch_id)
    assert watch is not None
    return watch


async def _by_id(db_rows: "Rows") -> dict[int, WebhookDelivery]:
    return {row.id: row for row in await db_rows(WebhookDelivery)}


async def _healthy_delivery(runtime: WebhookRuntime, watch_id: int) -> int:
    async with runtime.session_factory() as session:
        delivery_id = await session.scalar(
            select(WebhookDelivery.id).where(WebhookDelivery.watch_id == watch_id)
        )
    assert delivery_id is not None
    return int(delivery_id)


# --- a dead receiver, through the real worker ------------------------------------------ #


async def test_a_dead_receiver_does_not_hold_up_another_watchs_delivery(
    job_app: "JobApp",
    make_runtime: "MakeRuntime",
    resolver: "FakeResolver",
    seed: "Seeder",
    create_watch: "CreateWatch",
    queue_on: "QueueOn",
    db_rows: "Rows",
) -> None:
    """The gate's scenario, scaled down, through the real worker: a watch on a host that
    never answers has 13 delivery jobs queued ahead of a healthy watch's one (as a sweep,
    or retries falling due together, would queue them). With four webhook slots and
    nothing per watch, the dead host took all four for three rounds of timeouts before
    the healthy delivery was sent. Now the dead watch holds one slot, its other jobs find
    it busy and end at once, and the healthy delivery goes out without waiting."""
    timeout = 2.0
    in_flight = 0
    most_in_flight = 0
    healthy_sent_at: list[float] = []

    async def receivers(request: httpx2.Request) -> httpx2.Response:
        nonlocal in_flight, most_in_flight
        if request.headers["host"] == DEAD_HOST:
            in_flight += 1
            most_in_flight = max(most_in_flight, in_flight)
            try:
                await asyncio.Event().wait()  # never answers: the attempt times out
            finally:
                in_flight -= 1
        healthy_sent_at.append(time.monotonic())
        return httpx2.Response(200)

    resolver.answers[DEAD_HOST] = [DEAD_ADDRESS]
    runtime = make_runtime(transport=httpx2.MockTransport(receivers), timeout=timeout)

    # The healthy watch watches one work, H; the dead one everything. H's text changes
    # last, so the dead watch's 12 deliveries of D0..D11 come before the healthy one.
    await seed.toy({"native_id": "H"})
    await fan_out(runtime)  # no watch yet: the cursor moves past H's first event
    work_h = await seed.work_id("H")
    healthy = await create_watch(work_ids=[work_h])
    await create_watch(url=DEAD_URL)
    await seed.toy(*({"native_id": f"D{n}"} for n in range(12)))
    await seed.toy(
        {
            "native_id": "H",
            "version": "H@2",
            "valid_from": "2026-02-01",
            "articles": [("1", None, "Deze wet geldt voor niemand.")],
        }
    )

    created = (await fan_out(runtime)).created
    dead = [d for d in created if d != await _healthy_delivery(runtime, healthy["id"])]
    assert len(dead) == 13

    async with job_app(runtime) as app:
        queue = queue_on(app)
        for delivery_id in dead:  # a job for each, ahead of the healthy one
            await queue(delivery_id, None, first=True)
        await dispatch(runtime, queue)  # queues the healthy watch's delivery, last
        jobs = list(await app.job_manager.list_jobs_async(status="todo"))
        assert [job.task_kwargs["delivery_id"] for job in jobs][:13] == dead and len(jobs) == 14
        started = time.monotonic()
        await app.run_worker_async(
            concurrency=4,
            wait=False,
            install_signal_handlers=False,
            listen_notify=False,
            queues=[WEBHOOK_QUEUE],
        )

    assert len(healthy_sent_at) == 1, "the healthy watch's delivery was not sent"
    # Before the fix it waited three rounds of timeouts (about 6 s); now no dead attempt
    # at all. Less than one timeout leaves CI ample room.
    waited = healthy_sent_at[0] - started
    assert waited < timeout, (
        f"the healthy delivery waited {waited:.1f} s behind the dead receiver's backlog"
    )
    assert most_in_flight == 1, f"{most_in_flight} requests to one watch were in flight at once"
    [sent] = [row for row in await db_rows(WebhookDelivery) if row.watch_id == healthy["id"]]
    assert sent.status is DeliveryStatus.SUCCEEDED


# --- one request in flight per watch --------------------------------------------------- #


async def test_a_watch_with_a_request_in_flight_sends_nothing_else_and_uses_no_attempt(
    seed: "Seeder",
    create_watch: "CreateWatch",
    make_runtime: "MakeRuntime",
    deferred: "Deferred",
    receiver: "Receiver",
    moving_clock: "MovingClock",
    db_rows: "Rows",
) -> None:
    gate = asyncio.Event()
    entered = asyncio.Event()

    async def first_one_slow(request: httpx2.Request) -> httpx2.Response:
        receiver.requests.append(request)
        if len(receiver.requests) == 1:
            entered.set()
            await gate.wait()
        return httpx2.Response(200)

    runtime = make_runtime(transport=httpx2.MockTransport(first_one_slow))
    await create_watch()
    first, second = await _deliveries(seed, runtime, 2)

    sending = asyncio.create_task(deliver(runtime, first, defer=deferred))
    await entered.wait()
    # The second delivery's job finds the watch busy: nothing sent, no attempt counted,
    # and it stays due, for the first to hand the watch on to.
    assert await deliver(runtime, second, defer=deferred) is None
    assert len(receiver.requests) == 1
    waiting = (await _by_id(db_rows))[second]
    assert waiting.status is DeliveryStatus.PENDING and waiting.attempts == 0
    assert waiting.next_attempt_at is not None and waiting.next_attempt_at <= moving_clock()

    gate.set()
    result = await sending
    assert result is not None and result.outcome == "succeeded"
    # Done, the first job queues the watch's next due delivery: a first attempt.
    assert deferred.jobs == [(second, None)] and deferred.first == [True]
    result = await deliver(runtime, second, defer=deferred)
    assert result is not None and result.outcome == "succeeded" and result.number == 1
    assert len(receiver.requests) == 2


async def test_a_claim_that_finds_the_watch_lock_taken_sends_nothing(
    seed: "Seeder",
    create_watch: "CreateWatch",
    runtime: WebhookRuntime,
    receiver: "Receiver",
    sessions: async_sessionmaker[AsyncSession],
    db_rows: "Rows",
) -> None:
    """Another claim of the same watch is between its check and its lease: this one does
    not wait for it, and does not send."""
    watch = await create_watch()
    [delivery_id] = await _deliveries(seed, runtime, 1)
    lock = select(func.pg_advisory_xact_lock(delivery_module.WATCH_LOCK_CLASS, watch["id"]))
    async with sessions.begin() as holder:
        await holder.execute(lock)
        assert await asyncio.wait_for(deliver(runtime, delivery_id), timeout=5) is None
        assert receiver.requests == []
        assert (await _by_id(db_rows))[delivery_id].attempts == 0
    result = await deliver(runtime, delivery_id)  # released with the holder's transaction
    assert result is not None and result.outcome == "succeeded"


async def test_a_claim_that_finds_the_delivery_row_locked_sends_nothing(
    seed: "Seeder",
    create_watch: "CreateWatch",
    runtime: WebhookRuntime,
    receiver: "Receiver",
    sessions: async_sessionmaker[AsyncSession],
    deferred: "Deferred",
) -> None:
    """Another transaction holds the delivery's row: the claim skips it without waiting."""
    await create_watch()
    [delivery_id] = await _deliveries(seed, runtime, 1)
    async with sessions.begin() as holder:
        await holder.execute(
            select(WebhookDelivery.id).where(WebhookDelivery.id == delivery_id).with_for_update()
        )
        result = await asyncio.wait_for(deliver(runtime, delivery_id, defer=deferred), 5)
        assert result is None and receiver.requests == [] and deferred.jobs == []


async def test_a_due_delivery_of_a_paused_watch_waits_for_the_pause_without_an_attempt(
    seed: "Seeder",
    create_watch: "CreateWatch",
    runtime: WebhookRuntime,
    receiver: "Receiver",
    moving_clock: "MovingClock",
    sessions: async_sessionmaker[AsyncSession],
    deferred: "Deferred",
    db_rows: "Rows",
) -> None:
    """A delivery written as its watch was being paused (the dispatcher read the watch
    before the pause committed) is due, but the claim holds it to the pause's end."""
    watch = await create_watch()
    [delivery_id] = await _deliveries(seed, runtime, 1)
    until = moving_clock() + timedelta(minutes=3)
    async with sessions.begin() as session:
        await session.execute(
            text("UPDATE watch SET paused_until = :until WHERE id = :id"),
            {"until": until, "id": watch["id"]},
        )
    assert await deliver(runtime, delivery_id, defer=deferred) is None
    assert receiver.requests == []
    row = (await _by_id(db_rows))[delivery_id]
    assert (row.attempts, row.next_attempt_at) == (0, until)
    # It keeps a job for the pause's end, a first attempt still.
    assert deferred.jobs[0] == (delivery_id, until) and deferred.first[0] is True


async def test_a_revoked_keys_watch_has_every_pending_delivery_cancelled_at_once(
    seed: "Seeder",
    create_watch: "CreateWatch",
    other_headers: Callable[[], Awaitable[dict[str, str]]],
    runtime: WebhookRuntime,
    receiver: "Receiver",
    sessions: async_sessionmaker[AsyncSession],
    deferred: "Deferred",
    db_rows: "Rows",
) -> None:
    """With one job per watch, the first claim cancels the whole backlog: nothing would
    queue a job for each of the others."""
    headers = await other_headers()
    await create_watch(headers=headers)
    ids = await _deliveries(seed, runtime, 3)
    async with sessions.begin() as session:
        assert await revoke_key(session, headers["Authorization"].split("_")[1]) is not None
    assert await deliver(runtime, ids[0], defer=deferred) is None
    assert receiver.requests == [] and deferred.jobs == []
    rows = await _by_id(db_rows)
    assert {rows[d].status for d in ids} == {DeliveryStatus.CANCELLED}
    assert {rows[d].reason for d in ids} == {"The API key that created the watch was revoked."}


async def test_the_watch_lock_has_a_key_space_of_its_own(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    """Two-key advisory locks: the run lock's "lawc", the publish lock's "lawp", the
    change feed writer's hashtext('lawc'); the watch lock's "lawh" is none of them."""
    assert int.from_bytes(b"lawh", "big") == delivery_module.WATCH_LOCK_CLASS
    async with sessions() as session:
        feed_writer = await session.scalar(text("SELECT hashtext('lawc')"))
    assert delivery_module.WATCH_LOCK_CLASS not in {RUN_LOCK_CLASS, PUBLISH_LOCK_CLASS, feed_writer}


# --- the breaker ----------------------------------------------------------------------- #


async def test_the_breaker_pauses_a_watch_after_five_failures_and_a_success_closes_it(
    seed: "Seeder",
    create_watch: "CreateWatch",
    runtime: WebhookRuntime,
    deferred: "Deferred",
    receiver: "Receiver",
    moving_clock: "MovingClock",
    sessions: async_sessionmaker[AsyncSession],
    db_rows: "Rows",
) -> None:
    watch = await create_watch()
    receiver.default = 500
    ids = await _deliveries(seed, runtime, BREAKER_AFTER + 3)

    for delivery_id in ids[:BREAKER_AFTER]:
        result = await deliver(runtime, delivery_id, defer=deferred)
        assert result is not None and result.outcome == "failed"
    # Five failed requests in a row: the sixth delivery is not sent, and waits without
    # using an attempt.
    assert await deliver(runtime, ids[BREAKER_AFTER], defer=deferred) is None
    assert len(receiver.requests) == BREAKER_AFTER

    assert delivery_module.BREAKER_THRESHOLD == BREAKER_AFTER
    paused = await _watch(sessions, watch["id"])
    assert paused.consecutive_failures == BREAKER_AFTER
    assert paused.paused_until is not None
    pause = paused.paused_until - moving_clock()
    assert FIRST_PAUSE * 0.85 < pause <= FIRST_PAUSE * 1.1
    rows = await _by_id(db_rows)
    for delivery_id in ids:
        row = rows[delivery_id]
        assert row.next_attempt_at is not None and row.next_attempt_at >= paused.paused_until
    assert [rows[d].attempts for d in ids[BREAKER_AFTER:]] == [0, 0, 0]
    # Neither another job nor the dispatcher sends anything before the pause ends.
    deferred.clear()
    await dispatch(runtime, deferred)
    assert deferred.jobs == []
    assert await deliver(runtime, ids[BREAKER_AFTER + 1]) is None
    assert len(receiver.requests) == BREAKER_AFTER

    # The pause over, one request goes out, for the watch's oldest due delivery (the
    # first's retry); it fails, and the pause doubles.
    moving_clock.advance(pause + timedelta(seconds=1))
    await dispatch(runtime, deferred)
    assert deferred.ids() == [ids[0]] and deferred.first == [False]
    result = await deliver(runtime, ids[0], defer=deferred)
    assert result is not None and result.outcome == "failed" and result.number == 2
    again = await _watch(sessions, watch["id"])
    assert again.consecutive_failures == BREAKER_AFTER + 1 and again.paused_until is not None
    assert 2 * FIRST_PAUSE * 0.85 < again.paused_until - moving_clock() <= 2 * FIRST_PAUSE * 1.1

    # The receiver is back: after this pause, a success closes the breaker...
    receiver.default = 200
    moving_clock.advance(again.paused_until - moving_clock() + timedelta(seconds=1))
    deferred.clear()
    await dispatch(runtime, deferred)
    [probe] = deferred.ids()
    assert probe == ids[1]  # the oldest due: the first's next retry is not due yet
    result = await deliver(runtime, probe, defer=deferred)
    assert result is not None and result.outcome == "succeeded"
    closed = await _watch(sessions, watch["id"])
    assert (closed.consecutive_failures, closed.paused_until) == (0, None)
    # ...and the backlog flows again, each delivery handing the watch on to the next.
    while due := [d for d, at in deferred.jobs if at is None or at <= moving_clock()]:
        deferred.clear()
        for delivery_id in due:
            await deliver(runtime, delivery_id, defer=deferred)
    rows = await _by_id(db_rows)
    assert [rows[d].status for d in ids[1:]] == [DeliveryStatus.SUCCEEDED] * (len(ids) - 1)
    # The pauses used none of the waiting deliveries' attempts.
    assert [rows[d].attempts for d in ids[BREAKER_AFTER:]] == [1, 1, 1]
    assert rows[ids[0]].status is DeliveryStatus.PENDING and rows[ids[0]].attempts == 2


async def test_a_watch_whose_requests_keep_failing_is_still_disabled_after_its_retries(
    seed: "Seeder",
    create_watch: "CreateWatch",
    runtime: WebhookRuntime,
    deferred: "Deferred",
    receiver: "Receiver",
    moving_clock: "MovingClock",
    sessions: async_sessionmaker[AsyncSession],
    db_rows: "Rows",
) -> None:
    """A dead URL with a backlog: the pauses spread the attempts out but use none, so one
    of the oldest deliveries reaches its tenth attempt, and the watch is disabled, about
    three days (plus at most an hour a pause) after the first request."""
    watch = await create_watch()
    receiver.default = 503
    backlog = 30
    ids = await _deliveries(seed, runtime, backlog)
    start = moving_clock()

    for _ in range(400):
        deferred.clear()
        await dispatch(runtime, deferred)
        for delivery_id in deferred.ids():
            await deliver(runtime, delivery_id)
        current = await _watch(sessions, watch["id"])
        if current.status == "disabled":
            break
        # On to the next moment anything may be sent: the pause's end, or the next due.
        due = min(
            row.next_attempt_at
            for row in (await _by_id(db_rows)).values()
            if row.status is DeliveryStatus.PENDING and row.next_attempt_at is not None
        )
        moving_clock.advance(
            max(due, current.paused_until or due) - moving_clock() + timedelta(seconds=1)
        )

    disabled = await _watch(sessions, watch["id"])
    assert disabled.status == "disabled" and disabled.disabled_at is not None
    assert "10 attempts" in (disabled.disabled_reason or "")
    took = disabled.disabled_at - start
    # The schedule's 75 h 35 min, ±10% jitter, plus at most an hour a pause.
    assert timedelta(hours=66) < took < timedelta(hours=96), took
    rows = await _by_id(db_rows)
    # One of the oldest deliveries (the jitter decides which) used its ten attempts; the
    # rest were cancelled with the watch.
    [failed] = [row for row in rows.values() if row.status is DeliveryStatus.FAILED]
    assert failed.attempts == 10 and failed.id in ids[:5]
    assert {row.status for row in rows.values()} == {
        DeliveryStatus.FAILED,
        DeliveryStatus.CANCELLED,
    }
    # Without the breaker, each of the 30 deliveries would have made its ten attempts.
    assert len(receiver.requests) < backlog * 10 / 2


# --- one job per watch ----------------------------------------------------------------- #


async def test_the_dispatcher_queues_one_job_per_watch_for_its_oldest_due_delivery(
    seed: "Seeder",
    create_watch: "CreateWatch",
    runtime: WebhookRuntime,
    deferred: "Deferred",
) -> None:
    one, two = await create_watch(), await create_watch()
    await seed.toy(*({"native_id": f"E{n}"} for n in range(3)))
    summary = await dispatch(runtime, deferred)

    assert len(summary.created) == 6
    async with runtime.session_factory() as session:
        oldest = dict(
            (
                await session.execute(
                    select(WebhookDelivery.watch_id, func.min(WebhookDelivery.id)).group_by(
                        WebhookDelivery.watch_id
                    )
                )
            ).all()
        )
    assert sorted(deferred.ids()) == sorted([oldest[one["id"]], oldest[two["id"]]])
    assert deferred.first == [True, True]


# --- the timeout ----------------------------------------------------------------------- #


def test_an_attempt_has_ten_seconds_by_default() -> None:
    assert Settings(_env_file=None).webhook_timeout_seconds == 10.0


async def test_an_attempt_has_its_timeout_in_all_resolving_the_name_included(
    seed: "Seeder",
    create_watch: "CreateWatch",
    make_runtime: "MakeRuntime",
    db_rows: "Rows",
) -> None:
    """Slow DNS and a slow receiver, each within the timeout, together beyond it: the
    attempt gives up when the timeout is over, so a slot is never held longer."""
    timeout = 1.0
    answered: list[str] = []

    async def slow_dns(host: str, port: int) -> list[str]:
        await asyncio.sleep(0.7)
        return [RECEIVER_ADDRESS]

    async def slow_receiver(request: httpx2.Request) -> httpx2.Response:
        await asyncio.sleep(0.7)
        answered.append(str(request.url))
        return httpx2.Response(200)

    runtime = make_runtime(
        resolver=slow_dns, transport=httpx2.MockTransport(slow_receiver), timeout=timeout
    )
    await create_watch()
    [delivery_id] = await _deliveries(seed, runtime, 1)
    result = await deliver(runtime, delivery_id)

    assert result is not None and result.outcome == "failed" and result.status_code is None
    # Cut off before the receiver's answer. The clock would also count a busy machine's waits.
    assert answered == []
    assert result.error is not None and RECEIVER_HOST in result.error
    assert "timed out" in result.error and "within 1 second " in result.error


async def test_a_name_that_resolves_too_slowly_is_a_failed_attempt_that_says_so(
    seed: "Seeder",
    create_watch: "CreateWatch",
    make_runtime: "MakeRuntime",
) -> None:
    async def stuck_dns(host: str, port: int) -> list[str]:
        await asyncio.Event().wait()
        return [RECEIVER_ADDRESS]  # pragma: no cover - never answers

    runtime = make_runtime(resolver=stuck_dns, timeout=0.5)
    await create_watch()
    [delivery_id] = await _deliveries(seed, runtime, 1)
    result = await deliver(runtime, delivery_id)
    assert result is not None and result.outcome == "failed" and result.status_code is None
    assert result.error == (
        f"Resolving {RECEIVER_HOST} timed out: no address within 0.5 seconds, the time an "
        "attempt has in all."
    )
