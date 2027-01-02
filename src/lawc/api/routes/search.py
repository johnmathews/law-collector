"""Full-text search: `GET /v1/search?q=`, with filters on the work, the version and the provision.

Searches the provisions of the versions valid on `as_of` (default: today in each work's
jurisdiction), best first (docs/api.md §7.8).

**Each row in its own language, with the GIN index (F21).** Every `provision_version`
row stores its text-search configuration, and its `text_search` vector is built with
it. Taking the query's configuration from the row,
`text_search @@ websearch_to_tsquery(search_config, :q)`, matches correctly but cannot
use the GIN index: the query differs from row to row, so Postgres reads every row. So
`matches` builds one test per configuration, each with a constant query,
`search_config = 'dutch' AND text_search @@ websearch_to_tsquery('dutch', :q)`, joined
with OR, and Postgres combines their index scans (`test_search.py` checks the plan).
With `lang`, only that language's configuration is tested.

**Every search is bounded.** A query with no word to find in a configuration (only
`-word`s, only stop words, nothing) matches nearly every row there and cannot use the
index, so `searchable_configs` asks Postgres's `querytree` first and tests only the
configurations where the query has a word to find; with none left, the request is a
422. Search serves the first SEARCH_MAX_HITS hits, since Postgres sorts and skips every
hit before a page, and `read_session` stops any query past the read's time limit.

**Snippets** come from `ts_headline`, which re-parses the text: it runs only on the
page's hits, in a second query.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from html import escape
from typing import Annotated, Any
from urllib.parse import quote

from fastapi import Depends, Query
from sqlalchemy import ColumnElement, Select, String, and_, cast, func, literal, or_, select
from sqlalchemy.dialects.postgresql import REGCONFIG
from sqlalchemy.ext.asyncio import AsyncSession

from lawc.api.auth import ApiContext, api_context
from lawc.api.metering import metered_router
from lawc.api.routes.works import (
    LANG_PATTERN,
    OF_CLASS,
    READ_PROBLEMS,
    applies_in,
    class_filter,
    config_of,
    effects_out,
    extent_filter,
    holds_on,
    jurisdiction_filter,
    language_of,
    newer_than,
    read_session,
    source_filter,
    today_by_jurisdiction,
    today_in,
    works_out,
)
from lawc.api.schemas.common import (
    SEARCH_CURSOR,
    Version,
    decode_cursor,
    encode_cursor,
    invalid,
    refuse_nul,
    work_url,
)
from lawc.api.schemas.search import HitProvision, SearchHit, SearchPage
from lawc.db import models as db
from lawc.db.search import SEARCH_CONFIGS, SIMPLE, search_config_for
from lawc.vocabulary import DocumentClass, ProvisionKind

router = metered_router(tags=["Search"])
# After the key check: a NUL in any parameter is a 422 before a query runs.
router.dependencies.append(Depends(refuse_nul))
Context = Annotated[ApiContext, Depends(api_context)]

# `ts_headline` marks matches with two private-use characters, removed from the text
# first, so the HTML snippet can be escaped and only then given its <mark> tags.
START, STOP = "", ""
HEADLINE_OPTIONS = f'StartSel="{START}", StopSel="{STOP}", MaxWords=35, MinWords=15'
# Rank normalisation 1: divide by 1 + the log of the document's length.
RANK_NORMALIZATION = 1
# The most hits a query serves: to answer a page, Postgres sorts every hit up to it and
# skips the ones before it, so the deeper the page, the more it sorts.
SEARCH_MAX_HITS = 1_000
NARROW = (
    "Narrow the query: add words, quote a phrase, or filter by `lang`, `jurisdiction`, "
    "`source`, `class`, `type`, `kind`, `extent` or `work`."
)
# Added to a search's `query-timeout` detail: retrying a too-broad query does not help.
SLOW_SEARCH = (
    "If it happens again, the query probably matches too much of the law to rank in time. " + NARROW
)


@dataclass(frozen=True, slots=True)
class SearchRequest:
    """What to search for, and the filters."""

    q: str
    lang: str | None = None
    jurisdiction: str | None = None
    source: str | None = None
    of_class: ColumnElement[bool] | None = None
    work_type: str | None = None
    work_id: int | None = None
    kind: ProvisionKind | None = None
    extent: str | None = None


def search_configs(lang: str | None) -> list[str]:
    """The configurations to test: the language's own, or every one rows can have."""
    if lang is not None:
        return [search_config_for(lang)]
    return sorted({*SEARCH_CONFIGS.values(), SIMPLE})


def _regconfig(name: str) -> ColumnElement[str]:
    """A configuration's name as a `regconfig` constant."""
    return cast(literal(name, String), REGCONFIG)


