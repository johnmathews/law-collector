"""The change feed: `GET /v1/changes?cursor=&start=&jurisdiction=&source=&class=&type=&work=`.

Every published change event in id order (docs/api.md §7.6). The cursor never repeats
or skips an event, even while runs publish:

- The database serialises event writers (the `change_event` trigger), so ids become
  visible in increasing order: once an id is visible, no lower id can appear later.
- Each page is read in one repeatable-read snapshot: the events after the cursor, and
  the highest event id that snapshot sees (`feed_end`). When the page holds everything
  after the cursor, `next_cursor` is that highest id, so a filtered reader moves past the
  events it does not match; else it is the page's last event. An event committed after
  the snapshot has a higher id, so the next page finds it.

W15 builds webhook payloads with `events_out` and matches subscriptions with
`ChangeFilters`, so a webhook delivers the same event objects as the feed.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from typing import Annotated, Literal

from fastapi import Depends, Query
from sqlalchemy import ColumnElement, and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from lawc.api.auth import ApiContext, api_context
from lawc.api.deletions import deleted_since
from lawc.api.metering import metered_router
from lawc.api.routes.works import (
    OF_CLASS,
    READ_PROBLEMS,
    class_filter,
    jurisdiction_filter,
    read_session,
    source_filter,
    source_keys,
)
from lawc.api.schemas.changes import (
    ChangeEvent,
    ChangePage,
    EventScope,
    ProvisionChange,
    StateChange,
    Withdrawal,
)
from lawc.api.schemas.common import (
    CHANGES_CURSOR,
    VersionRef,
    WorkRef,
    decode_cursor,
    encode_cursor,
    invalid,
    provenance_of,
    refuse_nul,
    utc,
)
from lawc.collectors.classes import class_of
from lawc.collectors.registry import Registry, UnknownSourceError
from lawc.db import models as db
from lawc.db.repository import expression_not_tombstoned, work_is_visible
from lawc.vocabulary import DocumentClass

router = metered_router(tags=["Changes"])
# After the key check: a NUL in any parameter is a 422 before a query runs.
router.dependencies.append(Depends(refuse_nul))
Context = Annotated[ApiContext, Depends(api_context)]


@dataclass(frozen=True, slots=True)
class ChangeFilters:
    """Which works' events a reader wants. Unset filters match every work."""

    jurisdiction: str | None = None
    source: str | None = None
    of_class: ColumnElement[bool] | None = None
    work_type: str | None = None
    work_id: int | None = None
    corrections: bool = True

    def conditions(self) -> list[ColumnElement[bool]]:
        """The filters as conditions on `work` and `source`."""
        found: list[ColumnElement[bool]] = []
        if self.jurisdiction is not None:
            found.append(db.Work.jurisdiction == self.jurisdiction)
        if self.source is not None:
            found.append(db.Source.key == self.source)
        if self.of_class is not None:
            found.append(self.of_class)
        if self.work_type is not None:
            found.append(db.Work.type == self.work_type)
        if self.work_id is not None:
            found.append(db.ChangeEvent.work_id == self.work_id)
        if not self.corrections:
            correction = db.ChangeEvent.details["correction"].as_boolean()
            found.append(correction.is_not(True))
        return found


async def events_after(
    session: AsyncSession, cursor: int, *, limit: int, filters: ChangeFilters
) -> list[db.ChangeEvent]:
    """Events with an id above `cursor` that match `filters`, in id order.

    `Repository.changes_after` with a `source` filter: events of a withdrawn work or
    version are left out, except the `withdrawn` event itself, with the Repository's
    shared tombstone filters.
    """
    query = (
        select(db.ChangeEvent)
        .join(db.Work, db.Work.id == db.ChangeEvent.work_id)
        .join(db.Source, db.Source.id == db.Work.source_id)
        .where(
            db.ChangeEvent.id > cursor,
            or_(
                db.ChangeEvent.kind == db.ChangeKind.WITHDRAWN,
                and_(
                    work_is_visible(db.Work.id),
                    or_(
                        db.ChangeEvent.expression_id.is_(None),
                        expression_not_tombstoned(db.ChangeEvent.expression_id),
                    ),
                ),
            ),
            *filters.conditions(),
        )
        .order_by(db.ChangeEvent.id)
        .limit(limit)
    )
    return list(await session.scalars(query))


async def feed_end(session: AsyncSession) -> int:
    """The highest event id the session's snapshot sees; 0 for an empty feed."""
    return int(await session.scalar(select(func.coalesce(func.max(db.ChangeEvent.id), 0))) or 0)


def _scope(event: db.ChangeEvent) -> EventScope:
    """What the event is about; the pipeline records it on every event."""
    scope: EventScope = event.details["scope"]
    return scope


def _provision(event: db.ChangeEvent, since: date | None) -> ProvisionChange | None:
    """The provision before and after; for `removed`, `details.path` is the old path."""
    details = event.details
    if _scope(event) != "provision":
        return None
    if event.kind is db.ChangeKind.REMOVED:
        return ProvisionChange(
            path=None,
            number=None,
            previous_path=details.get("path"),
            previous_number=details.get("number"),
            kind=details.get("provision_kind"),
            text_changed=None,
            similarity=None,
            deleted_by=None,
            deleted_since=None,
        )
    return ProvisionChange(
        path=details.get("path"),
        number=details.get("number"),
        previous_path=details.get("previous_path"),
        previous_number=details.get("previous_number"),
        kind=details.get("provision_kind"),
        text_changed=details.get("text_changed"),
        similarity=details.get("similarity"),
        deleted_by=details.get("deleted_by"),
        deleted_since=since,
    )


