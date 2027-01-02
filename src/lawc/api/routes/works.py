"""Works: find one, list them, read one as of a date, its versions, a provision, a diff.

- `GET /v1/resolve?id=&scheme=`: the works an identifier names.
- `GET /v1/works`: works by id, paged, filtered by jurisdiction, source, class, type, title
  words (`q`), a date they are in force on, language, and the kinds of provisions, the extent
  and the state of the version in force.
- `GET /v1/works/{id}?as_of=&lang=`: the text valid on a date.
- `GET /v1/works/{id}/versions?lang=`: every version still served.
- `GET /v1/works/{id}/provisions/{path}?as_of=&lang=`: one provision.
- `GET /v1/works/{id}/diff?from=&to=&lang=`: what changed between two dates.

docs/api.md §7.2 to §7.5 describe them. This module also holds what the other law
endpoints share: the problem types of a work, "today" in a jurisdiction, the
version-on-a-date rule as SQL, read-only sessions with their time limit, and the batch
loaders that turn rows into response objects (each one query for a whole page). Every
query here leaves out tombstoned works and versions with the Repository's shared
filters (`lawc.db.repository`).

A diff's CPU work (alignment and redlines) is bounded and runs in a worker thread, after
the read's transaction ends, so a large law never holds up the event loop (§7.5).
"""

import asyncio
import logging
import re
from collections.abc import AsyncIterator, Iterable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime
from difflib import SequenceMatcher
from html import escape
from typing import Annotated, Any, NamedTuple, NoReturn
from zoneinfo import ZoneInfo

from fastapi import Depends, Path, Query
from sqlalchemy import (
    ARRAY,
    BigInteger,
    ColumnElement,
    Date,
    SQLColumnExpression,
    Text,
    and_,
    case,
    cast,
    column,
    exists,
    false,
    func,
    or_,
    select,
    true,
)
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from lawc.api.auth import ApiContext, api_context
from lawc.api.errors import PROBLEM_MEDIA_TYPE, ProblemError, problem_type
from lawc.api.metering import metered_router
from lawc.api.schemas.common import (
    WORKS_CURSOR,
    Identifier,
    MissingVersion,
    UnappliedEffect,
    Version,
    Work,
    WorkItem,
    WorkList,
    WorkPage,
    decode_cursor,
    encode_cursor,
    invalid,
    refuse_nul,
    utc,
    work_url,
)
from lawc.api.schemas.diff import (
    DiffChange,
    DiffKind,
    DiffSide,
    DiffSummary,
    RedlineKind,
    WorkDiff,
)
from lawc.api.schemas.works import Provision, ProvisionDocument, VersionList, WorkDocument
from lawc.collectors.base import DELETED_KEY
from lawc.collectors.classes import class_of, has_class
from lawc.collectors.countries import countries
from lawc.collectors.source_config import SourceConfig
from lawc.db import models as db
from lawc.db.models import missing as db_missing
from lawc.db.repository import (
    ProvisionText,
    Repository,
    effect_is_visible,
    expression_is_visible,
    expression_not_tombstoned,
    newest_effects,
    work_is_visible,
)
from lawc.pipeline.align import ChangeOp, ProvisionItem, align
from lawc.product import PRODUCT
from lawc.vocabulary import DocumentClass, ProvisionKind, VersionState

log = logging.getLogger("lawc.api")

# The longest one database query of a read may run, in milliseconds (Postgres's
# `statement_timeout`, for the read's transaction only).
READ_STATEMENT_TIMEOUT_MS = 5_000
# How many of a law's unapplied amendments an answer shows, unless it is the law itself.
NEWEST_EFFECTS = 3
# What a timed-out read tells the client to wait before retrying, in seconds.
RETRY_AFTER_SECONDS = 30
# The SQLSTATE of a statement cancelled by `statement_timeout` (or by an operator).
QUERY_CANCELED = "57014"

# --- problem types ------------------------------------------------------------------ #

UNKNOWN_WORK = problem_type(
    "unknown-work",
    404,
    "Unknown work",
    "No work has this id, or no work is named by the identifier given to /v1/resolve. A "
    f"work's id is {PRODUCT}'s own number: GET /v1/resolve?id= finds it from a source's "
    "identifier, and GET /v1/works lists the works.",
)
WORK_WITHDRAWN = problem_type(
    "work-withdrawn",
    410,
    "Work withdrawn",
    f"The work was withdrawn by its source, or taken down on request, so {PRODUCT} no "
    "longer serves it. The change feed (GET /v1/changes) carries its `withdrawn` event: "
    "delete any copy you keep. The body adds `work_id`, `withdrawn_at` and `reason`.",
)
NO_VERSION_ON_DATE = problem_type(
    "no-version-on-date",
    404,
    "No version on this date",
    "The work has no version valid on the requested date in the requested language. The "
    "detail names the languages it has and the date its first version starts; GET "
    "/v1/works/{id}/versions lists every version.",
)
UNKNOWN_PROVISION = problem_type(
    "unknown-provision",
    404,
    "Unknown provision",
    "The version valid on the requested date has no provision at this path. GET "
    "/v1/works/{id} lists the version's provisions and their paths.",
)
QUERY_TIMEOUT = problem_type(
    "query-timeout",
    503,
    "Query took too long",
    f"A database query of the request ran longer than a read may take "
    f"({READ_STATEMENT_TIMEOUT_MS / 1000:g} seconds), so {PRODUCT} stopped it. This "
    "usually means the server was busy: retry after the Retry-After delay. A search that "
    "matches a large share of the law can reach the limit every time: narrow it with more "
    "words, a phrase or a filter.",
)


def _problem(description: str) -> dict[str, Any]:
    return {
        "description": description,
        "content": {PROBLEM_MEDIA_TYPE: {"schema": {"$ref": "#/components/schemas/Problem"}}},
    }


READ_PROBLEMS: dict[int | str, dict[str, Any]] = {
    503: _problem(
        "The database cannot be reached (`service-unavailable`), or a query ran past the "
        "time limit of a read (`query-timeout`). Retry after Retry-After."
    ),
}
WORK_PROBLEMS: dict[int | str, dict[str, Any]] = {
    **READ_PROBLEMS,
    404: _problem(
        "No work has this id (`unknown-work`), or it has no version valid on the "
        "date in the language (`no-version-on-date`)."
    ),
    410: _problem("The work was withdrawn or taken down (`work-withdrawn`)."),
}

