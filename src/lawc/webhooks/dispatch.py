"""The dispatcher: published change events become one delivery per matching watch.

Runs once a minute (`lawc.webhooks.jobs`), in batches, each batch in one transaction
(docs/webhooks.md §3):

1. lock the cursor row (`webhook_dispatch_state`, `FOR UPDATE`): one dispatcher at a time,
   and a watch being created waits for it;
2. read the change events after the cursor, in id order. The database makes ids visible
   in increasing order, so no event can later appear at or below one already read;
3. match each event the feed still serves to the active watches of unrevoked keys;
4. write the deliveries (payload built once, with the feed's own event object), due at
   once or at the end of their watch's pause, in statements of at most `INSERT_ROWS`
   rows: one statement takes at most 65,535 bound values, and a batch can match far
   more rows than that allows; and
5. move the cursor to the last event read, in the same transaction: a crash loses all of
   them or none. The unique (watch, event) index makes a repeat harmless all the same.

Change events exist only for `publishable` runs (a database trigger), so a quarantined
or held run never reaches this code: W6's quarantine holds for webhooks with no check
here.

Then `dispatch` queues **one job per watch**: for each watch with a due delivery that is
neither sending (a request in flight) nor paused (its breaker open), a job for its
oldest due delivery. Each job hands the watch on to the next when it is done
(`lawc.webhooks.delivery.hand_on`), so a watch's backlog never fills the queue, and this
step is also the safety net: a delivery whose job was lost is sent within a minute.
"""

import json
import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

from sqlalchemy import and_, func, literal, or_, select, update
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from lawc.api.routes.changes import events_out
from lawc.collectors.classes import class_of
from lawc.db import models as db
from lawc.db.models.api import ApiKey
from lawc.db.models.webhooks import (
    DeliveryStatus,
    Watch,
    WatchStatus,
    WebhookDelivery,
    WebhookDispatchState,
)
from lawc.db.repository import expression_not_tombstoned, work_is_visible
from lawc.vocabulary import DocumentClass
from lawc.webhooks.ids import new_message_id
from lawc.webhooks.metrics import DELIVERIES_CREATED
from lawc.webhooks.runtime import WebhookRuntime

log = logging.getLogger("lawc.webhooks")

BATCH_SIZE = 500
MAX_BATCHES = 20
# Rows per INSERT: each binds 7 values, and libpq takes at most 65,535 in one statement.
INSERT_ROWS = 1000
# Watches queued per run: one job each.
QUEUE_LIMIT = 500
CURSOR_ROW = 1


class Defer(Protocol):
    """`await defer(delivery_id, at, first=...)`: queue a job for a delivery's attempt,
    due at `at` (None: now). `first` marks a first attempt, which starts ahead of
    retries."""

    async def __call__(self, delivery_id: int, at: datetime | None, *, first: bool) -> None: ...


# --- the cursor ---------------------------------------------------------------------- #


async def _ensure_cursor_row(session: AsyncSession) -> None:
    """Recreate the cursor row at the newest event, should it ever be missing."""
    await session.execute(
        pg_insert(WebhookDispatchState)
        .from_select(
            ["id", "last_event_id"],
            select(literal(CURSOR_ROW), func.coalesce(func.max(db.ChangeEvent.id), 0)),
        )
        .on_conflict_do_nothing()
    )


async def _cursor(session: AsyncSession, *, share: bool) -> int:
    query = select(WebhookDispatchState.last_event_id).where(WebhookDispatchState.id == CURSOR_ROW)
    locked = query.with_for_update(read=share)
    value = await session.scalar(locked)
    if value is None:
        await _ensure_cursor_row(session)
        value = await session.scalar(locked)
    return int(value or 0)


async def cursor_for_share(session: AsyncSession) -> int:
    """The cursor, locked `FOR SHARE` until the session's transaction ends (watch creation)."""
    return await _cursor(session, share=True)


async def _advance_cursor(session: AsyncSession, last_event_id: int, now: datetime) -> None:
    await session.execute(
        update(WebhookDispatchState)
        .where(WebhookDispatchState.id == CURSOR_ROW)
        .values(last_event_id=last_event_id, updated_at=now)
    )