def work_class(registry: Registry, source_key: str, work: db.Work) -> DocumentClass | None:
    """The work's class. None as well for a source whose package is gone: its events stay in the
    feed, and nothing knows its classes any more."""
    try:
        config = registry.get(source_key).config
    except UnknownSourceError:
        return None
    return class_of(config, work.type, work.source_metadata)


def _state_change(event: db.ChangeEvent) -> StateChange | None:
    if event.kind is not db.ChangeKind.STATE_CHANGED:
        return None
    return StateChange(before=event.details["state_before"], after=event.details["state_after"])


async def events_out(
    session: AsyncSession, events: Sequence[db.ChangeEvent], registry: Registry
) -> list[ChangeEvent]:
    """The feed's (and a webhook's) objects for `events`, in the same order.

    A `withdrawn` event still names its work and version, which every other read leaves
    out: ids and dates only, so a client can delete its copies; no text, no provenance.
    """
    work_ids = {event.work_id for event in events}
    expression_ids = {event.expression_id for event in events if event.expression_id}
    works = {
        work.id: work
        for work in await session.scalars(select(db.Work).where(db.Work.id.in_(work_ids)))
    }
    keys = await source_keys(session, (work.source_id for work in works.values()))
    expressions = {
        expression.id: expression
        for expression in await session.scalars(
            select(db.Expression).where(db.Expression.id.in_(expression_ids))
        )
    }
    since = await deleted_since(session, events)
    out = []
    for event in events:
        work = works[event.work_id]
        key = keys[work.source_id]
        expression = expressions.get(event.expression_id) if event.expression_id else None
        withdrawn = event.kind is db.ChangeKind.WITHDRAWN
        out.append(
            ChangeEvent(
                id=event.id,
                cursor=encode_cursor(CHANGES_CURSOR, event.id),
                kind=event.kind,
                scope=_scope(event),
                recorded_at=utc(event.recorded_at),
                work=WorkRef.of(work, key, work_class(registry, key, work)),
                version=VersionRef.of(expression, event) if expression is not None else None,
                previous_version_id=event.previous_expression_id,
                provision=_provision(event, since.get(event.id)),
                change_class=event.details.get("change_class"),
                correction=bool(event.details.get("correction", False)),
                state_change=_state_change(event),
                withdrawal=(Withdrawal(reason=event.details["reason"]) if withdrawn else None),
                provenance=(
                    provenance_of(expression, registry.get(key).config)
                    if expression is not None and not withdrawn
                    else None
                ),
            )
        )
    return out


@router.get("/changes", summary="Read the change feed", responses=READ_PROBLEMS)
async def list_changes(
    context: Context,
    cursor: Annotated[
        str | None,
        Query(
            description="Where to continue: a `next_cursor`, or an event's `cursor` to resume "
            "right after it."
        ),
    ] = None,
    start: Annotated[
        Literal["earliest", "latest"] | None,
        Query(
            description="Without `cursor`: `earliest` (the default) starts at the first "
            "event; `latest` at the end of the feed, to follow only new events."
        ),
    ] = None,
    jurisdiction: Annotated[
        str | None, Query(description="Only events of works of this jurisdiction (`NL`).")
    ] = None,
    source: Annotated[
        str | None, Query(description="Only events of works from this source (`nl_bwb`).")
    ] = None,
    class_: Annotated[
        DocumentClass | None,
        Query(
            alias="class",
            description=f"Only events of works that are of this class now {OF_CLASS}",
        ),
    ] = None,
    type: Annotated[
        str | None, Query(description="Only events of works of this type (`wet`).")
    ] = None,
    work: Annotated[
        int | None, Query(ge=1, le=2**63 - 1, description="Only events of this work (its id).")
    ] = None,
    corrections: Annotated[
        bool,
        Query(
            description="`false` leaves out the events with `correction: true`: our text was "
            "corrected, and the law did not change."
        ),
    ] = True,
    limit: Annotated[int, Query(ge=1, le=1000, description="Events per page.")] = 100,
) -> ChangePage:
    """Published changes in the order they were published; append-only (§7.6)."""
    if cursor is not None and start is not None:
        invalid(
            "query.start",
            "not with `cursor`",
            "Send `cursor` to continue the feed, or `start` to begin it, not both.",
        )
    filters = ChangeFilters(
        jurisdiction=jurisdiction_filter(context, jurisdiction),
        source=source_filter(context, source),
        of_class=class_filter(context, class_),
        work_type=type,
        work_id=work,
        corrections=corrections,
    )
    after = decode_cursor(cursor, CHANGES_CURSOR) if cursor is not None else 0
    async with read_session(context) as session:
        if start == "latest":
            end = await feed_end(session)
            return ChangePage(
                data=[], has_more=False, next_cursor=encode_cursor(CHANGES_CURSOR, end)
            )
        events = await events_after(session, after, limit=limit + 1, filters=filters)
        # The same snapshot as the events: nothing committed since can be at or below it.
        end = await feed_end(session)
        if after > end:
            invalid(
                "query.cursor",
                "ahead of the feed",
                "The cursor is ahead of the feed: this deployment never issued it. Send back "
                "a `next_cursor` from /v1/changes unchanged, or leave `cursor` out to start "
                "from the first event.",
            )
        has_more = len(events) > limit
        events = events[:limit]
        # A full page continues after its last event. Otherwise the reader has seen every
        # match up to the snapshot's end, so it continues there, past events it filtered out.
        position = events[-1].id if has_more else end
        data = await events_out(session, events, context.registry)
    return ChangePage(
        data=data, has_more=has_more, next_cursor=encode_cursor(CHANGES_CURSOR, position)
    )