router = metered_router(tags=["Works"])
# After the key check: a NUL in any parameter is a 422 before a query runs.
router.dependencies.append(Depends(refuse_nul))
Context = Annotated[ApiContext, Depends(api_context)]

# --- "today" and the version-on-a-date rule ----------------------------------------- #


def today_in(jurisdiction: str, now: datetime) -> date:
    """The current date in the jurisdiction's time zone: a law starts at local midnight (UTC for
    a code that no source has)."""
    country = countries().get(jurisdiction)
    return now.astimezone(ZoneInfo(country.timezone) if country else UTC).date()


def today_by_jurisdiction(
    jurisdiction: SQLColumnExpression[str], now: datetime
) -> ColumnElement[date]:
    """Today's date for each row, in its work's jurisdiction, as SQL."""
    return cast(
        case(
            *((jurisdiction == code, today_in(code, now)) for code in countries()),
            else_=now.astimezone(UTC).date(),
        ),
        Date,
    )


def valid_on(
    expression: type[db.Expression], on: date | ColumnElement[date]
) -> ColumnElement[bool]:
    """True where `on` is in the expression's validity, `[valid_from, valid_to)`."""
    return and_(
        expression.valid_from <= on,
        or_(expression.valid_to.is_(None), expression.valid_to > on),
    )


def holds_on(
    expression: type[db.Expression], on: date | ColumnElement[date]
) -> ColumnElement[bool]:
    """True where the expression is the version of its work and language served on `on`.

    The rule of `Repository.expression_as_of`, for many works at once: visible, valid on
    `on`, and no other visible version valid on `on` starts later, or starts the same day
    and was observed later, or ties on both with a higher id.

    A date in `on` may read `work` itself and not an alias of it, or the rule looks at every
    work again.
    """
    other = aliased(db.Expression)
    beats = or_(
        other.valid_from > expression.valid_from,
        and_(
            other.valid_from == expression.valid_from,
            or_(
                other.observed_at > expression.observed_at,
                and_(other.observed_at == expression.observed_at, other.id > expression.id),
            ),
        ),
    )
    return and_(
        expression_is_visible(expression.id, expression.work_id),
        valid_on(expression, on),
        ~exists()
        .where(
            other.work_id == expression.work_id,
            other.language == expression.language,
            other.id != expression.id,
            expression_not_tombstoned(other.id),
            valid_on(other, on),
            beats,
        )
        # `on` can read `work`. Two levels down it is named here, or SQL would look at every work.
        .correlate(expression, db.Work),
    )


# --- sessions, works and tombstones ------------------------------------------------- #


def query_timeout(hint: str | None = None) -> ProblemError:
    """The 503 for a read whose query the statement timeout cancelled."""
    detail = (
        f"{PRODUCT} stopped a database query of this request after "
        f"{READ_STATEMENT_TIMEOUT_MS / 1000:g} seconds, the most a read may take, so it "
        "could not answer. This usually means the server is busy: try again in "
        f"{RETRY_AFTER_SECONDS} seconds (the Retry-After header)."
    )
    return ProblemError(
        QUERY_TIMEOUT,
        f"{detail} {hint}" if hint else detail,
        headers={"Retry-After": str(RETRY_AFTER_SECONDS)},
    )


@asynccontextmanager
async def read_session(
    context: ApiContext, *, hint: str | None = None
) -> AsyncIterator[AsyncSession]:
    """A read-only session in one snapshot: every query of a response sees the same data.

    Each query may run for READ_STATEMENT_TIMEOUT_MS, set for this transaction only (as
    `SET LOCAL`, which takes no bind parameter). Postgres compiles none of them (`jit`): that
    takes up to 200 ms, more than the page itself. A query the timeout cancels becomes
    `503 query-timeout`, with `hint` added to its detail; any other database error goes
    on to the app's handlers.
    """
    async with context.session_factory() as session:
        await session.connection(
            execution_options={"isolation_level": "REPEATABLE READ", "postgresql_readonly": True}
        )
        await session.execute(
            select(
                func.set_config("statement_timeout", str(READ_STATEMENT_TIMEOUT_MS), True),
                func.set_config("jit", "off", True),
            )
        )
        try:
            yield session
        except OperationalError as error:
            if getattr(error.orig, "sqlstate", None) != QUERY_CANCELED:
                raise
            log.warning(
                "a read query ran past its time limit",
                extra={"limit_ms": READ_STATEMENT_TIMEOUT_MS},
            )
            raise query_timeout(hint) from error


def withdrawn(tombstone: db.Tombstone) -> ProblemError:
    """The 410 for a withdrawn work. The operator's note stays internal."""
    work_id = tombstone.work_id
    when = utc(tombstone.withdrawn_at)
    how = (
        "taken down on request"
        if tombstone.reason is db.TombstoneReason.TAKEDOWN
        else "withdrawn by its source"
    )
    return ProblemError(
        WORK_WITHDRAWN,
        f"Work {work_id} was {how} on {when.date().isoformat()}, so {PRODUCT} no longer "
        "serves it. Its `withdrawn` event is in the change feed (GET /v1/changes): delete "
        "any copy you keep.",
        work_id=work_id,
        withdrawn_at=when.isoformat().replace("+00:00", "Z"),
        reason=tombstone.reason.value,
    )


async def served_work(repository: Repository, work_id: int) -> db.Work:
    """The work with this id; 410 when it was withdrawn, 404 when there is none."""
    work = await repository.get_work(work_id)
    if work is not None:
        return work
    tombstone = await repository.tombstone_for_work(work_id)
    if tombstone is not None:
        raise withdrawn(tombstone)
    raise ProblemError(
        UNKNOWN_WORK,
        f"No work has the id {work_id}. Ids are {PRODUCT}'s own numbers: find a work's "
        "id from a source's identifier with GET /v1/resolve?id=, or list works with GET "
        "/v1/works.",
    )


