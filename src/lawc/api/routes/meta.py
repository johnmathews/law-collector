"""What law-collector covers, how fresh it is, and how much a key has used (docs/api.md §7).

- `GET /v1/jurisdictions`: each jurisdiction and its sources, from the registry.
- `GET /v1/sources`: each source, with its licence and the attribution clients show.
- `GET /v1/sources/{key}/status`: a source's freshness, read from its runs in the
  database: the latest run, the latest run that got a verdict, and the latest run whose
  changes were published.
- `GET /v1/usage`: the caller's quota and its usage by day. Not counted.

All four need a key; the first three count against its quota.
"""

from datetime import timedelta
from typing import Annotated, Self

from fastapi import Depends, Query
from pydantic import AwareDatetime, BaseModel, Field
from sqlalchemy import ColumnElement, select

from lawc.api.auth import ApiCaller, ApiContext, api_context
from lawc.api.errors import ProblemError, problem_responses, problem_type
from lawc.api.metering import (
    authenticated,
    metered_router,
    reset_at,
    unmetered_router,
    usage_between,
    utc_day,
)
from lawc.api.provenance import Licence
from lawc.collectors.countries import countries
from lawc.collectors.registry import RegisteredSource, UnknownSourceError
from lawc.db.models import Run, RunKind, RunStatus, RunVerdict, Source
from lawc.product import PRODUCT
from lawc.runs.copies import COPIES

UNKNOWN_SOURCE = problem_type(
    "unknown-source",
    404,
    "Unknown source",
    f"No source has this key. GET /v1/sources lists every source {PRODUCT} collects.",
)

coverage = metered_router(tags=["Coverage"])
account = unmetered_router(tags=["Usage"])
routers = (coverage, account)


# --- jurisdictions and sources ----------------------------------------------------- #


class Jurisdiction(BaseModel):
    """A jurisdiction and the sources collected for it."""

    code: str = Field(description="The jurisdiction's code: ISO 3166-1 alpha-2, or `EU`.")
    name: str | None = Field(description=f"Its English name, when {PRODUCT} knows it.")
    sources: list[str] = Field(description="The keys of its sources (see `GET /v1/sources`).")


class JurisdictionList(BaseModel):
    """Every jurisdiction with at least one source."""

    data: list[Jurisdiction]


class Extent(BaseModel):
    """A part of the country that a source's texts can apply to."""

    code: str = Field(description="Its code, as `extent` gives it: ISO 3166-2 where one exists.")
    name: str = Field(description="Its name.")


class SourceInfo(BaseModel):
    """A source, and the terms its data is published under."""

    key: str = Field(description="The source's key, such as `nl_bwb`.")
    name: str = Field(description="The source's name.")
    jurisdiction: str = Field(description="The code of the jurisdiction the source covers.")
    description: str | None = Field(description="What the source publishes.")
    enabled: bool = Field(
        description=f"Whether {PRODUCT} collects from it on a schedule. A disabled source "
        "keeps the data collected before."
    )
    extents: list[Extent] = Field(
        description="The parts of the country it gives as `extent`, and the values of the filter "
        "`extent`. Empty for a source that does not say where a text applies."
    )
    licence: Licence = Field(description="The licence the source publishes under.")
    attribution: str = Field(
        description="The attribution the source asks for. Show it wherever its text is shown."
    )
    status_url: str = Field(description="Where to read how fresh the source's data is.")

    @classmethod
    def of(cls, source: RegisteredSource) -> Self:
        config = source.config
        return cls(
            key=config.key,
            name=config.name,
            jurisdiction=config.jurisdiction,
            description=config.description,
            enabled=config.enabled,
            extents=[Extent(code=code, name=name) for code, name in config.extents.items()],
            licence=Licence.of(config),
            attribution=config.licence.attribution,
            status_url=f"/v1/sources/{config.key}/status",
        )


class SourceList(BaseModel):
    """Every source the API's data is collected from."""

    data: list[SourceInfo]


Context = Annotated[ApiContext, Depends(api_context)]


