"""The dispatcher: published change events become one delivery per matching watch.

It reads events after its own cursor, in id order, and writes the deliveries and the new
cursor in one transaction; only `publishable` runs have events, so a quarantined or held
run never reaches a watch.
"""

import asyncio
import json
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lawc.api.auth import revoke_key
from lawc.collectors.registry import RegisteredSource, Registry
from lawc.db.models import ChangeEvent, ChangeKind, RunVerdict
from lawc.db.models.webhooks import (
    DeliveryStatus,
    Watch,
    WebhookAttempt,
    WebhookDelivery,
    WebhookDispatchState,
)
from lawc.pipeline import Verdict
from lawc.pipeline.verdicts import RunReview
from lawc.webhooks import dispatch as dispatch_module
from lawc.webhooks.delivery import deliver
from lawc.webhooks.dispatch import FanOut, dispatch, fan_out
from lawc.webhooks.ids import new_endpoint_id
from lawc.webhooks.runtime import WebhookRuntime

if TYPE_CHECKING:
    from tests.webhooks.conftest import (
        CreateWatch,
        Deferred,
        MakeRuntime,
        MovingClock,
        PipelineHarness,
        Receiver,
        Rows,
        Seeder,
    )


async def _cursor(sessions: async_sessionmaker[AsyncSession]) -> int:
    async with sessions() as session:
        value = await session.scalar(select(WebhookDispatchState.last_event_id))
    return int(value or 0)


async def _deliveries(sessions: async_sessionmaker[AsyncSession]) -> list[tuple[int, int]]:
    async with sessions() as session:
        result = await session.execute(
            select(WebhookDelivery.watch_id, WebhookDelivery.change_event_id).order_by(
                WebhookDelivery.id
            )
        )
        return [(row.watch_id, row.change_event_id) for row in result]


async def _event_ids(sessions: async_sessionmaker[AsyncSession]) -> list[int]:
    async with sessions() as session:
        return list((await session.scalars(select(ChangeEvent.id).order_by(ChangeEvent.id))).all())


async def test_a_published_event_becomes_one_delivery_with_the_feeds_event(
    client: TestClient,
    headers: dict[str, str],
    seed: "Seeder",
    create_watch: "CreateWatch",
    runtime: WebhookRuntime,
    deferred: "Deferred",
    db_rows: "Rows",
) -> None:
    watch = await create_watch()
    await seed.toy({"native_id": "A"})
    [event_id] = await _event_ids(runtime.session_factory)

    summary = await dispatch(runtime, deferred)

    [delivery] = await db_rows(WebhookDelivery)
    assert summary.created == [delivery.id]
    assert deferred.ids() == [delivery.id]
    assert (delivery.watch_id, delivery.change_event_id) == (watch["id"], event_id)
    assert delivery.status is DeliveryStatus.PENDING and delivery.attempts == 0
    assert delivery.message_id.startswith("msg_") and "." not in delivery.message_id
    assert await _cursor(runtime.session_factory) == event_id

    payload = json.loads(delivery.payload)
    [feed_event] = client.get("/v1/changes", headers=headers).json()["data"]
    assert payload == {
        "type": "change.added",
        "timestamp": feed_event["recorded_at"],
        "watch_id": watch["id"],
        "data": feed_event,
    }
    # The payload is stored compact, exactly as it will be signed and sent.
    assert delivery.payload == json.dumps(payload, separators=(",", ":"), ensure_ascii=False)


async def test_a_delivery_carries_the_class_of_the_change(
    seed: "Seeder",
    create_watch: "CreateWatch",
    runtime: WebhookRuntime,
    deferred: "Deferred",
    db_rows: "Rows",
) -> None:
    await seed.toy({"native_id": "A", "articles": (("1", None, "De boete is € 100."),)})
    await dispatch(runtime, deferred)
    await create_watch()
    await seed.toy(
        {
            "native_id": "A",
            "version": "A@2",
            "valid_from": "2026-07-01",
            "articles": (("1", None, "De boete is € 200."),),
        }
    )
    await dispatch(runtime, deferred)
    [delivery] = await db_rows(WebhookDelivery)
    event = json.loads(delivery.payload)["data"]
    assert (event["kind"], event["change_class"]) == ("modified", "figures")