# --- turning rows into response objects --------------------------------------------- #


def config_of(context: ApiContext, source_key: str) -> SourceConfig:
    """The `source.toml` of a source, for provenance."""
    return context.registry.get(source_key).config


async def source_keys(session: AsyncSession, source_ids: Iterable[int]) -> dict[int, str]:
    """Each source id's key."""
    ids = set(source_ids)
    if not ids:
        return {}
    rows = await session.execute(select(db.Source.id, db.Source.key).where(db.Source.id.in_(ids)))
    return {row.id: row.key for row in rows}


async def works_out(
    context: ApiContext, session: AsyncSession, works: Sequence[db.Work]
) -> tuple[dict[int, Work], dict[int, list[MissingVersion]]]:
    """Of each work, by id: its `Work` object, with its identifiers and languages, and the
    versions of it that we know of and do not have, by language, then start (`lawc.db.missing`).

    Each is one query for every work, since this runs for every page of a list and of search.
    """
    ids = [work.id for work in works]
    if not ids:
        return {}, {}
    keys, missing = await _sources_and_missing(session, ids)
    identifiers: dict[int, list[Identifier]] = {work_id: [] for work_id in ids}
    for alias in await session.execute(
        select(db.IdentifierAlias.work_id, db.IdentifierAlias.scheme, db.IdentifierAlias.value)
        .where(db.IdentifierAlias.work_id.in_(ids))
        .order_by(db.IdentifierAlias.scheme, db.IdentifierAlias.value)
    ):
        identifiers[alias.work_id].append(Identifier(scheme=alias.scheme, value=alias.value))
    languages: dict[int, list[str]] = {work_id: [] for work_id in ids}
    for row in await session.execute(
        select(db.Expression.work_id, db.Expression.language)
        .where(
            db.Expression.work_id.in_(ids),
            expression_is_visible(db.Expression.id, db.Expression.work_id),
        )
        .distinct()
        .order_by(db.Expression.language)
    ):
        languages[row.work_id].append(row.language)
    out = {
        work.id: Work(
            id=work.id,
            source=keys[work.id],
            jurisdiction=work.jurisdiction,
            class_=class_of(config_of(context, keys[work.id]), work.type, work.source_metadata),
            type=work.type,
            native_id=work.native_id,
            identifiers=identifiers[work.id],
            languages=languages[work.id],
            url=work_url(work.id),
        )
        for work in works
    }
    return out, missing


async def work_out(
    context: ApiContext, session: AsyncSession, work: db.Work
) -> tuple[Work, list[MissingVersion]]:
    """`works_out` for one work."""
    out, missing = await works_out(context, session, [work])
    return out[work.id], missing[work.id]


async def _sources_and_missing(
    session: AsyncSession, work_ids: Sequence[int]
) -> tuple[dict[int, str], dict[int, list[MissingVersion]]]:
    """Each work's source and missing versions, together: a trip to the database less. The ids
    are one array parameter, as a page may hold 1,000."""
    keys: dict[int, str] = {}
    missing: dict[int, list[MissingVersion]] = {work_id: [] for work_id in work_ids}
    row = db_missing.MissingVersion
    rows = await session.execute(
        select(db.Work.id, db.Source.key, row.language, row.valid_from, row.name, row.reason)
        .join(db.Source, db.Source.id == db.Work.source_id)
        .outerjoin(
            row, and_(row.source_id == db.Work.source_id, row.work_native_id == db.Work.native_id)
        )
        .where(db.Work.id == func.any(cast(work_ids, ARRAY(BigInteger))))
        .order_by(row.language, row.valid_from, row.id)
    )
    for work_id, key, language, valid_from, name, reason in rows:
        keys[work_id] = key
        if language is not None:
            missing[work_id].append(
                MissingVersion(language=language, valid_from=valid_from, name=name, reason=reason)
            )
    return keys, missing


class Effects(NamedTuple):
    """The unapplied amendments (F9) that an answer shows of a work in one language."""

    newest: list[UnappliedEffect]
    total: int


NO_EFFECTS = Effects([], 0)


async def effects_out(
    session: AsyncSession, shown: Iterable[tuple[int, str]]
) -> dict[tuple[int, str], Effects]:
    """The newest amendments and their number, for each (work, language) that is shown.

    One query for all of them, which takes the newest from an index and counts in the same one: a
    law can have 1,500. `Repository.unapplied_effects_of` gives them all, for one law.
    """
    pairs = list(dict.fromkeys(shown))
    effects = dict.fromkeys(pairs, NO_EFFECTS)
    if not pairs:
        return effects
    asked = (
        func.unnest(
            cast([work_id for work_id, _ in pairs], ARRAY(BigInteger)),
            cast([language for _, language in pairs], ARRAY(Text)),
        )
        .table_valued(column("work_id", BigInteger), column("language", Text))
        .render_derived("asked")
    )
    of_it = (
        db.UnappliedEffect.work_id == asked.c.work_id,
        db.UnappliedEffect.language == asked.c.language,
        effect_is_visible(),
    )
    total = select(func.count().label("number")).where(*of_it).lateral("total")
    newest = (
        select(db.UnappliedEffect)
        .where(*of_it)
        .order_by(*newest_effects())
        .limit(NEWEST_EFFECTS)
        .lateral("newest")
    )
    effect = aliased(db.UnappliedEffect, newest)
    rows = await session.execute(
        select(effect, total.c.number)
        .select_from(asked.join(total, true()).join(newest, true()))
        .order_by(*newest_effects(effect))
    )
    for row, number in rows:
        pair = (row.work_id, row.language)
        effects[pair] = Effects([*effects[pair].newest, UnappliedEffect.of(row)], number)
    return effects


