"""The look-back (W71): after its normal documents, a run reads older works again.

A source may describe a work incompletely for a time. The EU's answers lack a work's text
formats or its CELEX number for days, and its modification date does not move when they
return (docs/sources/eu-cellar.md §3.1). Discovery then skips the work, or collects some of
its languages, and after `overlap_hours` nothing looks at it again. The same goes for a
download that failed.

So a run of a source with `schedule.look_back_days` reads the works changed in those days
again (`LooksBack.look_back`) and collects each document that **has no row**, and each whose
published text **stayed because the new file was a second choice** (`_texts_to_read_again`),
once the source lists a better file:

- A withdrawn document has a row, and a withdrawn work counts as known whole: neither is
  downloaded each day.
- A document that a run of these days refused is left out while the source describes it the
  same way (`lawc.runs.failures`), and one with an unknown mark while the list of marks is the
  same too.
- A document of a work that is published under another id is not collected: that would open
  a second work beside it. It is named in the run's row.
- The oldest changes go first. A document whose download failed before goes after all
  others, the one tried longest ago first, so that a few that always fail do not use up the
  limit each day.

**It ends early** after `MAX_DOCUMENTS`, after `MAX_TIME`, or when `MAX_FAILURES_IN_A_ROW`
downloads fail one after the other: each can take many seconds of retries, and the day's
documents wait for it. A file that does not exist is no such failure. A portal that stays
silent for too long ends it too (`lawc.fetch.silence`). The rest waits for the next run.

**It never costs the run its normal documents**: whatever goes wrong here ends the look-back
and is recorded, and the run goes on to its verdict. Three things still end the run: a
portal that refuses requests, a lost run lock, and a database that is away.

What it finds is counted apart (`LookedBack`, `run.stats["look_back"]`), so it cannot hide a
feed that went quiet, and its failures do not quarantine a quiet day.
"""

import logging
from collections.abc import Awaitable, Callable, Collection, Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta

from sqlalchemy import select, tuple_
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lawc.collectors.base import BaseCollector, DocRef, LookBackBatch, LooksBack
from lawc.collectors.marks import FileChecks
from lawc.db.models import Expression, IdentifierAlias, Run, Work
from lawc.db.repository import expression_not_tombstoned, work_is_visible
from lawc.fetch import Clock, FetchOutcome
from lawc.fetch.errors import FetchStoppedError, NoAnswerError, PauseTooLongError
from lawc.runs.cancel import RunCancelledError
from lawc.runs.failures import made_from, storable, tried_before

log = logging.getLogger("lawc.runs.look_back")

MAX_DOCUMENTS = 1000
"""Documents one run's look-back tries: about an hour at the EU's pace, and few enough works
that they alone stay under the change threshold."""
MAX_TIME = timedelta(minutes=90)
"""No new request after this: `MAX_DOCUMENTS` at a slow portal, with half an hour to spare."""
MAX_FAILURES_IN_A_ROW = 10
REMEMBER_LONGER = timedelta(days=2)
"""Failures are read over this much more than the look-back's days, so that a document at
their edge is not downloaded once more."""


@dataclass(slots=True)
class LookedBack:
    """What a look-back did. `found` is what had no row, and the `texts_again` that may have
    changed since: what was tried, `refused_before`, `other_work` and `documents_waiting`."""

    since: date
    works: int = 0
    found: int = 0
    texts_again: int = 0
    refused_before: int = 0
    other_work: list[str] = field(default_factory=list)
    documents_waiting: int = 0
    works_waiting: int = 0
    unlisted: str | None = None
    """What the collector says of the lists it could not read."""
    error: str | None = None
    """What ended the look-back early."""

    def listed(self, works: int, unlisted: str | None) -> None:
        """What came of the source's lists (`lawc.collectors.base.Listed`)."""
        self.works_waiting, self.unlisted = works, unlisted

    @property
    def not_whole(self) -> str | None:
        """Why it is not complete, whatever ended it: the lists come first."""
        return "; ".join(filter(None, (self.unlisted, self.error))) or None