# --- one batch ----------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class _Target:
    """An active watch, as the matcher needs it."""

    id: int
    starts_after: int
    jurisdiction: str | None
    source_key: str | None
    work_class: DocumentClass | None
    work_type: str | None
    work_ids: frozenset[int] | None
    # The end of the watch's pause (its breaker open), if any: new deliveries wait for it.
    paused_until: datetime | None = None

    def matches(
        self,
        event: db.ChangeEvent,
        work: db.Work,
        source_key: str,
        work_class: DocumentClass | None,
    ) -> bool:
        return (
            event.id > self.starts_after
            and (self.jurisdiction is None or self.jurisdiction == work.jurisdiction)
            and (self.source_key is None or self.source_key == source_key)
            and (self.work_class is None or self.work_class == work_class)
            and (self.work_type is None or self.work_type == work.type)
            and (self.work_ids is None or event.work_id in self.work_ids)
        )


async def _active_watches(session: AsyncSession) -> list[_Target]:
    rows = await session.scalars(
        select(Watch)
        .join(ApiKey, ApiKey.id == Watch.api_key_id)
        .where(
            Watch.deleted_at.is_(None),
            Watch.status == WatchStatus.ACTIVE,
            ApiKey.revoked_at.is_(None),
        )
        .order_by(Watch.id)
    )
    return [
        _Target(
            id=watch.id,
            starts_after=watch.starts_after_event_id,
            jurisdiction=watch.jurisdiction,
            source_key=watch.source_key,
            work_class=watch.work_class,
            work_type=watch.work_type,
            work_ids=frozenset(watch.work_ids) if watch.work_ids is not None else None,
            paused_until=watch.paused_until,
        )
        for watch in rows
    ]


async def served_events(session: AsyncSession, event_ids: Sequence[int]) -> set[int]:
    """The events the change feed still serves: all but those of a work or version
    withdrawn since, whose `withdrawn` event alone stays (the feed's rule, F6). Delivery
    checks it again before each attempt."""
    result = await session.scalars(
        select(db.ChangeEvent.id).where(
            db.ChangeEvent.id.in_(event_ids),
            or_(
                db.ChangeEvent.kind == db.ChangeKind.WITHDRAWN,
                and_(
                    work_is_visible(db.ChangeEvent.work_id),
                    or_(
                        db.ChangeEvent.expression_id.is_(None),
                        expression_not_tombstoned(db.ChangeEvent.expression_id),
                    ),
                ),
            ),
        )
    )
    return set(result.all())


def payload_text(event: dict[str, Any], *, watch_id: int) -> str:
    """The delivery's body: the Standard Webhooks envelope around the feed's event, compact."""
    envelope = {
        "type": f"change.{event['kind']}",
        "timestamp": event["recorded_at"],
        "watch_id": watch_id,
        "data": event,
    }
    return json.dumps(envelope, separators=(",", ":"), ensure_ascii=False)


@dataclass(frozen=True, slots=True)
class _Batch:
    created: list[int]
    cursor: int
    events_read: int


async def _one_batch(runtime: WebhookRuntime, batch_size: int) -> _Batch:
    now = runtime.clock()
    async with runtime.session_factory.begin() as session:
        cursor = await _cursor(session, share=False)
        events = list(
            await session.scalars(
                select(db.ChangeEvent)
                .where(db.ChangeEvent.id > cursor)
                .order_by(db.ChangeEvent.id)
                .limit(batch_size)
            )
        )
        if not events:
            return _Batch(created=[], cursor=cursor, events_read=0)
        watches = await _active_watches(session)
        if not watches:
            # Nothing to match: jump to the newest event, so a watch created later never
            # inherits a backlog.
            newest = int(await session.scalar(select(func.max(db.ChangeEvent.id))) or cursor)
            await _advance_cursor(session, newest, now)
            return _Batch(created=[], cursor=newest, events_read=len(events))

        served = await served_events(session, [event.id for event in events])
        work_ids = {event.work_id for event in events if event.id in served}
        works = {
            work.id: work
            for work in await session.scalars(select(db.Work).where(db.Work.id.in_(work_ids)))
        }
        source_ids = {work.source_id for work in works.values()}
        keys: dict[int, str] = {
            source_id: key
            for source_id, key in await session.execute(
                select(db.Source.id, db.Source.key).where(db.Source.id.in_(source_ids))
            )
        }
        classes = {
            work.id: class_of(
                runtime.registry.get(keys[work.source_id]).config, work.type, work.source_metadata
            )
            for work in works.values()
        }
        pairs: list[tuple[_Target, db.ChangeEvent]] = []
        for event in events:
            if event.id not in served:
                continue
            work = works[event.work_id]
            pairs.extend(
                (watch, event)
                for watch in watches
                if watch.matches(event, work, keys[work.source_id], classes[work.id])
            )

        created: list[int] = []
        if pairs:
            matched = list({event.id: event for _, event in pairs}.values())
            objects = await events_out(session, matched, runtime.registry)
            bodies = {item.id: item.model_dump(mode="json") for item in objects}
            rows = [
                {
                    "watch_id": watch.id,
                    "change_event_id": event.id,
                    "message_id": new_message_id(),
                    "payload": payload_text(bodies[event.id], watch_id=watch.id),
                    "status": DeliveryStatus.PENDING,
                    # A paused watch's new deliveries wait for the pause's end too.
                    "next_attempt_at": max(now, watch.paused_until or now),
                    "created_at": now,
                }
                for watch, event in pairs
            ]
            for start in range(0, len(rows), INSERT_ROWS):
                result = await session.scalars(
                    pg_insert(WebhookDelivery)
                    .values(rows[start : start + INSERT_ROWS])
                    .on_conflict_do_nothing(
                        index_elements=[WebhookDelivery.watch_id, WebhookDelivery.change_event_id]
                    )
                    .returning(WebhookDelivery.id)
                )
                created.extend(result.all())
            created.sort()
        last = events[-1].id
        await _advance_cursor(session, last, now)
    DELIVERIES_CREATED.inc(len(created))
    return _Batch(created=created, cursor=last, events_read=len(events))