async def listing_versions(
    session: AsyncSession,
    work_ids: Sequence[int],
    *,
    now: datetime,
    on: date | None = None,
    language: str | None = None,
    matching: Sequence[ColumnElement[bool]] = (),
) -> dict[int, db.Expression]:
    """The version each work is listed by (docs/api.md §7.3).

    In `language` when given; preferably one served on `on` (default: today in the work's
    jurisdiction); then English, then by language code; when none is served on that date,
    the latest. Of the versions that meet `matching`, conditions on `expression` and `work`.
    """
    if not work_ids:
        return {}
    expression = db.Expression
    day = on if on is not None else today_by_jurisdiction(db.Work.jurisdiction, now)
    query = (
        select(expression)
        .join(db.Work, db.Work.id == expression.work_id)
        .where(
            expression.work_id.in_(work_ids),
            expression_is_visible(expression.id, expression.work_id),
            *matching,
        )
        .ext(distinct_on(expression.work_id))
        .order_by(
            expression.work_id,
            valid_on(expression, day).desc(),
            (expression.language == "en").desc(),
            expression.language,
            expression.valid_from.desc(),
            expression.observed_at.desc(),
            expression.id.desc(),
        )
    )
    if language is not None:
        query = query.where(expression.language == language)
    return {row.work_id: row for row in await session.scalars(query)}


def newer_than(
    missing: Iterable[MissingVersion], shown: db.Expression, on: date
) -> list[MissingVersion]:
    """The versions we miss that started after the one shown for `on`, and by that day."""
    return [
        version
        for version in missing
        if version.language == shown.language and shown.valid_from < version.valid_from <= on
    ]


async def items_out(
    context: ApiContext,
    session: AsyncSession,
    entries: Sequence[tuple[db.Work, db.Expression | None]],
    *,
    on: date | None = None,
) -> list[WorkItem]:
    """List items: each work with the version given for it, its newest unapplied effects and the
    newest version we miss on `on` (default: today in the work's jurisdiction)."""
    works = list({work.id: work for work, _ in entries}.values())
    out, missing = await works_out(context, session, works)
    effects = await effects_out(
        session, [(work.id, version.language) for work, version in entries if version is not None]
    )
    now = context.clock()
    items = []
    for work, expression in entries:
        version = (
            Version.of(expression, config_of(context, out[work.id].source))
            if expression is not None
            else None
        )
        day = on or today_in(work.jurisdiction, now)
        newer = newer_than(missing[work.id], expression, day) if expression is not None else []
        known = effects[work.id, expression.language] if expression is not None else NO_EFFECTS
        items.append(
            WorkItem(
                work=out[work.id],
                version=version,
                unapplied_effects=known.newest,
                unapplied_effects_total=known.total,
                missing_versions=newer[-1:],
            )
        )
    return items


# --- parameters --------------------------------------------------------------------- #

LANG_PATTERN = r"^[A-Za-z]{2,3}$"
AS_OF = "The date to read the law as of, `YYYY-MM-DD`. Default: today in the work's jurisdiction."
LANG = "The language, an ISO 639-1 code (`nl`, `en`) in any case."
OF_CLASS = "(`legislation`, `regulator_rules`, `guidance`, `publication`)."


def language_of(lang: str | None) -> str | None:
    return lang.lower() if lang is not None else None


def jurisdiction_filter(context: ApiContext, value: str | None) -> str | None:
    """A `jurisdiction` filter, upper-cased; a 422 for one law-collector has no source for."""
    if value is None:
        return None
    code = value.upper()
    known = sorted({source.config.jurisdiction for source in context.registry.public()})
    if code not in known:
        invalid(
            "query.jurisdiction",
            "unknown jurisdiction",
            f"{PRODUCT} has no source for the jurisdiction {value!r}. The jurisdictions "
            f"it covers are: {', '.join(known) or 'none'} (GET /v1/jurisdictions).",
        )
    return code


def source_filter(context: ApiContext, value: str | None) -> str | None:
    """A `source` filter; a 422 for a key that is not a source."""
    if value is None:
        return None
    known = sorted(context.registry.public().keys())
    if value not in known:
        invalid(
            "query.source",
            "unknown source",
            f"No source has the key {value!r}. The sources are: {', '.join(known) or 'none'} "
            "(GET /v1/sources).",
        )
    return value


def class_filter(context: ApiContext, wanted: DocumentClass | None) -> ColumnElement[bool] | None:
    """A `class` filter as a condition on `work`."""
    return None if wanted is None else has_class(context.registry.public(), wanted)


def extent_filter(context: ApiContext, value: str | None) -> str | None:
    """An `extent` filter; a 422 for a code that no source declares."""
    if value is None:
        return None
    known = sorted({code for source in context.registry.public() for code in source.config.extents})
    if value not in known:
        invalid(
            "query.extent",
            "unknown extent",
            f"No source says of a text that it applies in {value!r}. The codes are: "
            f"{', '.join(known) or 'none'} (`extents` in GET /v1/sources).",
        )
    return value


def applies_in(extent: str) -> ColumnElement[bool]:
    """True where the provision applies in `extent`: its own extent goes before its version's."""
    own_or_versions = func.coalesce(db.ExpressionProvision.extent, db.Expression.extent)
    return own_or_versions.contains([extent])


def _has_provision(kind: ProvisionKind | None, extent: str | None) -> ColumnElement[bool]:
    """True for a version with a provision of `kind`, in `extent` when both are given. For
    `extent` alone, what the source says of the whole version counts too."""
    link = db.ExpressionProvision
    found = exists().where(link.expression_id == db.Expression.id)
    if kind is not None:
        found = found.where(link.kind == kind)
        return found if extent is None else found.where(applies_in(extent))
    return or_(db.Expression.extent.contains([extent]), found.where(link.extent.contains([extent])))


def _from_sources_with(
    context: ApiContext, kind: ProvisionKind | None, extent: str | None
) -> ColumnElement[bool]:
    """True for works of a source that gives this kind and this extent. No other source has a
    provision to look at, and theirs are millions."""
    # One subquery per source, as in `has_class`: Postgres then knows how few works these are.
    return or_(
        false(),
        *(
            db.Work.source_id
            == select(db.Source.id).where(db.Source.key == source.key).scalar_subquery()
            for source in context.registry.public()
            if (kind is None or kind in source.config.provision_kinds)
            and (extent is None or extent in source.config.extents)
        ),
    )


