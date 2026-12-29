"""The look-back (W71): after its normal documents, a run reads older works again.

A source may describe a work incompletely for a time. The EU's answers lack a work's text
formats or its CELEX number for days, and its modification date does not move when they
return (docs/sources/eu-cellar.md §3.1). Discovery then skips the work, or collects some of
its languages, and after `overlap_hours` nothing looks at it again. The same goes for a
download that failed.

So a run of a source with `schedule.look_back_days` reads the works changed in those days
again (`LooksBack.look_back`) and collects each document that **has no row**:

- A withdrawn document has a row, and a withdrawn work counts as known whole: neither is
  downloaded each day.
- A document that a run of these days refused, or found too large, is left out
  (`lawc.runs.failures`). The normal part tries it again when the source changes it.
- At most `MAX_DOCUMENTS` are tried in one run, the oldest changes first. The works after
  them wait for the next run.

**It never costs the run its normal documents**: whatever goes wrong here ends the look-back
and is recorded, and the run goes on to its verdict. Three things still end the run: a
portal that refuses requests, a lost run lock, and a database that is away.

What it finds is counted apart (`LookedBack`, `run.stats["look_back"]`), so it cannot hide a
feed that went quiet, and its failures do not quarantine a quiet day.
"""

import logging
from collections.abc import Awaitable, Callable, Collection, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lawc.collectors.base import (
    BaseCollector,
    DocRef,
    LooksBack,
)
from lawc.db.models import Expression, Work
from lawc.db.repository import work_is_visible
from lawc.fetch import FetchOutcome
from lawc.fetch.errors import FetchStoppedError, PauseTooLongError
from lawc.runs.cancel import RunCancelledError
from lawc.runs.failures import last_failures

log = logging.getLogger("lawc.runs.look_back")

MAX_DOCUMENTS = 1000
"""Documents one run's look-back tries: about an hour at the EU's pace, and few enough works
that they alone stay under the change threshold."""
REMEMBER_LONGER = timedelta(days=2)
"""Refusals are read over this much more than the look-back's days, so that a document at
their edge is not downloaded once more."""


@dataclass(slots=True)
class LookedBack:
    """What a look-back did. `found` is what had no row: what was tried, plus
    `refused_before`."""

    since: date
    works: int = 0
    found: int = 0
    refused_before: int = 0
    works_waiting: int = 0
    error: str | None = None


async def look_back(
    collector: BaseCollector,
    sessions: async_sessionmaker[AsyncSession],
    source_id: int,
    handle: Callable[[DocRef], Awaitable[None]],
    *,
    tried: Collection[str | None],
) -> LookedBack:
    """Read the works of the last `look_back_days` again and `handle` each document without a
    row, except those the run `tried` already. Raises only what has to end the run."""
    now, days = datetime.now(UTC), timedelta(days=collector.config.schedule.look_back_days)
    since = datetime.combine((now - days).date(), time(), tzinfo=UTC)
    looked = LookedBack(since.date())
    try:
        if not isinstance(collector, LooksBack):
            looked.error = f"the collector of {collector.config.key} cannot look back"
        else:
            await _look(collector, since, sessions, source_id, handle, tried, looked)
    except (SQLAlchemyError, RunCancelledError):
        raise
    except Exception as error:
        if _ends_the_run(collector, error):
            raise
        looked.error = f"{type(error).__name__}: {error}"
    if looked.error is not None:
        log.warning(
            "the look-back ended early, and the run goes on without the rest: %s",
            looked.error,
            extra={"source": collector.config.key},
        )
    return looked


def _ends_the_run(collector: BaseCollector, error: Exception) -> bool:
    """A closed portal, a lost lock or an absent database. A long pause does not: the run
    asks nothing more after the look-back."""
    if isinstance(error, FetchStoppedError):
        return not isinstance(error, PauseTooLongError)
    return collector.http.outcomes[FetchOutcome.BLOCKED.value] > 0


async def _look(
    collector: LooksBack,
    since: datetime,
    sessions: async_sessionmaker[AsyncSession],
    source_id: int,
    handle: Callable[[DocRef], Awaitable[None]],
    tried: Collection[str | None],
    looked: LookedBack,
) -> None:
    async with sessions() as session:
        failures = await last_failures(session, source_id, since=since - REMEMBER_LONGER)
    refused = {document for document, failure in failures.items() if failure.refused}
    count = 0
    async for batch in collector.look_back(since):
        async with sessions() as session:
            untried = [ref for ref in batch.refs if ref.expression_native_id not in tried]
            new = await _without_a_row(session, source_id, untried)
        wanted = [ref for ref in new if ref.expression_native_id not in refused]
        if count + len(wanted) > MAX_DOCUMENTS:
            looked.works_waiting = batch.works + batch.left
            return
        looked.works += batch.works
        looked.found += len(new)
        looked.refused_before += len(new) - len(wanted)
        for ref in wanted:
            count += 1
            await handle(ref)


async def _without_a_row(
    session: AsyncSession, source_id: int, refs: Sequence[DocRef]
) -> list[DocRef]:
    """The documents that no run published, not even one withdrawn since."""
    if not refs:
        return []
    in_source = (Work.source_id == source_id, Work.native_id.in_({ref.native_id for ref in refs}))
    rows = await session.execute(
        select(Work.native_id, Expression.native_id)
        .join(Expression, Expression.work_id == Work.id)
        .where(*in_source, Expression.native_id.in_({ref.expression_native_id for ref in refs}))
    )
    known = {(work, document) for work, document in rows}
    withdrawn = await session.scalars(
        select(Work.native_id).where(*in_source, ~work_is_visible(Work.id))
    )
    gone = set(withdrawn)
    return [
        ref
        for ref in refs
        if ref.native_id not in gone and (ref.native_id, ref.expression_native_id) not in known
    ]