async def searchable_configs(session: AsyncSession, request: SearchRequest) -> list[str]:
    """The configurations in which `q` has a word to find, in one query.

    Postgres's `querytree` gives the part of a query the index can serve: `T` for a query
    of only negations (`-huur`, `huur or -pacht`), nothing for one of only stop words or
    no words. Testing such a query would read every row of its configuration.
    """
    configs = search_configs(request.lang)
    trees = (
        await session.execute(
            select(
                *(
                    func.querytree(func.websearch_to_tsquery(_regconfig(config), request.q))
                    for config in configs
                )
            )
        )
    ).one()
    return [config for config, tree in zip(configs, trees, strict=True) if tree not in ("T", "")]


def matches(request: SearchRequest, configs: Sequence[str] | None = None) -> ColumnElement[bool]:
    """True for rows that match `q` in their own configuration, one indexable test each.

    `configs` are the configurations to test (default: every one `search_configs` gives).
    """
    version = db.ProvisionVersion
    tested = search_configs(request.lang) if configs is None else configs
    return or_(
        *(
            and_(
                version.search_config == _regconfig(config),
                version.text_search.bool_op("@@")(
                    func.websearch_to_tsquery(_regconfig(config), request.q)
                ),
            )
            for config in tested
        )
    )


def hits_statement(
    request: SearchRequest,
    *,
    now: datetime,
    as_of: date | None,
    limit: int,
    offset: int,
    configs: Sequence[str] | None = None,
) -> Select[Any]:
    """The ranked hits: each provision version in a version served on the date."""
    version, expression = db.ProvisionVersion, db.Expression
    day = as_of if as_of is not None else today_by_jurisdiction(db.Work.jurisdiction, now)
    rank = func.ts_rank_cd(
        version.text_search,
        func.websearch_to_tsquery(version.search_config, request.q),
        RANK_NORMALIZATION,
    )
    query = (
        select(
            version.id.label("provision_version_id"),
            expression.id.label("expression_id"),
            db.Work.id.label("work_id"),
            db.Provision.path,
            version.number,
            version.heading,
            db.ExpressionProvision.kind,
            db.ExpressionProvision.extent,
            db.ExpressionProvision.state,
            rank.label("rank"),
        )
        .select_from(version)
        .join(db.ExpressionProvision, db.ExpressionProvision.provision_version_id == version.id)
        .join(expression, expression.id == db.ExpressionProvision.expression_id)
        .join(db.Work, db.Work.id == expression.work_id)
        .join(db.Provision, db.Provision.id == db.ExpressionProvision.provision_id)
        .where(matches(request, configs), holds_on(expression, day))
        .order_by(rank.desc(), db.Work.id, db.ExpressionProvision.ordinal, version.id)
        .limit(limit)
        .offset(offset)
    )
    if request.lang is not None:
        query = query.where(version.language == request.lang)
    if request.jurisdiction is not None:
        query = query.where(db.Work.jurisdiction == request.jurisdiction)
    if request.source is not None:
        query = query.join(db.Source, db.Source.id == db.Work.source_id).where(
            db.Source.key == request.source
        )
    if request.of_class is not None:
        query = query.where(request.of_class)
    if request.work_type is not None:
        query = query.where(db.Work.type == request.work_type)
    if request.work_id is not None:
        query = query.where(db.Work.id == request.work_id)
    if request.kind is not None:
        query = query.where(db.ExpressionProvision.kind == request.kind)
    if request.extent is not None:
        query = query.where(applies_in(request.extent))
    return query


def snippet_of(headline: str) -> tuple[str, str]:
    """A headline as plain text and as escaped HTML with <mark>, on one line."""
    text = " ".join(headline.split())
    plain = text.replace(START, "").replace(STOP, "")
    html = escape(text, quote=True).replace(START, "<mark>").replace(STOP, "</mark>")
    return plain, html


async def headlines(
    session: AsyncSession, q: str, provision_version_ids: Sequence[int]
) -> dict[int, str]:
    """`ts_headline` of each provision version's text, in its own configuration."""
    if not provision_version_ids:
        return {}
    version = db.ProvisionVersion
    headline = func.ts_headline(
        version.search_config,
        func.translate(version.text, START + STOP, ""),
        func.websearch_to_tsquery(version.search_config, q),
        HEADLINE_OPTIONS,
    )
    rows = await session.execute(
        select(version.id, headline.label("headline")).where(version.id.in_(provision_version_ids))
    )
    return {row.id: row.headline for row in rows}


def provision_url(work_id: int, path: str, as_of: date, language: str) -> str:
    return (
        f"{work_url(work_id)}/provisions/{quote(path.lstrip('/'), safe='/')}"
        f"?as_of={as_of.isoformat()}&lang={language}"
    )