async def _languages(session: AsyncSession, work_id: int, on: date | None = None) -> list[str]:
    """The languages the work has visible versions in (valid on `on`, when given)."""
    query = select(db.Expression.language).where(
        db.Expression.work_id == work_id,
        expression_is_visible(db.Expression.id, db.Expression.work_id),
    )
    if on is not None:
        query = query.where(valid_on(db.Expression, on))
    result = await session.scalars(query.distinct().order_by(db.Expression.language))
    return list(result.all())


def preferred_language(languages: Sequence[str]) -> str:
    """English when there is an English version, else the first language by code."""
    return "en" if "en" in languages else min(languages)


async def diff_language(session: AsyncSession, work_id: int, start: date, end: date) -> str | None:
    """A diff's language without `lang`: the preferred one among the languages with a
    version on both dates; else the preferred one on `end`, else on `start` (and the date
    without it answers a 404)."""
    on_end = await _languages(session, work_id, end)
    on_start = await _languages(session, work_id, start)
    for languages in ([code for code in on_end if code in on_start], on_end, on_start):
        if languages:
            return preferred_language(languages)
    return None


async def no_version(
    session: AsyncSession, work_id: int, on: date, language: str | None
) -> NoReturn:
    """The 404 for a date (and language) the work has no version on."""
    languages = await _languages(session, work_id)
    first = await session.scalar(
        select(func.min(db.Expression.valid_from)).where(
            db.Expression.work_id == work_id,
            expression_is_visible(db.Expression.id, db.Expression.work_id),
        )
    )
    which = f"in {language!r} " if language is not None else ""
    has = (
        f"It has versions in {', '.join(languages)}; the first starts on {first.isoformat()}."
        if languages and first is not None
        else "It has no version left to serve."
    )
    raise ProblemError(
        NO_VERSION_ON_DATE,
        f"Work {work_id} has no version {which}valid on {on.isoformat()}. {has} GET "
        f"/v1/works/{work_id}/versions lists them with their dates.",
    )


async def version_on(
    session: AsyncSession, work_id: int, on: date, language: str | None
) -> db.Expression:
    """The version served on `on`, in `language` or the preferred one; else a 404."""
    if language is None:
        languages = await _languages(session, work_id, on)
        if not languages:
            await no_version(session, work_id, on, None)
        language = preferred_language(languages)
    expression = await Repository(session).expression_as_of(work_id, on, language)
    if expression is None:
        await no_version(session, work_id, on, language)
    return expression


def provision_out(provision: ProvisionText, expression: db.Expression) -> Provision:
    return Provision(
        path=provision.path,
        number=provision.number,
        heading=provision.heading,
        text=provision.text,
        sha256=provision.text_sha256,
        # An act without a number is None here, as in the events.
        deleted_by=(expression.source_metadata.get(DELETED_KEY) or {}).get(provision.path) or None,
        kind=provision.kind,
        extent=provision.extent,
        source_changed_on=provision.source_changed_on,
        state=provision.state,
    )


WorkId = Annotated[
    int,
    Path(
        alias="id",
        ge=1,
        le=2**63 - 1,
        description=f"The work's id ({PRODUCT}'s own number; `GET /v1/resolve` finds it).",
    ),
]

# --- resolve and the list ----------------------------------------------------------- #


@router.get(
    "/resolve",
    summary="Find works by identifier",
    responses={**WORK_PROBLEMS, 404: _problem("No work has this identifier (`unknown-work`).")},
)
async def resolve(
    context: Context,
    identifier: Annotated[
        str,
        Query(
            alias="id",
            min_length=1,
            max_length=500,
            description="The identifier, exactly (case-sensitive): a native id such as "
            "`BWBR0001840`, or an alias such as a CELEX number or an ELI.",
        ),
    ],
    scheme: Annotated[
        str | None,
        Query(
            min_length=1,
            max_length=50,
            description="Match only aliases of this scheme (`bwb`, `celex`, `eli`, "
            "`juriconnect`); without it, native ids and every alias match.",
        ),
    ] = None,
) -> WorkList:
    """The works an identifier names, usually one, each with the version valid today."""
    async with read_session(context) as session:
        repository = Repository(session)
        works = await repository.resolve(identifier, scheme)
        if not works:
            tombstone = await repository.tombstone_for_identifier(identifier, scheme)
            if tombstone is not None:
                raise withdrawn(tombstone)
            among = f" among the aliases of scheme {scheme!r}" if scheme else ""
            raise ProblemError(
                UNKNOWN_WORK,
                f"No work is named {identifier!r}{among}. Identifiers "
                "match exactly, case included; GET /v1/works lists the works and their "
                "identifiers.",
            )
        versions = await listing_versions(session, [work.id for work in works], now=context.clock())
        entries = [(work, versions.get(work.id)) for work in works]
        return WorkList(data=await items_out(context, session, entries))


def _title_words(q: str | None) -> list[str]:
    if q is None:
        return []
    words = q.split()
    if len(words) > 10:
        invalid(
            "query.q",
            "more than 10 words",
            f"`q` has {len(words)} words; it matches up to 10 title words. Send fewer.",
        )
    return words


def _like(word: str) -> str:
    """`word` as an ILIKE substring pattern, with its wildcards matched literally."""
    escaped = word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