@coverage.get("/jurisdictions", summary="List jurisdictions")
async def list_jurisdictions(context: Context) -> JurisdictionList:
    """Each jurisdiction that has a source, with the keys of its sources."""
    by_code: dict[str, list[str]] = {}
    for source in context.registry.public():
        by_code.setdefault(source.config.jurisdiction, []).append(source.key)
    return JurisdictionList(
        data=[
            Jurisdiction(
                code=code,
                name=country.name if (country := countries().get(code)) else None,
                sources=sorted(keys),
            )
            for code, keys in sorted(by_code.items())
        ]
    )


@coverage.get("/sources", summary="List sources")
async def list_sources(context: Context) -> SourceList:
    """Each source, its licence, and the attribution to show with its text."""
    public = sorted(context.registry.public(), key=lambda source: source.key)
    return SourceList(data=[SourceInfo.of(source) for source in public])


# --- a source's status ------------------------------------------------------------- #


def run_reason(status: RunStatus, verdict: RunVerdict | None) -> str:
    """What a run's outcome means for a client, in fixed words.

    The run's own `verdict_reason` is for the operator: it can quote internal errors, so
    it is never shown.
    """
    if status is RunStatus.RUNNING:
        return "The run is in progress."
    if verdict is RunVerdict.PUBLISHABLE:
        return "The run passed its health checks; its changes were published."
    if verdict is RunVerdict.QUARANTINED:
        return (
            "The run failed its health checks, so nothing from it was published. The API "
            "serves the last published data."
        )
    if verdict is RunVerdict.HELD:
        return "The run's changes are held for review before they are published."
    if verdict is RunVerdict.BLOCKED:
        return (
            f"The source refused {PRODUCT}'s requests, so nothing new was collected. "
            f"{PRODUCT} backs off and retries."
        )
    if status is RunStatus.CANCELLED:
        return "The run was cancelled before it finished; nothing from it was published."
    if status is RunStatus.FAILED:
        return "The run failed before its health checks; nothing from it was published."
    return "The run finished and is waiting for its verdict."


class RunSummary(BaseModel):
    """One collection run of a source, as a client sees it."""

    kind: RunKind = Field(description="What started the run: `scheduled`, `manual`, or `backfill`.")
    status: RunStatus = Field(description="`running`, `succeeded`, `failed`, or `cancelled`.")
    started_at: AwareDatetime = Field(description="When the run started (UTC).")
    finished_at: AwareDatetime | None = Field(
        description="When the run finished (UTC); null while it runs."
    )
    verdict: RunVerdict | None = Field(
        description="The health verdict: `publishable` (published), `quarantined` (failed "
        "its checks, nothing published), `held` (waits for review), `blocked` (the source "
        f"refused {PRODUCT}). Null until the run is judged."
    )
    reason: str = Field(description="What the run's outcome means for a client.")

    @classmethod
    def of(cls, run: Run) -> Self:
        return cls(
            kind=run.kind,
            status=run.status,
            started_at=run.started_at,
            finished_at=run.finished_at,
            verdict=run.verdict,
            reason=run_reason(run.status, run.verdict),
        )


class SourceStatus(BaseModel):
    """How fresh a source's data is, from its runs."""

    source: str = Field(description="The source's key.")
    enabled: bool = Field(description=f"Whether {PRODUCT} collects from it on a schedule.")
    checked_at: AwareDatetime = Field(description="When this status was read (UTC).")
    last_run: RunSummary | None = Field(
        description="The latest run, in any state; null if the source never ran."
    )
    last_judged_run: RunSummary | None = Field(
        description="The latest run with a health verdict, published or not."
    )
    last_published_run: RunSummary | None = Field(
        description="The latest run whose changes were published: the data is at least as "
        "fresh as its `finished_at`."
    )