Handle = Callable[[DocRef], Awaitable[bool | None]]
"""Collect one document. True when its file came, False when the download failed, None when
the portal says that there is no such file: that is no outage, and no proof against one."""


def first_day(collector: BaseCollector) -> datetime:
    """The start of the day `look_back_days` ago (UTC)."""
    days = timedelta(days=collector.config.schedule.look_back_days)
    return datetime.combine((datetime.now(UTC) - days).date(), time(), tzinfo=UTC)


async def look_back(
    collector: BaseCollector,
    sessions: async_sessionmaker[AsyncSession],
    source_id: int,
    handle: Handle,
    *,
    since: datetime,
    tried: Collection[str | None],
    clock: Clock,
    looked: LookedBack,
) -> None:
    """Read the works changed since `since` again and `handle` each document without a row,
    except those the run `tried` already. `looked` says what it did, also when it raises:
    only what has to end the run."""
    try:
        if not isinstance(collector, LooksBack):
            looked.error = f"the collector of {collector.config.key} cannot look back"
        else:
            trying = _Trying(handle, clock, looked)
            await _look(collector, collector.checks, since, sessions, source_id, trying, tried)
    except (SQLAlchemyError, RunCancelledError):
        raise
    except Exception as error:
        looked.error = f"{type(error).__name__}: {error}"
        if _ends_the_run(collector, error):
            raise
    if looked.not_whole is not None:
        log.warning(
            "the look-back is not complete, and the run goes on without the rest: %s",
            looked.not_whole,
            extra={"source": collector.config.key},
        )


def _ends_the_run(collector: BaseCollector, error: Exception) -> bool:
    """A closed portal, a lost lock or an absent database. A long pause or a silent portal does
    not: the run asks nothing more after the look-back."""
    if isinstance(error, FetchStoppedError):
        return not isinstance(error, PauseTooLongError | NoAnswerError)
    return collector.http.outcomes[FetchOutcome.BLOCKED.value] > 0


class _Trying:
    """Tries documents until a limit is reached."""

    def __init__(self, handle: Handle, clock: Clock, looked: LookedBack) -> None:
        self.looked = looked
        self._handle, self._clock = handle, clock
        self._until = clock.monotonic() + MAX_TIME.total_seconds()
        self._left = MAX_DOCUMENTS
        self._failures = 0

    def may_go_on(self) -> bool:
        if self._failures >= MAX_FAILURES_IN_A_ROW:
            self.looked.error = f"{self._failures} downloads in a row failed"
        elif self._clock.monotonic() >= self._until:
            self.looked.error = f"it took more than {MAX_TIME.total_seconds() / 60:.0f} minutes"
        return self._left > 0 and self.looked.error is None

    async def documents(self, refs: Iterable[DocRef]) -> None:
        for ref in refs:
            if not self.may_go_on():
                return
            self._left -= 1
            self.looked.documents_waiting -= 1
            came = await self._handle(ref)
            if came is not None:
                self._failures = 0 if came else self._failures + 1


async def _look(
    collector: LooksBack,
    checks: FileChecks | None,
    since: datetime,
    sessions: async_sessionmaker[AsyncSession],
    source_id: int,
    trying: _Trying,
    tried: Collection[str | None],
) -> None:
    looked = trying.looked
    async with sessions() as session:
        before = await tried_before(session, source_id, since - REMEMBER_LONGER)
        texts = await _texts_to_read_again(session, source_id, since - REMEMBER_LONGER)
    last: list[tuple[int, DocRef]] = []
    async for batch in collector.look_back(since, trying.may_go_on, looked.listed):
        looked.works += batch.works
        looked.works_waiting = batch.left
        async with sessions() as session:
            new, elsewhere = await _to_collect(session, source_id, batch, tried, texts)
        refused = before.refused
        wanted = [
            ref
            for ref in new
            if refused.get(_id(ref), set()).isdisjoint({made_from(ref), made_from(ref, checks)})
        ]
        looked.found += len(new) + len(elsewhere)
        looked.texts_again += sum(_id(ref) in texts for ref in new)
        looked.other_work += elsewhere
        looked.refused_before += len(new) - len(wanted)
        looked.documents_waiting += len(wanted)
        last += [(run, ref) for ref in wanted if (run := before.not_downloaded.get(_id(ref)))]
        await trying.documents(ref for ref in wanted if _id(ref) not in before.not_downloaded)
        if batch.left and not trying.may_go_on():
            return
    await trying.documents(ref for _, ref in sorted(last, key=lambda item: item[0]))