@router.get("/search", summary="Search the law", responses=READ_PROBLEMS)
async def search(
    context: Context,
    q: Annotated[
        str,
        Query(
            min_length=1,
            max_length=500,
            description='Web-search syntax: words are ANDed, `"quoted words"` are a phrase, '
            "`or` between words, `-word` excludes. Each provision matches in its own language.",
        ),
    ],
    as_of: Annotated[
        date | None,
        Query(
            description="Search the versions valid on this date. Default: today in each "
            "work's jurisdiction."
        ),
    ] = None,
    lang: Annotated[
        str | None, Query(pattern=LANG_PATTERN, description="Only provisions in this language.")
    ] = None,
    jurisdiction: Annotated[
        str | None, Query(description="Only works of this jurisdiction (`NL`).")
    ] = None,
    source: Annotated[str | None, Query(description="Only works from this source.")] = None,
    class_: Annotated[
        DocumentClass | None,
        Query(alias="class", description=f"Only works of this class {OF_CLASS}"),
    ] = None,
    type: Annotated[str | None, Query(description="Only works of this type (`wet`).")] = None,
    work: Annotated[
        int | None, Query(ge=1, le=2**63 - 1, description="Only this work (its id).")
    ] = None,
    kind: Annotated[
        ProvisionKind | None, Query(description="Only provisions of this kind (`rule`).")
    ] = None,
    extent: Annotated[
        str | None,
        Query(
            description="Only provisions that apply here: a code from `extents` in `GET "
            "/v1/sources`. A provision's own extent goes before its version's."
        ),
    ] = None,
    cursor: Annotated[
        str | None, Query(description="A `next_cursor` from this endpoint, for the next page.")
    ] = None,
    limit: Annotated[int, Query(ge=1, le=100, description="Hits per page.")] = 20,
) -> SearchPage:
    """Provisions that match `q`, best first, with a snippet and the version's provenance."""
    request = SearchRequest(
        q=q,
        lang=language_of(lang),
        jurisdiction=jurisdiction_filter(context, jurisdiction),
        source=source_filter(context, source),
        of_class=class_filter(context, class_),
        work_type=type,
        work_id=work,
        kind=kind,
        extent=extent_filter(context, extent),
    )
    offset = decode_cursor(cursor, SEARCH_CURSOR) if cursor is not None else 0
    if offset >= SEARCH_MAX_HITS:
        invalid(
            "query.cursor",
            "past the hits search serves",
            f"Search serves the first {SEARCH_MAX_HITS:,} hits of a query, best first, and "
            f"this cursor asks for the hits after them. {NARROW} Then page through the "
            "narrower query from its first page.",
        )
    # The page that reaches the cap ends there.
    size = min(limit, SEARCH_MAX_HITS - offset)
    now = context.clock()
    async with read_session(context, hint=SLOW_SEARCH) as session:
        configs = await searchable_configs(session, request)
        if not configs:
            where = f" in the language {request.lang!r}" if request.lang else ""
            invalid(
                "query.q",
                "no word to find",
                f"The query `q` has no word to find{where}: it holds only excluded words "
                "(`-word`), only words too common to be indexed (such as `de` in Dutch or "
                "`the` in English), or no words at all. Such a query would match nearly "
                "every provision, so search refuses it: add a word to find, for example "
                "`huurovereenkomst -pacht`.",
            )
        statement = hits_statement(
            request, now=now, as_of=as_of, limit=size + 1, offset=offset, configs=configs
        )
        rows = (await session.execute(statement)).all()
        has_more = len(rows) > size
        rows = rows[:size]
        works = {
            row.id: row
            for row in await session.scalars(
                select(db.Work).where(db.Work.id.in_({row.work_id for row in rows}))
            )
        }
        expressions = {
            row.id: row
            for row in await session.scalars(
                select(db.Expression).where(
                    db.Expression.id.in_({row.expression_id for row in rows})
                )
            )
        }
        out, missing = await works_out(context, session, list(works.values()))
        effects = await effects_out(
            session, [(row.work_id, expressions[row.expression_id].language) for row in rows]
        )
        snippets = await headlines(session, q, [row.provision_version_id for row in rows])
    hits = []
    for row in rows:
        expression = expressions[row.expression_id]
        on = as_of or today_in(works[row.work_id].jurisdiction, now)
        plain, html = snippet_of(snippets[row.provision_version_id])
        known = effects[row.work_id, expression.language]
        hits.append(
            SearchHit(
                work=out[row.work_id],
                version=Version.of(expression, config_of(context, out[row.work_id].source)),
                provision=HitProvision(
                    path=row.path,
                    number=row.number,
                    heading=row.heading,
                    kind=row.kind,
                    extent=row.extent,
                    state=row.state,
                ),
                as_of=on,
                snippet=plain,
                snippet_html=html,
                rank=float(row.rank),
                url=provision_url(row.work_id, row.path, on, expression.language),
                unapplied_effects=known.newest,
                unapplied_effects_total=known.total,
                missing_versions=newer_than(missing[row.work_id], expression, on)[-1:],
            )
        )
    return SearchPage(
        data=hits,
        has_more=has_more,
        next_cursor=encode_cursor(SEARCH_CURSOR, offset + size) if has_more else None,
    )