async def test_dispatching_again_creates_nothing_new(
    seed: "Seeder",
    create_watch: "CreateWatch",
    runtime: WebhookRuntime,
    deferred: "Deferred",
) -> None:
    await create_watch()
    await seed.toy({"native_id": "A"}, {"native_id": "B"})
    first = await dispatch(runtime, deferred)
    second = await dispatch(runtime, deferred)
    assert len(first.created) == 2 and second.created == []
    assert len(await _deliveries(runtime.session_factory)) == 2


async def test_a_crash_before_the_commit_loses_nothing_and_doubles_nothing(
    seed: "Seeder",
    create_watch: "CreateWatch",
    runtime: WebhookRuntime,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await create_watch()
    await seed.toy({"native_id": "A"}, {"native_id": "B"})
    events = await _event_ids(runtime.session_factory)

    original = dispatch_module._advance_cursor

    async def crash(*args: Any, **kwargs: Any) -> None:
        await original(*args, **kwargs)
        msg = "the worker died before the commit"
        raise RuntimeError(msg)

    monkeypatch.setattr(dispatch_module, "_advance_cursor", crash)
    with pytest.raises(RuntimeError, match="died"):
        await fan_out(runtime)
    # Deliveries and cursor move together: neither survived the crash.
    assert await _deliveries(runtime.session_factory) == []
    assert await _cursor(runtime.session_factory) == 0

    monkeypatch.setattr(dispatch_module, "_advance_cursor", original)
    await fan_out(runtime)
    assert [event for _, event in await _deliveries(runtime.session_factory)] == events


async def test_a_cursor_that_falls_behind_never_doubles_a_delivery(
    seed: "Seeder",
    create_watch: "CreateWatch",
    runtime: WebhookRuntime,
) -> None:
    await create_watch()
    await seed.toy({"native_id": "A"})
    await fan_out(runtime)
    # Say a restore or an operator moved the cursor back: the unique (watch, event) key
    # still keeps one delivery per event.
    async with runtime.session_factory.begin() as session:
        await session.execute(update(WebhookDispatchState).values(last_event_id=0))
    again = await fan_out(runtime)
    assert again.created == []
    assert len(await _deliveries(runtime.session_factory)) == 1


async def test_each_watch_gets_only_the_events_its_filters_match(
    seed: "Seeder",
    create_watch: "CreateWatch",
    runtime: WebhookRuntime,
) -> None:
    await seed.toy({"native_id": "A"})
    a_id = await seed.work_id("A")
    await fan_out(runtime)  # nothing watches yet; the cursor moves past A's event

    every = await create_watch()
    toy_only = await create_watch(jurisdiction="XX", source="toy_source")
    netherlands = await create_watch(jurisdiction="NL")
    work_a = await create_watch(work_ids=[a_id])
    other_type = await create_watch(type="no-such-type")

    await seed.toy(
        {"native_id": "A", "articles": [("1", None, "Nieuwe tekst.")], "version": "A@2"},
        {"native_id": "B"},
    )
    await fan_out(runtime)

    got: dict[int, list[int]] = {}
    async with runtime.session_factory() as session:
        result = await session.execute(
            select(WebhookDelivery.watch_id, ChangeEvent.work_id)
            .join(ChangeEvent, ChangeEvent.id == WebhookDelivery.change_event_id)
            .order_by(WebhookDelivery.id)
        )
        for watch_id, work_id in result:
            got.setdefault(watch_id, []).append(work_id)
    b_id = await seed.work_id("B")
    assert set(got[every["id"]]) == {a_id, b_id}
    assert got[toy_only["id"]] == got[every["id"]]
    assert netherlands["id"] not in got
    assert set(got[work_a["id"]]) == {a_id}
    assert other_type["id"] not in got


@pytest.mark.usefixtures("rulebook")
async def test_a_watch_on_a_class_gets_only_the_events_of_that_class(
    seed: "Seeder", create_watch: "CreateWatch", runtime: WebhookRuntime
) -> None:
    every = await create_watch()
    legislation = await create_watch(**{"class": "legislation"})
    guidance = await create_watch(**{"class": "guidance"})
    await seed.toy(
        {"native_id": "LAW", "type": "act"},
        {"native_id": "MANUAL", "type": "manual"},
        {"native_id": "NO-CLASS", "type": "besluit"},
    )
    # A withdrawn document still has its class: its event has to reach the same watches.
    await seed.toy(seed.withdrawal("MANUAL"))
    await fan_out(runtime)
    law, manual, other = [await seed.work_id(name) for name in ("LAW", "MANUAL", "NO-CLASS")]
    async with runtime.session_factory() as session:
        rows = await session.execute(
            select(WebhookDelivery.watch_id, ChangeEvent.work_id)
            .join(ChangeEvent, ChangeEvent.id == WebhookDelivery.change_event_id)
            .order_by(WebhookDelivery.id)
        )
        got = [(row.watch_id, row.work_id) for row in rows]
    assert [work for watch, work in got if watch == legislation["id"]] == [law]
    assert [work for watch, work in got if watch == guidance["id"]] == [manual]
    assert [work for watch, work in got if watch == every["id"]] == [law, other, manual]


@pytest.mark.usefixtures("rulebook")
async def test_the_cursor_goes_on_when_the_package_of_a_source_is_gone(
    seed: "Seeder",
    create_watch: "CreateWatch",
    make_runtime: "MakeRuntime",
    sources: dict[str, RegisteredSource],
    db_rows: "Rows",
) -> None:
    """One document of such a source would hold up every watch, whatever it follows."""
    others = Registry(source for source in sources.values() if source.key != "toy_source")
    runtime = make_runtime(registry=others)
    await create_watch(source="nl_bwb")
    await create_watch(**{"class": "guidance"})
    await seed.toy({"native_id": "M", "type": "manual"})
    assert await fan_out(runtime) == FanOut(created=[], cursor=1, events_read=1)
    every = await create_watch()
    await seed.toy(seed.withdrawal("M"))
    await fan_out(runtime)
    assert await _cursor(runtime.session_factory) == 2
    [delivery] = await db_rows(WebhookDelivery)
    assert delivery.watch_id == every["id"]
    assert json.loads(delivery.payload)["data"]["work"]["class"] is None


@pytest.mark.usefixtures("rulebook")
async def test_a_change_of_state_is_sent_as_the_feed_serves_it(
    client: TestClient,
    headers: dict[str, str],
    seed: "Seeder",
    create_watch: "CreateWatch",
    runtime: WebhookRuntime,
    db_rows: "Rows",
) -> None:
    await seed.toy({"native_id": "P", "type": "manual"})
    await fan_out(runtime)
    watch = await create_watch(**{"class": "guidance"})
    await seed.event(
        ChangeKind.STATE_CHANGED,
        "P",
        "P@1",
        state="no_longer_current",
        state_since="2027-01-11",
        page_url="https://rules.example.test/p",
        state_before=None,
        state_after="no_longer_current",
    )
    await fan_out(runtime)
    # What the version gets later changes neither: a reader of both sees one event.
    await seed.mark("P@1", page_url="https://rules.example.test/moved", state=None)

    [delivery] = await db_rows(WebhookDelivery)
    sent = json.loads(delivery.payload)
    served = client.get("/v1/changes", headers=headers).json()["data"][-1]
    assert sent == {
        "type": "change.state_changed",
        "timestamp": served["recorded_at"],
        "watch_id": watch["id"],
        "data": served,
    }
    assert sent["data"]["work"]["class"] == "guidance"
    assert sent["data"]["version"]["state"] == "no_longer_current"
    assert sent["data"]["version"]["page_url"] == "https://rules.example.test/p"
    assert sent["data"]["state_change"] == {"before": None, "after": "no_longer_current"}


async def test_a_new_watch_starts_after_the_dispatchers_cursor(
    seed: "Seeder",
    create_watch: "CreateWatch",
    runtime: WebhookRuntime,
) -> None:
    await seed.toy({"native_id": "A"})
    await fan_out(runtime)
    watch = await create_watch()
    await seed.toy({"native_id": "B"})
    await fan_out(runtime)
    [(watch_id, event_id)] = await _deliveries(runtime.session_factory)
    assert watch_id == watch["id"]
    assert event_id == (await _event_ids(runtime.session_factory))[-1]


async def test_with_no_watch_the_cursor_jumps_to_the_newest_event(
    seed: "Seeder", runtime: WebhookRuntime
) -> None:
    await seed.toy(*({"native_id": f"D{n}"} for n in range(5)))
    result = await fan_out(runtime, batch_size=2)
    assert result.created == []
    assert await _cursor(runtime.session_factory) == (await _event_ids(runtime.session_factory))[-1]


async def test_batches_walk_the_whole_backlog_in_order(
    seed: "Seeder", create_watch: "CreateWatch", runtime: WebhookRuntime
) -> None:
    await create_watch()
    await seed.toy(*({"native_id": f"D{n}"} for n in range(5)))
    result = await fan_out(runtime, batch_size=2)
    events = await _event_ids(runtime.session_factory)
    assert [event for _, event in await _deliveries(runtime.session_factory)] == events
    assert result.cursor == events[-1]


async def test_watch_creation_waits_for_a_running_dispatcher(
    seed: "Seeder",
    create_watch: "CreateWatch",
    runtime: WebhookRuntime,
) -> None:
    """A watch created while the dispatcher holds its cursor starts after the cursor the
    dispatcher commits, so no event slips between the two."""
    await seed.toy({"native_id": "A"})
    [event_id] = await _event_ids(runtime.session_factory)
    async with runtime.session_factory() as dispatcher:
        await dispatcher.execute(select(WebhookDispatchState).with_for_update())
        creating = asyncio.create_task(asyncio.to_thread(_sync_create, create_watch))
        await asyncio.sleep(0.5)
        assert not creating.done(), "watch creation did not wait for the dispatcher"
        await dispatcher.execute(update(WebhookDispatchState).values(last_event_id=event_id))
        await dispatcher.commit()
    watch = await asyncio.wait_for(creating, timeout=10)
    async with runtime.session_factory() as session:
        row = await session.get(Watch, watch["id"])
    assert row is not None and row.starts_after_event_id == event_id


def _sync_create(create_watch: "CreateWatch") -> dict[str, Any]:
    async def create() -> dict[str, Any]:
        return await create_watch()

    return asyncio.run(create())


async def test_deleted_disabled_and_revoked_watches_get_nothing(
    client: TestClient,
    headers: dict[str, str],
    other_headers: Callable[[], Awaitable[dict[str, str]]],
    seed: "Seeder",
    create_watch: "CreateWatch",
    runtime: WebhookRuntime,
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    deleted = await create_watch()
    assert client.delete(f"/v1/watches/{deleted['id']}", headers=headers).status_code == 204
    disabled = await create_watch()
    async with sessions.begin() as session:
        await session.execute(
            text(
                "UPDATE watch SET status = 'disabled', disabled_at = now(), "
                "disabled_reason = 'test' WHERE id = :id"
            ),
            {"id": disabled["id"]},
        )
    revoked_headers = await other_headers()
    revoked = await create_watch(headers=revoked_headers)
    prefix = revoked_headers["Authorization"].split("_")[1]
    async with sessions.begin() as session:
        assert await revoke_key(session, prefix) is not None
    alive = await create_watch()

    await seed.toy({"native_id": "A"})
    await fan_out(runtime)
    assert [watch for watch, _ in await _deliveries(runtime.session_factory)] == [alive["id"]]
    assert revoked["id"] != alive["id"]


async def test_a_withdrawal_is_sent_and_the_withdrawn_works_older_events_are_not(
    seed: "Seeder",
    create_watch: "CreateWatch",
    runtime: WebhookRuntime,
    db_rows: "Rows",
) -> None:
    await create_watch()
    await seed.toy({"native_id": "A"})
    await seed.toy(seed.withdrawal("A"))  # before the dispatcher ran
    await fan_out(runtime)
    [delivery] = await db_rows(WebhookDelivery)
    payload = json.loads(delivery.payload)
    assert payload["type"] == "change.withdrawn"
    assert payload["data"]["withdrawal"] == {"reason": "source_withdrawn"}


@pytest.mark.parametrize("verdict", [RunVerdict.QUARANTINED, RunVerdict.HELD])
async def test_a_run_that_is_not_publishable_triggers_no_delivery(
    seed: "Seeder",
    create_watch: "CreateWatch",
    runtime: WebhookRuntime,
    deferred: "Deferred",
    receiver: "Receiver",
    db_rows: "Rows",
    verdict: RunVerdict,
) -> None:
    """Acceptance (W15): a quarantined run triggers no delivery. Change events exist only
    for publishable runs, and deliveries come only from change events."""
    await create_watch()
    harness: PipelineHarness = seed.harness("toy_source")
    blocked = await harness.publish_items(harness.document("Q"), provider=_verdict(verdict))
    assert not blocked.published
    assert (await harness.the_run(blocked.run_id)).verdict == verdict

    summary = await dispatch(runtime, deferred)
    for delivery_id in deferred.ids():
        await deliver(runtime, delivery_id)
    assert summary.created == []
    assert await db_rows(WebhookDelivery) == []
    assert await db_rows(WebhookAttempt) == []
    assert receiver.requests == []

    # The control: the same document from a publishable run is delivered, once.
    published = await harness.publish_items(harness.document("Q"))
    assert published.published
    await dispatch(runtime, deferred)
    for delivery_id in deferred.ids():
        await deliver(runtime, delivery_id)
    assert len(await db_rows(WebhookDelivery)) == 1
    assert [json.loads(r.content)["type"] for r in receiver.requests] == ["change.added"]


class _Fixed:
    """A verdict provider that always gives one verdict (W10 stands in, in tests)."""

    def __init__(self, verdict: RunVerdict) -> None:
        self.verdict = verdict

    async def judge(self, review: RunReview) -> Verdict:
        return Verdict(self.verdict, "fixed by the test")


def _verdict(verdict: RunVerdict) -> _Fixed:
    return _Fixed(verdict)


async def test_each_run_queues_every_idle_watch_whose_jobs_were_lost(
    seed: "Seeder",
    create_watch: "CreateWatch",
    runtime: WebhookRuntime,
    deferred: "Deferred",
) -> None:
    """The safety net: deliveries whose jobs were never deferred (a crash between the
    commit and the defer) get one job per watch, for its oldest due delivery."""
    one, two = await create_watch(), await create_watch()
    await seed.toy({"native_id": "A"}, {"native_id": "B"})
    created = (await fan_out(runtime)).created  # the deliveries exist, but no job
    summary = await dispatch(runtime, deferred)
    assert summary.created == [] and summary.queued == 2
    async with runtime.session_factory() as session:
        rows = (await session.execute(select(WebhookDelivery.id, WebhookDelivery.watch_id))).all()
    oldest = {watch["id"]: min(d for d, w in rows if w == watch["id"]) for watch in (one, two)}
    assert sorted(deferred.ids()) == sorted(oldest.values())
    assert len(created) == 4
    assert summary.as_dict() == {
        "created": 0,
        "queued": 2,
        "cursor": await _cursor(runtime.session_factory),
        "events_read": 0,
    }


async def test_a_watch_with_a_request_in_flight_or_paused_is_not_queued(
    seed: "Seeder",
    create_watch: "CreateWatch",
    runtime: WebhookRuntime,
    deferred: "Deferred",
    moving_clock: "MovingClock",
) -> None:
    """Its request's job hands it on when done; a paused one waits for the pause's end."""
    sending, paused, idle = await create_watch(), await create_watch(), await create_watch()
    now = moving_clock()
    async with runtime.session_factory.begin() as session:
        await session.execute(
            update(Watch)
            .where(Watch.id == sending["id"])
            .values(sending_until=now + timedelta(minutes=1))
        )
        await session.execute(
            update(Watch)
            .where(Watch.id == paused["id"])
            .values(paused_until=now + timedelta(minutes=1))
        )
    await seed.toy({"native_id": "A"})
    await dispatch(runtime, deferred)

    async with runtime.session_factory() as session:
        by_watch = dict(
            (await session.execute(select(WebhookDelivery.watch_id, WebhookDelivery.id))).all()
        )
        waiting = await session.scalar(
            select(WebhookDelivery.next_attempt_at).where(WebhookDelivery.watch_id == paused["id"])
        )
    assert deferred.ids() == [by_watch[idle["id"]]]
    # The paused watch's new delivery is due at the end of its pause, not before.
    assert waiting is not None and waiting >= now + timedelta(minutes=1) - timedelta(seconds=1)
    # A lease or a pause that has run out no longer holds the watch back.
    moving_clock.advance(timedelta(minutes=2))
    deferred.clear()
    await dispatch(runtime, deferred)
    assert sorted(deferred.ids()) == sorted(by_watch.values())


async def _delivery_ids(sessions: async_sessionmaker[AsyncSession]) -> list[int]:
    async with sessions() as session:
        return list((await session.scalars(select(WebhookDelivery.id))).all())


async def _copies_of(sessions: async_sessionmaker[AsyncSession], watch_id: int, n: int) -> None:
    """`n` more catch-all watches of the same key, written directly (past the API's 25)."""
    async with sessions.begin() as session:
        model = await session.get(Watch, watch_id)
        assert model is not None
        session.add_all(
            Watch(
                api_key_id=model.api_key_id,
                endpoint_id=new_endpoint_id(),
                url=model.url,
                starts_after_event_id=model.starts_after_event_id,
            )
            for _ in range(n)
        )


async def test_a_batch_with_more_matches_than_one_statement_takes_is_written_whole(
    seed: "Seeder",
    create_watch: "CreateWatch",
    runtime: WebhookRuntime,
    deferred: "Deferred",
) -> None:
    """400 watches x 24 events = 9,600 deliveries: 67,200 values, past the 65,535 one
    Postgres statement takes. One INSERT for the batch failed on every run, the cursor
    never moved, and no watch got anything again."""
    watch = await create_watch()
    await _copies_of(runtime.session_factory, watch["id"], 399)
    await seed.toy(*({"native_id": f"D{n}"} for n in range(24)))
    events = await _event_ids(runtime.session_factory)

    summary = await dispatch(runtime, deferred)

    assert len(summary.created) == 400 * 24 == len(set(summary.created))
    assert len(await _delivery_ids(runtime.session_factory)) == 400 * 24
    assert await _cursor(runtime.session_factory) == events[-1]
    # One job per watch, for its oldest delivery: 400 jobs, not 9,600.
    assert summary.queued == 400
    oldest: dict[int, int] = {}
    async with runtime.session_factory() as session:
        for delivery_id, watch_id in await session.execute(
            select(WebhookDelivery.id, WebhookDelivery.watch_id).order_by(WebhookDelivery.id)
        ):
            oldest.setdefault(watch_id, delivery_id)
    assert sorted(deferred.ids()) == sorted(oldest.values())


async def test_a_batchs_insert_statements_share_its_transaction(
    seed: "Seeder",
    create_watch: "CreateWatch",
    runtime: WebhookRuntime,
    monkeypatch: pytest.MonkeyPatch,
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    """The batch's rows go in several statements, and a crash after them keeps none."""
    watches = [(await create_watch())["id"] for _ in range(3)]
    await seed.toy({"native_id": "A"}, {"native_id": "B"})
    monkeypatch.setattr(dispatch_module, "INSERT_ROWS", 2)

    inserts: list[str] = []
    engine = sessions.kw["bind"].sync_engine

    def count(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        if statement.lstrip().startswith("INSERT INTO webhook_delivery"):
            inserts.append(statement)

    event.listen(engine, "before_cursor_execute", count)
    original = dispatch_module._advance_cursor

    async def crash(*args: Any, **kwargs: Any) -> None:
        await original(*args, **kwargs)
        msg = "the worker died before the commit"
        raise RuntimeError(msg)

    try:
        monkeypatch.setattr(dispatch_module, "_advance_cursor", crash)
        with pytest.raises(RuntimeError, match="died"):
            await fan_out(runtime)
        assert len(inserts) == 3  # 3 watches x 2 events, 2 rows a statement
        assert await _deliveries(runtime.session_factory) == []
        assert await _cursor(runtime.session_factory) == 0

        monkeypatch.setattr(dispatch_module, "_advance_cursor", original)
        result = await fan_out(runtime)
    finally:
        event.remove(engine, "before_cursor_execute", count)
    assert len(result.created) == 6
    written = await _deliveries(runtime.session_factory)
    assert sorted(watch for watch, _ in written) == sorted(watches * 2)