@router.get("/works", summary="List works", responses=READ_PROBLEMS)
async def list_works(
    context: Context,
    jurisdiction: Annotated[
        str | None, Query(description="Only works of this jurisdiction (`NL`, `EU`).")
    ] = None,
    source: Annotated[
        str | None, Query(description="Only works from this source (`nl_bwb`).")
    ] = None,
    class_: Annotated[
        DocumentClass | None,
        Query(alias="class", description=f"Only works of this class {OF_CLASS}"),
    ] = None,
    type: Annotated[
        str | None,
        Query(description="Only works of this type, exactly as the source names it (`wet`)."),
    ] = None,
    q: Annotated[
        str | None,
        Query(
            min_length=1,
            max_length=500,
            description="Only works with a version whose title contains every word, in any "
            "case (a substring match; up to 10 words).",
        ),
    ] = None,
    in_force_on: Annotated[
        date | None, Query(description="Only works with a version valid on this date.")
    ] = None,
    lang: Annotated[
        str | None,
        Query(pattern=LANG_PATTERN, description="Only works with a version in this language."),
    ] = None,
    kind: Annotated[
        ProvisionKind | None,
        Query(
            description="Only works whose version in force has a provision of this kind (`rule`). "
            "In force: on `in_force_on`, or today."
        ),
    ] = None,
    extent: Annotated[
        str | None,
        Query(
            description="Only works whose version in force applies here, or a provision of it: a "
            "code from `extents` in `GET /v1/sources`. With `kind`, the same provision has both."
        ),
    ] = None,
    state: Annotated[
        VersionState | None,
        Query(
            description="Only works whose version in force has this state on that day: on "
            "`in_force_on`, or today. A mark without a day (`state_since` null) counts for every "
            "day."
        ),
    ] = None,
    cursor: Annotated[
        str | None, Query(description="A `next_cursor` from this endpoint, for the next page.")
    ] = None,
    limit: Annotated[int, Query(ge=1, le=1000, description="Works per page.")] = 100,
) -> WorkPage:
    """Works by id, oldest first, each with the version it is listed by (§7.3)."""
    code = jurisdiction_filter(context, jurisdiction)
    source_key = source_filter(context, source)
    of_class = class_filter(context, class_)
    place = extent_filter(context, extent)
    words = _title_words(q)
    language = language_of(lang)
    after = decode_cursor(cursor, WORKS_CURSOR) if cursor is not None else 0
    query = (
        select(db.Work)
        .join(db.Source, db.Source.id == db.Work.source_id)
        .where(db.Work.id > after, work_is_visible(db.Work.id))
    )
    if code is not None:
        query = query.where(db.Work.jurisdiction == code)
    if source_key is not None:
        query = query.where(db.Source.key == source_key)
    if of_class is not None:
        query = query.where(of_class)
    if type is not None:
        query = query.where(db.Work.type == type)
    # The version filters apply to one version: a work is kept when a version passes all.
    conditions: list[ColumnElement[bool]] = [
        db.Expression.title.ilike(_like(word), escape="\\") for word in words
    ]
    if language is not None:
        conditions.append(db.Expression.language == language)
    by_provision = kind is not None or place is not None
    of_the_version_in_force = by_provision or state is not None
    if of_the_version_in_force:
        day = in_force_on or today_by_jurisdiction(db.Work.jurisdiction, context.clock())
        conditions.append(holds_on(db.Expression, day))
        if state is not None:
            since = db.Expression.state_since
            conditions += [db.Expression.state == state, or_(since.is_(None), since <= day)]
    elif in_force_on is not None:
        conditions.append(valid_on(db.Expression, in_force_on))
    if by_provision:
        conditions.append(_has_provision(kind, place))
        query = query.where(_from_sources_with(context, kind, place))
    if conditions:
        query = query.where(
            exists().where(
                db.Expression.work_id == db.Work.id,
                expression_not_tombstoned(db.Expression.id),
                *conditions,
            )
        )
    async with read_session(context) as session:
        works = list(await session.scalars(query.order_by(db.Work.id).limit(limit + 1)))
        has_more = len(works) > limit
        works = works[:limit]
        versions = await listing_versions(
            session,
            [work.id for work in works],
            now=context.clock(),
            on=in_force_on,
            language=language,
            # The mark that was asked for is on the version that is shown.
            matching=conditions if of_the_version_in_force else (),
        )
        entries = [(work, versions.get(work.id)) for work in works]
        items = await items_out(context, session, entries, on=in_force_on)
    return WorkPage(
        data=items,
        has_more=has_more,
        next_cursor=encode_cursor(WORKS_CURSOR, works[-1].id) if has_more else None,
    )


# --- one work ------------------------------------------------------------------------ #


@router.get(
    "/works/{id}",
    summary="Get a work as of a date",
    responses=WORK_PROBLEMS,
)
async def get_work(
    context: Context,
    work_id: WorkId,
    as_of: Annotated[date | None, Query(description=AS_OF)] = None,
    lang: Annotated[
        str | None,
        Query(
            pattern=LANG_PATTERN,
            description=f"{LANG} Default: English when there is an English version valid on "
            "the date, else the first language by code.",
        ),
    ] = None,
) -> WorkDocument:
    """The work's text valid on `as_of`, every provision in document order."""
    async with read_session(context) as session:
        repository = Repository(session)
        work = await served_work(repository, work_id)
        on = as_of or today_in(work.jurisdiction, context.clock())
        expression = await version_on(session, work.id, on, language_of(lang))
        out, missing = await work_out(context, session, work)
        provisions = await repository.provisions_of(expression.id)
        effects = await repository.unapplied_effects_of(work.id, expression.language)
        return WorkDocument(
            work=out,
            as_of=on,
            language=expression.language,
            version=Version.of(expression, config_of(context, out.source)),
            provisions=[provision_out(provision, expression) for provision in provisions],
            unapplied_effects=[UnappliedEffect.of(effect) for effect in effects],
            unapplied_effects_total=len(effects),
            missing_versions=newer_than(missing, expression, on),
        )


@router.get(
    "/works/{id}/versions",
    summary="List a work's versions",
    responses={**WORK_PROBLEMS, 404: _problem("No work has this id (`unknown-work`).")},
)
async def list_versions(
    context: Context,
    work_id: WorkId,
    lang: Annotated[
        str | None, Query(pattern=LANG_PATTERN, description=f"{LANG} Default: every language.")
    ] = None,
) -> VersionList:
    """Every version still served, by language, then validity start, then observation."""
    async with read_session(context) as session:
        repository = Repository(session)
        work = await served_work(repository, work_id)
        out, missing = await work_out(context, session, work)
        config = config_of(context, out.source)
        language = language_of(lang)
        expressions = await repository.expressions_of(work.id, language)
        languages = sorted({expression.language for expression in expressions})
        effects = await effects_out(session, [(work.id, code) for code in languages])
        # The source may list one version under two ids, and we have it under the other one.
        ours = {(expression.language, expression.valid_from) for expression in expressions}
        return VersionList(
            work=out,
            data=[Version.of(expression, config) for expression in expressions],
            unapplied_effects=[effect for known in effects.values() for effect in known.newest],
            unapplied_effects_total=sum(known.total for known in effects.values()),
            missing_versions=[
                version
                for version in missing
                if language in (None, version.language)
                and (version.language, version.valid_from) not in ours
            ],
        )


