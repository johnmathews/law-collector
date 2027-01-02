"""What the official gazettes published on a day: `GET /v1/publications?date=`.

The versions whose `published_on` is the date (docs/api.md §7.7), such as one day's
Staatsblad, Staatscourant and parliamentary papers from `nl_op`, by version id. A
consolidation (`nl_bwb`) has no publication date, so it never appears.
"""

from datetime import date
from typing import Annotated

from fastapi import Depends, Query
from sqlalchemy import select

from lawc.api.auth import ApiContext, api_context
from lawc.api.metering import metered_router
from lawc.api.routes.works import (
    LANG_PATTERN,
    OF_CLASS,
    READ_PROBLEMS,
    class_filter,
    items_out,
    jurisdiction_filter,
    language_of,
    read_session,
    source_filter,
)
from lawc.api.schemas.common import (
    PUBLICATIONS_CURSOR,
    decode_cursor,
    encode_cursor,
    refuse_nul,
)
from lawc.api.schemas.publications import PublicationPage
from lawc.db import models as db
from lawc.db.repository import expression_is_visible
from lawc.vocabulary import DocumentClass

router = metered_router(tags=["Publications"])
# After the key check: a NUL in any parameter is a 422 before a query runs.
router.dependencies.append(Depends(refuse_nul))
Context = Annotated[ApiContext, Depends(api_context)]


@router.get("/publications", summary="List a day's publications", responses=READ_PROBLEMS)
async def list_publications(
    context: Context,
    on: Annotated[date, Query(alias="date", description="The publication date, `YYYY-MM-DD`.")],
    source: Annotated[
        str | None, Query(description="Only publications from this source (`nl_op`).")
    ] = None,
    jurisdiction: Annotated[
        str | None, Query(description="Only publications of this jurisdiction (`NL`).")
    ] = None,
    class_: Annotated[
        DocumentClass | None,
        Query(alias="class", description=f"Only publications of this class {OF_CLASS}"),
    ] = None,
    type: Annotated[
        str | None,
        Query(description="Only publications of this type (`staatsblad`, `kamerstuk`)."),
    ] = None,
    lang: Annotated[
        str | None,
        Query(pattern=LANG_PATTERN, description="Only publications in this language."),
    ] = None,
    cursor: Annotated[
        str | None, Query(description="A `next_cursor` from this endpoint, for the next page.")
    ] = None,
    limit: Annotated[int, Query(ge=1, le=1000, description="Publications per page.")] = 100,
) -> PublicationPage:
    """The versions published on `date`, each with its work, by version id."""
    code = jurisdiction_filter(context, jurisdiction)
    source_key = source_filter(context, source)
    of_class = class_filter(context, class_)
    language = language_of(lang)
    after = decode_cursor(cursor, PUBLICATIONS_CURSOR) if cursor is not None else 0
    query = (
        select(db.Expression, db.Work)
        .join(db.Work, db.Work.id == db.Expression.work_id)
        .join(db.Source, db.Source.id == db.Work.source_id)
        .where(
            db.Expression.published_on == on,
            db.Expression.id > after,
            expression_is_visible(db.Expression.id, db.Expression.work_id),
        )
    )
    if code is not None:
        query = query.where(db.Work.jurisdiction == code)
    if source_key is not None:
        query = query.where(db.Source.key == source_key)
    if of_class is not None:
        query = query.where(of_class)
    if type is not None:
        query = query.where(db.Work.type == type)
    if language is not None:
        query = query.where(db.Expression.language == language)
    async with read_session(context) as session:
        rows = (await session.execute(query.order_by(db.Expression.id).limit(limit + 1))).all()
        has_more = len(rows) > limit
        rows = rows[:limit]
        # A work published in two languages on one day is listed once per version.
        items = await items_out(context, session, [(work, expression) for expression, work in rows])
    return PublicationPage(
        data=items,
        has_more=has_more,
        next_cursor=encode_cursor(PUBLICATIONS_CURSOR, rows[-1][0].id) if has_more else None,
    )