@dataclass(frozen=True, slots=True)
class FanOut:
    """What a fan-out did: the deliveries it created and where the cursor ended."""

    created: list[int] = field(default_factory=list)
    cursor: int = 0
    events_read: int = 0


async def fan_out(
    runtime: WebhookRuntime, *, batch_size: int = BATCH_SIZE, max_batches: int = MAX_BATCHES
) -> FanOut:
    """Match the events after the cursor to watches, batch by batch, until none are left
    (or `max_batches` ran: the next run goes on from there)."""
    created: list[int] = []
    read = 0
    cursor = 0
    for _ in range(max_batches):
        batch = await _one_batch(runtime, batch_size)
        created.extend(batch.created)
        read += batch.events_read
        cursor = batch.cursor
        if batch.events_read < batch_size:
            break
    return FanOut(created=created, cursor=cursor, events_read=read)


@dataclass(frozen=True, slots=True)
class _Next:
    """A watch's next delivery to send."""

    delivery_id: int
    first: bool


async def next_per_watch(runtime: WebhookRuntime, *, limit: int = QUEUE_LIMIT) -> list[_Next]:
    """For each watch with a due pending delivery that is neither sending nor paused, its
    oldest due delivery (by id: event order); at most `limit` watches, the lowest ids
    first. Stopped watches are included, so their deliveries' claims cancel them."""
    now = runtime.clock()
    async with runtime.session_factory() as session:
        rows = await session.execute(
            select(WebhookDelivery.id, WebhookDelivery.attempts)
            .join(Watch, Watch.id == WebhookDelivery.watch_id)
            .where(
                WebhookDelivery.status == DeliveryStatus.PENDING,
                WebhookDelivery.next_attempt_at <= now,
                or_(Watch.sending_until.is_(None), Watch.sending_until <= now),
                or_(Watch.paused_until.is_(None), Watch.paused_until <= now),
            )
            .ext(distinct_on(WebhookDelivery.watch_id))
            .order_by(WebhookDelivery.watch_id, WebhookDelivery.id)
            .limit(limit)
        )
        return [_Next(delivery_id=row.id, first=row.attempts == 0) for row in rows]


@dataclass(frozen=True, slots=True)
class DispatchSummary:
    """One dispatcher run: deliveries created, watches queued (one job each), the cursor."""

    created: list[int]
    queued: int
    cursor: int
    events_read: int

    def as_dict(self) -> dict[str, int]:
        return {
            "created": len(self.created),
            "queued": self.queued,
            "cursor": self.cursor,
            "events_read": self.events_read,
        }


async def dispatch(runtime: WebhookRuntime, defer: Defer) -> DispatchSummary:
    """Fan out new events, then queue one job per watch with a due delivery (its oldest),
    unless the watch is sending or paused."""
    result = await fan_out(runtime)
    queued = await next_per_watch(runtime)
    for item in queued:
        await defer(item.delivery_id, None, first=item.first)
    if result.created or queued:
        log.info(
            "webhooks dispatched",
            extra={
                "deliveries_created": len(result.created),
                "watches_queued": len(queued),
                "cursor": result.cursor,
            },
        )
    return DispatchSummary(
        created=result.created,
        queued=len(queued),
        cursor=result.cursor,
        events_read=result.events_read,
    )