@router.get(
    "/works/{id}/provisions/{path:path}",
    summary="Get a provision as of a date",
    responses={
        **WORK_PROBLEMS,
        404: _problem(
            "No work has this id (`unknown-work`), it has no version valid on the date "
            "(`no-version-on-date`), or that version has no provision at the path "
            "(`unknown-provision`)."
        ),
    },
)
async def get_provision(
    context: Context,
    work_id: WorkId,
    path: Annotated[
        str,
        Path(
            description="The provision's `path`, such as `Hoofdstuk1/Artikel1`; the leading "
            "slash is optional."
        ),
    ],
    as_of: Annotated[date | None, Query(description=AS_OF)] = None,
    lang: Annotated[
        str | None,
        Query(pattern=LANG_PATTERN, description=f"{LANG} Default: as for the work."),
    ] = None,
) -> ProvisionDocument:
    """One provision of the version valid on `as_of`, with that version and the work."""
    async with read_session(context) as session:
        repository = Repository(session)
        work = await served_work(repository, work_id)
        on = as_of or today_in(work.jurisdiction, context.clock())
        expression = await version_on(session, work.id, on, language_of(lang))
        found = None
        for candidate in dict.fromkeys((path, "/" + path.lstrip("/"), path.lstrip("/"))):
            found = await repository.provision_as_of(work.id, candidate, on, expression.language)
            if found is not None:
                break
        if found is None:
            raise ProblemError(
                UNKNOWN_PROVISION,
                f"The version of work {work.id} valid on {on.isoformat()} (in "
                f"{expression.language}) has no provision at the path {path!r}. GET "
                f"/v1/works/{work.id}?as_of={on.isoformat()} lists its provisions and their "
                "paths.",
            )
        out, missing = await work_out(context, session, work)
        shown = (work.id, expression.language)
        effects = (await effects_out(session, [shown]))[shown]
        return ProvisionDocument(
            work=out,
            as_of=on,
            language=expression.language,
            version=Version.of(expression, config_of(context, out.source)),
            provision=provision_out(found, expression),
            unapplied_effects=effects.newest,
            unapplied_effects_total=effects.total,
            missing_versions=newer_than(missing, expression, on),
        )


# --- diff ---------------------------------------------------------------------------- #

# A token is a word or a run of punctuation, with the whitespace before it. Matching
# compares tokens without that whitespace, so spaces are never tokens of their own:
# with `autojunk=False`, a space token would match every other space and make the
# matching quadratic in the text's length.
_TOKEN = re.compile(r"\s*(?:\w+|[^\w\s]+)|\s+")
# Word-level matching grows with the product of the two texts' lengths. Past this many
# tokens on either side, a provision's redline is coarse: one deletion, one insertion.
REDLINE_MAX_TOKENS = 2_000
# Past this many tokens in the provisions that differ, old and new together, the whole
# diff is coarse: every redline, and the alignment skips its similarity pass.
DIFF_MAX_TOKENS = 50_000
# The most leftover pairs a diff's similarity pass compares (the pipeline allows
# `lawc.pipeline.align.MAX_FUZZY_PAIRS`). Past it, the pass is skipped for that diff.
DIFF_MAX_FUZZY_PAIRS = 2_500


def _shown(item: ProvisionItem | None) -> str:
    """A provision as its redline shows it: number and heading, a line break, the text."""
    if item is None:
        return ""
    header = " ".join(part for part in (item.number, item.heading) if part)
    return f"{header}\n{item.text}" if header else item.text


def _tokens(text: str) -> list[str]:
    return _TOKEN.findall(text)


def _space(token: str) -> str:
    """The whitespace a token starts with."""
    return token[: len(token) - len(token.lstrip())]


def _whole(old: str, new: str) -> str:
    """`old` deleted and `new` inserted, escaped, each in one tag (an empty side has none)."""
    deleted = f"<del>{escape(old)}</del>" if old else ""
    inserted = f"<ins>{escape(new)}</ins>" if new else ""
    return deleted + inserted


def _same(before: Sequence[str], after: Sequence[str]) -> str:
    """Tokens that match; a change in the whitespace before one is marked."""
    if before == after:
        return escape("".join(after))
    parts = []
    for old, new in zip(before, after, strict=True):
        old_space, new_space = _space(old), _space(new)
        if old_space == new_space:
            parts.append(escape(new))
        else:
            parts.append(_whole(old_space, new_space) + escape(new[len(new_space) :]))
    return "".join(parts)


def _fine(before: Sequence[str], after: Sequence[str]) -> str:
    """Token lists compared word by word, as escaped HTML with `<del>` and `<ins>`."""
    matcher = SequenceMatcher(
        None, [token.lstrip() for token in before], [token.lstrip() for token in after], False
    )
    parts: list[str] = []
    for op, i1, i2, j1, j2 in matcher.get_opcodes():
        if op == "equal":
            parts.append(_same(before[i1:i2], after[j1:j2]))
            continue
        deleted, inserted = "".join(before[i1:i2]), "".join(after[j1:j2])
        space = _space(deleted)
        if deleted and inserted and space == _space(inserted):
            # A replacement keeps the space both sides start with outside the tags.
            parts.append(escape(space))
            deleted, inserted = deleted[len(space) :], inserted[len(space) :]
        parts.append(_whole(deleted, inserted))
    return "".join(parts)


def redline(old: str, new: str) -> tuple[str, RedlineKind]:
    """`new` against `old` as escaped HTML, and whether it is fine or coarse.

    Fine (word by word) unless either side has more than REDLINE_MAX_TOKENS tokens.
    """
    before, after = _tokens(old), _tokens(new)
    if len(before) > REDLINE_MAX_TOKENS or len(after) > REDLINE_MAX_TOKENS:
        return _whole(old, new), "coarse"
    return _fine(before, after), "fine"


def redline_html(old: str, new: str) -> str:
    """`new` against `old` as escaped HTML, word by word, in `<del>` and `<ins>`."""
    return redline(old, new)[0]