def _id(ref: DocRef) -> str:
    """The document's id as a run's row holds it."""
    return storable(str(ref.expression_native_id))


async def _texts_to_read_again(
    session: AsyncSession, source_id: int, since: datetime
) -> frozenset[str]:
    """The documents whose text a run since `since` left as it was, because the source gave
    only a second choice of file (`ChangeSummary.kept_texts`), and that no run has read from a
    better one since: a kept text keeps the retrieval time of its own file."""
    runs = await session.execute(
        select(Run.started_at, Run.stats["publish"]["kept_texts"])
        .where(Run.source_id == source_id, Run.started_at >= since)
        .order_by(Run.id)
    )
    kept = {document: started_at for started_at, texts in runs for document in texts or ()}
    if not kept:
        return frozenset()
    rows = await session.execute(
        select(Expression.native_id, Expression.retrieved_at)
        .join(Work, Work.id == Expression.work_id)
        .where(
            Work.source_id == source_id,
            Expression.native_id.in_(kept),
            expression_not_tombstoned(Expression.id),
        )
    )
    return frozenset(name for name, at in rows if name is not None and at < kept[name])


async def _to_collect(
    session: AsyncSession,
    source_id: int,
    batch: LookBackBatch,
    tried: Collection[str | None],
    texts: Collection[str],
) -> tuple[list[DocRef], list[str]]:
    """The documents that no run published, not even one withdrawn since, and those of `texts`
    for which the source lists a better file now. Those of a work that is published under
    another id come apart, by their own id.

    An id that the database cannot store has no row: `storable` lets the question be asked,
    and staging then refuses the document alone."""
    refs = [ref for ref in batch.refs if ref.expression_native_id not in tried]
    if not refs:
        return [], []
    works = await session.execute(
        select(Work.native_id, Work.id, work_is_visible(Work.id)).where(
            Work.source_id == source_id,
            Work.native_id.in_({storable(ref.native_id) for ref in refs}),
        )
    )
    by_id = {native_id: (work, visible) for native_id, work, visible in works}
    aliases = {
        storable(document): (storable(scheme), storable(value))
        for document, (scheme, value) in batch.aliases.items()
    }
    named = await session.execute(
        select(IdentifierAlias.scheme, IdentifierAlias.value, Work.id, work_is_visible(Work.id))
        .join(Work, Work.id == IdentifierAlias.work_id)
        .where(
            Work.source_id == source_id,
            tuple_(IdentifierAlias.scheme, IdentifierAlias.value).in_(set(aliases.values())),
        )
    )
    by_alias = {(scheme, value): (work, visible) for scheme, value, work, visible in named}
    candidates = {work for work, _ in (*by_id.values(), *by_alias.values())}
    rows = await session.execute(
        select(Expression.work_id, Expression.native_id).where(
            Expression.work_id.in_(candidates), Expression.native_id.in_({_id(ref) for ref in refs})
        )
    )
    known = {(work, document) for work, document in rows}
    new: list[DocRef] = []
    elsewhere: list[str] = []
    for ref in refs:
        own = by_id.get(storable(ref.native_id))
        other = by_alias.get(aliases.get(_id(ref), ("", "")))
        found = [work for work in (own, other) if work is not None]
        if own is not None and own[1] and (own[0], _id(ref)) in known and _id(ref) in texts:
            if ref.expression_native_id not in batch.second_choice:
                new.append(ref)
            continue
        if any(not visible or (work, _id(ref)) in known for work, visible in found):
            continue
        if other is not None and other != own:
            elsewhere.append(_id(ref))
        else:
            new.append(ref)
    return new, elsewhere
