"""Watches in the database: create, read and delete a key's watches, and read deliveries.

Both routes that create watches, `/v1/watches` (`lawc.api.routes.watches`) and the web
app's `/app/api/watches` (`lawc.api.routes.account`), check the request with
`checked_spec` and `check_watch_works`, which raise `WatchRequestError` naming the field
at fault; each route answers it as a 422. Every read is scoped to the caller's key:
another key's watch, a deleted one and one that never existed are all None, so the API
answers them alike.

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

from lawc.collectors.registry import Registry, UnknownSourceError
from lawc.config import Settings
from lawc.db import models as db
from lawc.db.models.api import ApiKey
from lawc.db.models.webhooks import (
    DeliveryStatus,
    Watch,
    WebhookAttempt,
    WebhookDelivery,
)
from lawc.product import PRODUCT
from lawc.vocabulary import DocumentClass
from lawc.webhooks.dispatch import cursor_for_share
from lawc.webhooks.ids import new_endpoint_id
from lawc.webhooks.metrics import DELIVERIES_FINISHED
from lawc.webhooks.runtime import local_allowed
from lawc.webhooks.schemas import WatchCreate
from lawc.webhooks.targets import TargetRefusedError, check_url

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
    work_class: DocumentClass | None = None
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


class WatchRequestError(ValueError):
    """A watch request that is not accepted: where (`body.url`), what, and what to do."""

    def __init__(self, location: str, message: str, detail: str) -> None:
        super().__init__(detail)
        self.location = location
        self.message = message
        self.detail = detail


def _no_nul(location: str, name: str, value: str | None) -> None:
    if value is not None and "\x00" in value:
        raise WatchRequestError(
            location,
            "contains a NUL character",
            f"The field `{name}` contains a NUL character (\\u0000), which no URL, law or "
            "identifier holds. Remove it and send the request again.",
        )


def checked_spec(body: WatchCreate, *, settings: Settings, registry: Registry) -> WatchSpec:
    """The checked watch, or WatchRequestError naming the field at fault.

    The URL goes through the guard deliveries use (`lawc.webhooks.targets`); the
    jurisdiction and source must be ones that clients can see. Work ids are checked against
    the database by `check_watch_works`.
    """
    _no_nul("body.url", "url", body.url)
    _no_nul("body.description", "description", body.description)
    _no_nul("body.jurisdiction", "jurisdiction", body.jurisdiction)
    _no_nul("body.source", "source", body.source)
    _no_nul("body.type", "type", body.type)
    try:
        url = check_url(body.url, allow_http=local_allowed(settings))
    except TargetRefusedError as refused:
        raise WatchRequestError(
            "body.url", f"is not a URL {PRODUCT} sends webhooks to", str(refused)
        ) from None

    jurisdiction = body.jurisdiction.strip().upper() if body.jurisdiction is not None else None
    public = registry.public()
    known = sorted({source.config.jurisdiction for source in public})
    if jurisdiction is not None and jurisdiction not in known:
        raise WatchRequestError(
            "body.jurisdiction",
            f"is not a jurisdiction {PRODUCT} covers",
            f"{PRODUCT} has no source for the jurisdiction {body.jurisdiction!r}. Send "
            f"one of {', '.join(known)} (GET /v1/jurisdictions lists them), or leave it out.",
        )
    if body.source is not None:
        try:
            public.get(body.source)
        except UnknownSourceError:
            keys = sorted(public.keys())
            raise WatchRequestError(
                "body.source",
                f"is not a source {PRODUCT} has",
                f"{PRODUCT} has no source {body.source!r}. Send one of {', '.join(keys)} "
                "(GET /v1/sources lists them), or leave it out.",
            ) from None
    return WatchSpec(
        url=url,
        description=body.description,
        jurisdiction=jurisdiction,
        source_key=body.source,
        work_class=body.class_,
        work_type=body.type,
        work_ids=tuple(dict.fromkeys(body.work_ids)) if body.work_ids is not None else None,
    )


async def check_watch_works(session: AsyncSession, spec: WatchSpec) -> None:
    """Raise WatchRequestError when the spec names a work that does not exist or was
    withdrawn."""
    if spec.work_ids is None:
        return
    check = await check_work_ids(session, spec.work_ids)
    if check.unknown:
        missing = ", ".join(str(i) for i in check.unknown)
        raise WatchRequestError(
            "body.work_ids",
            f"names works {PRODUCT} does not have",
            f"{PRODUCT} has no work with the id {missing}. GET /v1/resolve finds a "
            "work's id from a source's identifier.",
        )
    if check.withdrawn:
        gone = ", ".join(str(i) for i in check.withdrawn)
        raise WatchRequestError(
            "body.work_ids",
            "names withdrawn works",
            f"The work {gone} was withdrawn, so it will not change again. Remove it "
            "from `work_ids`.",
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
        work_class=spec.work_class,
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