def _items(provisions: Sequence[ProvisionText]) -> list[ProvisionItem]:
    return [
        ProvisionItem.of(
            path=provision.path,
            ordinal=provision.ordinal,
            number=provision.number,
            heading=provision.heading,
            text=provision.text,
        )
        for provision in provisions
    ]


def _over_budget(old: Sequence[ProvisionItem], new: Sequence[ProvisionItem]) -> bool:
    """Whether the provisions that differ hold more than DIFF_MAX_TOKENS tokens.

    They are every provision but those the same, number included, at the same path on
    both sides: exactly the provisions `align` puts in a change. Counting stops at the
    budget, so a recodified law costs no more than the budget to judge.
    """
    old_hashes = {item.path: item.full_hash for item in old}
    new_hashes = {item.path: item.full_hash for item in new}
    differing = [item for item in old if new_hashes.get(item.path) != item.full_hash]
    differing += [item for item in new if old_hashes.get(item.path) != item.full_hash]
    tokens = 0
    for item in differing:
        tokens += sum(1 for _ in _TOKEN.finditer(_shown(item)))
        if tokens > DIFF_MAX_TOKENS:
            return True
    return False


DIFF_KINDS: dict[ChangeOp, DiffKind] = {
    ChangeOp.ADDED: "added",
    ChangeOp.REMOVED: "removed",
    ChangeOp.MODIFIED: "modified",
    ChangeOp.RENUMBERED: "renumbered",
}


@dataclass(frozen=True, slots=True)
class DiffResult:
    """A diff's changes, their counts, and whether the diff as a whole is coarse."""

    summary: DiffSummary
    changes: list[DiffChange]
    redline: RedlineKind


def diff_changes(old: Sequence[ProvisionText], new: Sequence[ProvisionText]) -> DiffResult:
    """The provisions that differ, aligned as the pipeline aligns them for the feed.

    CPU only, and bounded (docs/api.md §7.5): the route runs it in a worker thread. Past
    DIFF_MAX_TOKENS the diff is coarse: whole-text redlines and no similarity pass;
    otherwise that pass compares at most DIFF_MAX_FUZZY_PAIRS pairs, and a provision over
    REDLINE_MAX_TOKENS on a side gets a coarse redline.
    """
    olds, news = _items(old), _items(new)
    coarse = _over_budget(olds, news)
    steps = align(olds, news, max_fuzzy_pairs=0 if coarse else DIFF_MAX_FUZZY_PAIRS)
    counts = dict.fromkeys(ChangeOp, 0)
    changes: list[DiffChange] = []
    for step in steps:
        counts[step.op] += 1
        if step.op is ChangeOp.UNCHANGED:
            continue
        before, after = step.old, step.new
        shown_before, shown_after = _shown(before), _shown(after)
        html, kind = (
            (_whole(shown_before, shown_after), "coarse")
            if coarse
            else redline(shown_before, shown_after)
        )
        changes.append(
            DiffChange(
                kind=DIFF_KINDS[step.op],
                path=after.path if after else None,
                previous_path=before.path if before else None,
                number=after.number if after else None,
                previous_number=before.number if before else None,
                heading=after.heading if after else None,
                previous_heading=before.heading if before else None,
                text=after.text if after else None,
                previous_text=before.text if before else None,
                similarity=(
                    round(step.similarity, 4)
                    if step.op is ChangeOp.RENUMBERED and step.similarity is not None
                    else None
                ),
                redline=kind,
                redline_html=html,
            )
        )
    summary = DiffSummary(
        added=counts[ChangeOp.ADDED],
        removed=counts[ChangeOp.REMOVED],
        modified=counts[ChangeOp.MODIFIED],
        renumbered=counts[ChangeOp.RENUMBERED],
        unchanged=counts[ChangeOp.UNCHANGED],
    )
    return DiffResult(summary=summary, changes=changes, redline="coarse" if coarse else "fine")


@router.get("/works/{id}/diff", summary="Compare a work on two dates", responses=WORK_PROBLEMS)
async def diff_work(
    context: Context,
    work_id: WorkId,
    from_: Annotated[date, Query(alias="from", description="The earlier date, `YYYY-MM-DD`.")],
    to: Annotated[
        date | None,
        Query(description="The later date. Default: today in the work's jurisdiction."),
    ] = None,
    lang: Annotated[
        str | None,
        Query(
            pattern=LANG_PATTERN,
            description=f"{LANG} Default: as for the work on `to`, else on `from`.",
        ),
    ] = None,
) -> WorkDiff:
    """What changed between the version valid on `from` and the one valid on `to`."""
    async with read_session(context) as session:
        repository = Repository(session)
        work = await served_work(repository, work_id)
        end = to or today_in(work.jurisdiction, context.clock())
        if from_ > end:
            invalid(
                "query.from",
                "after `to`",
                f"`from` ({from_.isoformat()}) is after `to` ({end.isoformat()}); `to` "
                "defaults to today. Send the earlier date as `from`.",
            )
        language = language_of(lang)
        if language is None:
            language = await diff_language(session, work.id, from_, end)
        earlier = await version_on(session, work.id, from_, language)
        later = await version_on(session, work.id, end, earlier.language)
        old = await repository.provisions_of(earlier.id)
        new = old if later.id == earlier.id else await repository.provisions_of(later.id)
        out, missing = await work_out(context, session, work)
        shown = (work.id, earlier.language)
        effects = (await effects_out(session, [shown]))[shown]
    # Outside the transaction, in a worker thread: the event loop serves other requests
    # while a large law is compared.
    result = await asyncio.to_thread(diff_changes, old, new)
    config = config_of(context, out.source)
    return WorkDiff(
        work=out,
        language=earlier.language,
        from_=DiffSide(as_of=from_, version=Version.of(earlier, config)),
        to=DiffSide(as_of=end, version=Version.of(later, config)),
        summary=result.summary,
        redline=result.redline,
        changes=result.changes,
        unapplied_effects=effects.newest,
        unapplied_effects_total=effects.total,
        missing_versions=[
            version
            for version in missing
            if version in newer_than(missing, earlier, from_) + newer_than(missing, later, end)
        ],
    )
