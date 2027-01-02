"""Read paths for client-facing code, and the fetch-state upsert.

`Repository` holds every read the API, exports and webhooks make. Each one leaves out
tombstoned works and expressions through the two shared filters below,
`work_is_visible` and `expression_is_visible`, so the exclusion has one definition. A
test lists every public read method and fails if a new one is not checked against a
tombstone. Code that builds its own queries for client-facing reads must use the same
filters. Writers (the pipeline, W6) query the models directly: they must see tombstoned
rows so they do not recreate them.

`FetchStateRepository` keeps the conditional-GET validators per URL (W4, W5).

docs/data-model.md states the rules these queries implement, `as_of` above all.
"""

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Literal

from sqlalchemy import (
    ColumnElement,
    Select,
    SQLColumnExpression,
    and_,
    case,
    exists,
    func,
    or_,
    select,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from lawc.db.models import (
    ChangeEvent,
    ChangeKind,
    Expression,
    ExpressionProvision,
    FetchOutcome,
    FetchState,
    IdentifierAlias,
    Provision,
    ProvisionVersion,
    Tombstone,
    UnappliedEffect,
    Work,
)
from lawc.vocabulary import ProvisionKind, ProvisionState

TimeAxis = Literal["validity", "efficacy"]
"""Which dates an `as_of` read compares: validity (the default) or efficacy."""


@dataclass(frozen=True, slots=True)
class ProvisionText:
    """One provision as an expression contains it: where it sits and what it says."""

    expression_id: int
    provision_id: int
    provision_version_id: int
    path: str
    ordinal: int
    language: str
    number: str | None
    heading: str | None
    text: str
    text_sha256: str
    kind: ProvisionKind | None = None
    extent: list[str] | None = None
    source_changed_on: date | None = None
    state: ProvisionState | None = None


# --- the shared tombstone filters ------------------------------------------------ #


def work_is_visible(work_id: SQLColumnExpression[int]) -> ColumnElement[bool]:
    """True where the work has no tombstone. Correlates to the enclosing query."""
    return ~exists().where(Tombstone.work_id == work_id)


def expression_not_tombstoned(expression_id: SQLColumnExpression[Any]) -> ColumnElement[bool]:
    """True where the expression itself has no tombstone (its work is not checked)."""
    return ~exists().where(Tombstone.expression_id == expression_id)


def expression_is_visible(
    expression_id: SQLColumnExpression[int], work_id: SQLColumnExpression[int]
) -> ColumnElement[bool]:
    """True where neither the expression nor its work has a tombstone."""
    return and_(work_is_visible(work_id), expression_not_tombstoned(expression_id))


def effect_is_visible() -> ColumnElement[bool]:
    """True for an unapplied amendment of a work that is served, and not tied to a version that
    has a tombstone."""
    return and_(
        work_is_visible(UnappliedEffect.work_id),
        or_(
            UnappliedEffect.expression_id.is_(None),
            expression_not_tombstoned(UnappliedEffect.expression_id),
        ),
    )


def newest_effects(effect: type[UnappliedEffect] = UnappliedEffect) -> list[ColumnElement[Any]]:
    """The order of unapplied amendments in an answer: seen last, then starting last, and those
    without a day after those. `ix_unapplied_effect_newest` has the same order."""
    return [effect.observed_at.desc(), effect.in_force_on.desc().nulls_last(), effect.id.desc()]


# --- helpers ----------------------------------------------------------------------- #


def _names_work(identifier: str, scheme: str | None) -> ColumnElement[bool]:
    """True for each work that `identifier` names: an alias, or (with no scheme) its native id."""
    aliases = select(IdentifierAlias.work_id).where(IdentifierAlias.value == identifier)
    if scheme is not None:
        return Work.id.in_(aliases.where(IdentifierAlias.scheme == scheme))
    return or_(Work.id.in_(aliases), Work.native_id == identifier)


def _interval(
    by: TimeAxis,
) -> tuple[SQLColumnExpression[date], SQLColumnExpression[date | None]]:
    """The start and exclusive end an `as_of` read compares, for the chosen axis."""
    if by == "validity":
        return Expression.valid_from, Expression.valid_to
    if by == "efficacy":
        # An undeclared efficacy bound is the validity bound.
        return (
            func.coalesce(Expression.efficacy_from, Expression.valid_from),
            func.coalesce(Expression.efficacy_to, Expression.valid_to),
        )
    msg = f"as_of compares 'validity' or 'efficacy' dates, not {by!r}"
    raise ValueError(msg)


def _provision_rows() -> Select[*tuple[Any, ...]]:
    """Provisions of visible expressions, as `ProvisionText` columns, in document order."""
    return (
        select(
            ExpressionProvision.expression_id,
            ExpressionProvision.provision_id,
            ExpressionProvision.provision_version_id,
            Provision.path,
            ExpressionProvision.ordinal,
            ExpressionProvision.language,
            ProvisionVersion.number,
            ProvisionVersion.heading,
            ProvisionVersion.text,
            ProvisionVersion.text_sha256,
            ExpressionProvision.kind,
            ExpressionProvision.extent,
            ExpressionProvision.source_changed_on,
            ExpressionProvision.state,
        )
        .select_from(ExpressionProvision)
        .join(Provision, Provision.id == ExpressionProvision.provision_id)
        .join(ProvisionVersion, ProvisionVersion.id == ExpressionProvision.provision_version_id)
        .join(Expression, Expression.id == ExpressionProvision.expression_id)
        .where(expression_is_visible(Expression.id, Expression.work_id))
        .order_by(ExpressionProvision.ordinal)
    )


class Repository:
    """Client-facing reads. None of them returns a tombstoned work or expression."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    # --- works ---

    async def get_work(self, work_id: int) -> Work | None:
        """The work with this id."""
        return await self._session.scalar(
            select(Work).where(Work.id == work_id, work_is_visible(Work.id))
        )

    async def resolve(self, identifier: str, scheme: str | None = None) -> list[Work]:
        """Every work `identifier` names, by id order: exact match, no format check (F23).

        Without `scheme`, both aliases and native ids match; with it, only aliases of
        that scheme do.
        """
        result = await self._session.scalars(
            select(Work)
            .where(_names_work(identifier, scheme), work_is_visible(Work.id))
            .order_by(Work.id)
        )
        return list(result.all())

    async def list_works(
        self,
        *,
        jurisdiction: str | None = None,
        work_type: str | None = None,
        after_id: int = 0,
        limit: int = 100,
    ) -> list[Work]:
        """Works in id order, optionally filtered, paged by the last id seen."""
        query = select(Work).where(Work.id > after_id, work_is_visible(Work.id))
        if jurisdiction is not None:
            query = query.where(Work.jurisdiction == jurisdiction)
        if work_type is not None:
            query = query.where(Work.type == work_type)
        result = await self._session.scalars(query.order_by(Work.id).limit(limit))
        return list(result.all())

    # --- expressions ---

    async def expressions_of(self, work_id: int, language: str | None = None) -> list[Expression]:
        """A work's expressions by language, then validity start, then observation."""
        query = select(Expression).where(
            Expression.work_id == work_id,
            expression_is_visible(Expression.id, Expression.work_id),
        )
        if language is not None:
            query = query.where(Expression.language == language)
        result = await self._session.scalars(
            query.order_by(
                Expression.language,
                Expression.valid_from,
                Expression.observed_at,
                Expression.id,
            )
        )
        return list(result.all())

    async def get_expression(self, expression_id: int) -> Expression | None:
        """The expression with this id."""
        return await self._session.scalar(
            select(Expression).where(
                Expression.id == expression_id,
                expression_is_visible(Expression.id, Expression.work_id),
            )
        )

    async def expression_as_of(
        self, work_id: int, on: date, language: str, *, by: TimeAxis = "validity"
    ) -> Expression | None:
        """The expression of `work_id` in `language` that holds on `on`.

        Intervals are half-open, `[from, to)`, and NULL `to` is open-ended. When several
        expressions hold, the latest start wins, then the latest `observed_at`, then the
        highest id (docs/data-model.md §4 explains why).
        """
        start, end = _interval(by)
        return await self._session.scalar(
            select(Expression)
            .where(
                Expression.work_id == work_id,
                Expression.language == language,
                expression_is_visible(Expression.id, Expression.work_id),
                start <= on,
                or_(end.is_(None), end > on),
            )
            .order_by(start.desc(), Expression.observed_at.desc(), Expression.id.desc())
            .limit(1)
        )

    # --- provisions ---

    async def provisions_of(self, expression_id: int) -> list[ProvisionText]:
        """An expression's provisions in document order."""
        rows = await self._session.execute(
            _provision_rows().where(ExpressionProvision.expression_id == expression_id)
        )
        return [ProvisionText(**row._asdict()) for row in rows]

    async def provision_as_of(
        self, work_id: int, path: str, on: date, language: str, *, by: TimeAxis = "validity"
    ) -> ProvisionText | None:
        """The provision at `path` in the expression `expression_as_of` picks."""
        expression = await self.expression_as_of(work_id, on, language, by=by)
        if expression is None:
            return None
        rows = await self._session.execute(
            _provision_rows().where(
                ExpressionProvision.expression_id == expression.id, Provision.path == path
            )
        )
        row = rows.first()
        return None if row is None else ProvisionText(**row._asdict())

    async def provision_versions(
        self, work_id: int, path: str, language: str | None = None
    ) -> list[ProvisionVersion]:
        """Each distinct text the provision at `path` has had, by language then validity.

        Only versions that a visible expression contains are listed, ordered by the
        earliest validity start among those expressions.
        """
        query = (
            select(ProvisionVersion)
            .join(Provision, Provision.id == ProvisionVersion.provision_id)
            .join(
                ExpressionProvision,
                ExpressionProvision.provision_version_id == ProvisionVersion.id,
            )
            .join(Expression, Expression.id == ExpressionProvision.expression_id)
            .where(
                Provision.work_id == work_id,
                Provision.path == path,
                expression_is_visible(Expression.id, Expression.work_id),
            )
            .group_by(ProvisionVersion.id)
        )
        if language is not None:
            query = query.where(ProvisionVersion.language == language)
        result = await self._session.scalars(
            query.order_by(
                ProvisionVersion.language, func.min(Expression.valid_from), ProvisionVersion.id
            )
        )
        return list(result.all())

    # --- change feed ---

    async def changes_after(
        self,
        cursor: int = 0,
        *,
        limit: int = 100,
        work_id: int | None = None,
        jurisdiction: str | None = None,
        work_type: str | None = None,
    ) -> list[ChangeEvent]:
        """Change events with an id above `cursor`, in id order.

        Events of a tombstoned work or expression are left out, except the `withdrawn`
        event itself: clients need it to delete their copies. Ids become visible in
        increasing order (a trigger serialises writers), so paging by the last id seen
        never skips an event.
        """
        query = (
            select(ChangeEvent)
            .join(Work, Work.id == ChangeEvent.work_id)
            .where(
                ChangeEvent.id > cursor,
                or_(
                    ChangeEvent.kind == ChangeKind.WITHDRAWN,
                    and_(
                        work_is_visible(Work.id),
                        or_(
                            ChangeEvent.expression_id.is_(None),
                            expression_not_tombstoned(ChangeEvent.expression_id),
                        ),
                    ),
                ),
            )
        )
        if work_id is not None:
            query = query.where(ChangeEvent.work_id == work_id)
        if jurisdiction is not None:
            query = query.where(Work.jurisdiction == jurisdiction)
        if work_type is not None:
            query = query.where(Work.type == work_type)
        result = await self._session.scalars(query.order_by(ChangeEvent.id).limit(limit))
        return list(result.all())

    # --- unapplied effects ---

    async def unapplied_effects_of(self, work_id: int, language: str) -> list[UnappliedEffect]:
        """Every amendment that the source has not put in the work's text in this language yet
        (F9), the newest first."""
        result = await self._session.scalars(
            select(UnappliedEffect)
            .where(
                UnappliedEffect.work_id == work_id,
                UnappliedEffect.language == language,
                effect_is_visible(),
            )
            .order_by(*newest_effects())
        )
        return list(result.all())

    # --- tombstone lookups: the only reads that see withdrawn items ---

    async def tombstone_for_work(self, work_id: int) -> Tombstone | None:
        """The work's tombstone, if it was withdrawn."""
        return await self._session.scalar(select(Tombstone).where(Tombstone.work_id == work_id))

    async def tombstone_for_expression(self, expression_id: int) -> Tombstone | None:
        """The tombstone hiding this expression: its work's first, else its own."""
        work_id = select(Expression.work_id).where(Expression.id == expression_id)
        return await self._session.scalar(
            select(Tombstone)
            .where(
                or_(
                    Tombstone.expression_id == expression_id,
                    Tombstone.work_id == work_id.scalar_subquery(),
                )
            )
            .order_by(Tombstone.work_id.is_(None))
            .limit(1)
        )

    async def tombstone_for_identifier(
        self, identifier: str, scheme: str | None = None
    ) -> Tombstone | None:
        """The tombstone of a withdrawn work that `identifier` names, as `resolve` matches.

        Lets the API answer 410 Gone, not 404, for a withdrawn work.
        """
        return await self._session.scalar(
            select(Tombstone)
            .join(Work, Work.id == Tombstone.work_id)
            .where(_names_work(identifier, scheme))
            .order_by(Tombstone.id)
            .limit(1)
        )


class FetchStateRepository:
    """The conditional-GET validators each source's URLs last answered with."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def fetch_state_for(self, source_id: int, url: str) -> FetchState | None:
        """What the last request for `url` returned, or None if it was never fetched."""
        return await self._session.scalar(
            select(FetchState)
            .where(FetchState.source_id == source_id, FetchState.url == url)
            .execution_options(populate_existing=True)
        )

    async def record_fetch(
        self,
        *,
        source_id: int,
        url: str,
        outcome: FetchOutcome,
        status: int | None,
        etag: str | None = None,
        last_modified: str | None = None,
        raw_sha256: str | None = None,
        fetched_at: datetime | None = None,
    ) -> FetchState:
        """Insert or update the state of `url` after a request, and return it.

        An `ok` outcome replaces `etag`, `last_modified` and `raw_sha256` with the values
        given, None included: a new body is the new truth. Any other outcome keeps the
        stored values where none is given, so a 304, a block or an error never loses
        the validators of the body already stored. A 304 that sends a new ETag replaces
        it. `fetched_at` defaults to the database's current time.
        """
        insert = pg_insert(FetchState).values(
            source_id=source_id,
            url=url,
            etag=etag,
            last_modified=last_modified,
            raw_sha256=raw_sha256,
            last_outcome=outcome,
            last_status=status,
            last_fetched_at=fetched_at if fetched_at is not None else func.now(),
        )
        new = insert.excluded
        body_replaced = new.last_outcome == FetchOutcome.OK

        def merged(column: str) -> ColumnElement[Any]:
            stored = FetchState.__table__.c[column]
            return case((body_replaced, new[column]), else_=func.coalesce(new[column], stored))

        upsert = insert.on_conflict_do_update(
            index_elements=[FetchState.source_id, FetchState.url],
            set_={
                "etag": merged("etag"),
                "last_modified": merged("last_modified"),
                "raw_sha256": merged("raw_sha256"),
                "last_outcome": new.last_outcome,
                "last_status": new.last_status,
                "last_fetched_at": new.last_fetched_at,
            },
        ).returning(FetchState)
        result = await self._session.scalars(upsert, execution_options={"populate_existing": True})
        return result.one()