async def _latest(
    context: ApiContext, source_key: str, *conditions: ColumnElement[bool], by_finish: bool = False
) -> Run | None:
    """The source's run that started (or, `by_finish`, finished) last, among `conditions`.

    A run that only kept copies, before the source published, is none of a client's: it never
    gets a verdict, and nobody waits for one."""
    order = Run.finished_at.desc() if by_finish else Run.started_at.desc()
    async with context.session_factory() as session:
        return await session.scalar(
            select(Run)
            .join(Source, Source.id == Run.source_id)
            .where(Source.key == source_key, ~Run.stats.has_key(COPIES), *conditions)
            .order_by(order, Run.id.desc())
            .limit(1)
        )


@coverage.get(
    "/sources/{key}/status",
    summary="Get a source's freshness",
    responses=problem_responses(404),
)
async def get_source_status(key: str, context: Context) -> SourceStatus:
    """The source's latest run, its latest judged run, and its latest published run."""
    public = context.registry.public()
    try:
        source = public.get(key)
    except UnknownSourceError:
        known = ", ".join(sorted(public.keys())) or "none"
        raise ProblemError(
            UNKNOWN_SOURCE,
            f"No source has the key {key!r}. The known sources are: {known}. GET /v1/sources "
            "lists them with their details.",
        ) from None
    last = await _latest(context, key)
    judged = await _latest(context, key, Run.verdict.is_not(None))
    # The health gauge's rule (lawc.health.last_good_runs): the publishable run that
    # finished last, which is not always the one that started last.
    published = await _latest(
        context,
        key,
        Run.verdict == RunVerdict.PUBLISHABLE,
        Run.finished_at.is_not(None),
        by_finish=True,
    )
    return SourceStatus(
        source=key,
        enabled=source.config.enabled,
        checked_at=context.clock(),
        last_run=RunSummary.of(last) if last else None,
        last_judged_run=RunSummary.of(judged) if judged else None,
        last_published_run=RunSummary.of(published) if published else None,
    )


# --- usage ------------------------------------------------------------------------- #


class KeyInfo(BaseModel):
    """The key the request was made with."""

    prefix: str = Field(description="The key's public prefix, the part after `lawc_`.")
    owner: str = Field(description="Who the key was issued to.")
    label: str | None = Field(description="The key's label, if it has one.")


class Quota(BaseModel):
    """The key's daily quota and what is left of it today."""

    requests_per_day: int = Field(description="Counted requests allowed per UTC day.")
    used_today: int = Field(description="Counted requests made today (UTC).")
    remaining_today: int = Field(description="Counted requests left today.")
    resets_at: AwareDatetime = Field(description="When the quota resets: the next 00:00 UTC.")


class DayCount(BaseModel):
    """One UTC day of the key's requests."""

    date: str = Field(description="The UTC day, `YYYY-MM-DD`.")
    requests: int = Field(description="Requests counted toward the quota.")
    throttled: int = Field(description="Requests refused because the quota was used up.")


class Usage(BaseModel):
    """The key's quota and its requests per UTC day, oldest first."""

    key: KeyInfo
    quota: Quota
    days: list[DayCount] = Field(description="One entry per day, oldest first, today last.")


@account.get("/usage", summary="Get your usage")
async def get_usage(
    caller: Annotated[ApiCaller, Depends(authenticated)],
    context: Context,
    days: Annotated[
        int, Query(ge=1, le=366, description="How many UTC days to report, today included.")
    ] = 30,
) -> Usage:
    """Your key's daily quota and its requests per day. This request is not counted."""
    now = context.clock()
    today = utc_day(now)
    counts = await usage_between(
        context.session_factory, caller.key_id, today - timedelta(days=days - 1), today
    )
    used = counts[-1].requests
    return Usage(
        key=KeyInfo(prefix=caller.prefix, owner=caller.owner, label=caller.label),
        quota=Quota(
            requests_per_day=caller.daily_quota,
            used_today=used,
            remaining_today=max(0, caller.daily_quota - used),
            resets_at=reset_at(now),
        ),
        days=[
            DayCount(date=count.day.isoformat(), requests=count.requests, throttled=count.throttled)
            for count in counts
        ],
    )
