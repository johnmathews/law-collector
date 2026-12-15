"""Watches in the database: create, read and delete a key's watches, and read deliveries.

The routes (`lawc.api.routes.watches`) check the request and call these. Every read is
scoped to the caller's key: another key's watch, a deleted one and one that never
existed are all None, so the API answers them alike.

Creating a watch takes the dispatcher's cursor with `FOR SHARE` and starts the watch
after it (docs/webhooks.md §3): a running dispatcher holds the cursor `FOR UPDATE`, so the
watch waits for it to commit, and the next dispatcher waits for the watch. Every event
after `starts_after_event_id` is then matched against the new watch.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from lawc.db import models as db
from lawc.db.models.api import ApiKey
from lawc.db.models.webhooks import (
    DeliveryStatus,
    Watch,
    WebhookAttempt,
    WebhookDelivery,
)
from lawc.webhooks.dispatch import cursor_for_share
from lawc.webhooks.ids import new_endpoint_id
from lawc.webhooks.metrics import DELIVERIES_FINISHED

MAX_WATCHES_PER_KEY = 25


class WatchLimitError(Exception):
    """The key already has `MAX_WATCHES_PER_KEY` watches."""


@dataclass(frozen=True, slots=True)
class WatchSpec:
    """A checked request for a watch."""

    url: str
    description: str | None = None
    jurisdiction: str | None = None
    source_key: str | None = None
    work_type: str | None = None
    work_ids: tuple[int, ...] | None = None


@dataclass(frozen=True, slots=True)
class WorkCheck:
    """Work ids a watch may not name: no such work, or withdrawn."""

    unknown: list[int]
    withdrawn: list[int]


async def check_work_ids(session: AsyncSession, work_ids: Sequence[int]) -> WorkCheck:
    """Which of `work_ids` name no work, and which name a withdrawn one."""
    ids = sorted(set(work_ids))
    found = set(await session.scalars(select(db.Work.id).where(db.Work.id.in_(ids))))
    withdrawn = set(
        await session.scalars(select(db.Tombstone.work_id).where(db.Tombstone.work_id.in_(ids)))
    )
    return WorkCheck(
        unknown=[i for i in ids if i not in found],
        withdrawn=[i for i in ids if i in withdrawn],
    )


async def create_watch(session: AsyncSession, *, api_key_id: int, spec: WatchSpec) -> Watch:
    """A new watch for the key, starting after the dispatcher's cursor; not yet committed.

    Raises WatchLimitError when the key has its maximum. The key's row is locked (`FOR NO
    KEY UPDATE`) so two requests of one key cannot both take the last place.
    """
    await session.execute(
        select(ApiKey.id).where(ApiKey.id == api_key_id).with_for_update(key_share=True)
    )
    count = await session.scalar(
        select(func.count())
        .select_from(Watch)
        .where(Watch.api_key_id == api_key_id, Watch.deleted_at.is_(None))
    )
    if (count or 0) >= MAX_WATCHES_PER_KEY:
        raise WatchLimitError
    starts_after = await cursor_for_share(session)
    watch = Watch(
        api_key_id=api_key_id,
        endpoint_id=new_endpoint_id(),
        url=spec.url,
        description=spec.description,
        jurisdiction=spec.jurisdiction,
        source_key=spec.source_key,
        work_type=spec.work_type,
        work_ids=list(spec.work_ids) if spec.work_ids is not None else None,
        starts_after_event_id=starts_after,
    )
    session.add(watch)
    await session.flush()
    await session.refresh(watch)
    return watch


async def watches_of(session: AsyncSession, api_key_id: int) -> list[Watch]:
    """The key's watches, oldest first, deleted ones left out."""
    result = await session.scalars(
        select(Watch)
        .where(Watch.api_key_id == api_key_id, Watch.deleted_at.is_(None))
        .order_by(Watch.id)
    )
    return list(result.all())


async def watch_of(session: AsyncSession, api_key_id: int, watch_id: int) -> Watch | None:
    """The key's watch with this id; None for another key's, a deleted one, or none."""
    watch: Watch | None = await session.scalar(
        select(Watch).where(
            Watch.id == watch_id, Watch.api_key_id == api_key_id, Watch.deleted_at.is_(None)
        )
    )
    return watch


async def cancel_pending(
    session: AsyncSession, watch_id: int, *, now: datetime, reason: str, keep: int | None = None
) -> int:
    """Cancel the watch's pending deliveries (but `keep`); how many were cancelled."""
    query = (
        update(WebhookDelivery)
        .where(
            WebhookDelivery.watch_id == watch_id,
            WebhookDelivery.status == DeliveryStatus.PENDING,
        )
        .values(
            status=DeliveryStatus.CANCELLED,
            finished_at=now,
            next_attempt_at=None,
            reason=reason,
        )
        .returning(WebhookDelivery.id)
    )
    if keep is not None:
        query = query.where(WebhookDelivery.id != keep)
    cancelled = len((await session.scalars(query)).all())
    if cancelled:
        DELIVERIES_FINISHED.labels(status=DeliveryStatus.CANCELLED.value).inc(cancelled)
    return cancelled


async def delete_watch(
    session: AsyncSession, api_key_id: int, watch_id: int, *, now: datetime
) -> bool:
    """Delete the key's watch and cancel its pending deliveries; False when it has none."""
    watch = await session.scalar(
        select(Watch)
        .where(Watch.id == watch_id, Watch.api_key_id == api_key_id, Watch.deleted_at.is_(None))
        .with_for_update()
    )
    if watch is None:
        return False
    watch.deleted_at = now
    await cancel_pending(session, watch.id, now=now, reason="The watch was deleted.")
    return True


@dataclass(frozen=True, slots=True)
class DeliveryRow:
    """A delivery, the kind of its event, and its attempts."""

    delivery: WebhookDelivery
    kind: db.ChangeKind
    attempts: list[WebhookAttempt]


async def deliveries_of(
    session: AsyncSession,
    watch_id: int,
    *,
    before: int | None,
    status: DeliveryStatus | None,
    limit: int,
) -> list[DeliveryRow]:
    """The watch's deliveries with an id below `before`, newest first, with attempts."""
    query = (
        select(WebhookDelivery, db.ChangeEvent.kind)
        .join(db.ChangeEvent, db.ChangeEvent.id == WebhookDelivery.change_event_id)
        .where(WebhookDelivery.watch_id == watch_id)
        .order_by(WebhookDelivery.id.desc())
        .limit(limit)
    )
    if before is not None:
        query = query.where(WebhookDelivery.id < before)
    if status is not None:
        query = query.where(WebhookDelivery.status == status)
    rows = (await session.execute(query)).all()
    ids = [delivery.id for delivery, _ in rows]
    attempts: dict[int, list[WebhookAttempt]] = {delivery_id: [] for delivery_id in ids}
    if ids:
        for attempt in await session.scalars(
            select(WebhookAttempt)
            .where(WebhookAttempt.delivery_id.in_(ids))
            .order_by(WebhookAttempt.delivery_id, WebhookAttempt.number)
        ):
            attempts[attempt.delivery_id].append(attempt)
    return [
        DeliveryRow(delivery=delivery, kind=db.ChangeKind(kind), attempts=attempts[delivery.id])
        for delivery, kind in rows
    ]
