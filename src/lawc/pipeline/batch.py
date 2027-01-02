"""The first batch of a new source: so many documents at most are public until the owner has
looked at them and released the batch (W8).

A new reader can be wrong in a way that no check sees. So clients first see at most `first_batch`
documents of a new source (`source.toml`, at most `MAX_FIRST_BATCH`). A run that would make more
public is held, and nothing of it is published. The owner checks the batch (docs/operations.md
section 2.5) and records the release with `lawc batch release`. From then on there is no limit.

- **A document is a `work`,** however many versions, languages or second names it has.
- **What counts is what clients would see after the run:** every work of the source without a
  tombstone. One that the source withdrew or that the owner took down does not count, and counts
  again when it comes back. A work whose only version is withdrawn does count. The same document
  under two ids of the source is two works.
- **Where it holds:** `over_first_batch` is asked in both transactions that publish (`publish_run`
  and `release_run`), after the run is applied and under the source's publish lock. So it does not
  matter how the run came about, and two runs cannot pass together.
- **The sources of milestone 1** have no first batch (`WITHOUT_FIRST_BATCH`). For them nothing is
  asked of the database.
"""

from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

import lawc.collectors
from lawc.collectors.source_config import (
    MAX_FIRST_BATCH,
    WITHOUT_FIRST_BATCH,
    SourceConfig,
    load_source_config,
)
from lawc.db.models import ChangeEvent, ChangeKind, Work
from lawc.db.models.first_batch import FirstBatchRelease
from lawc.db.repository import work_is_visible

COLLECTORS_DIR = Path(lawc.collectors.__file__).resolve().parent
CHECKLIST = "docs/operations.md section 2.5"


@dataclass(frozen=True, slots=True)
class OverFirstBatch:
    """What a run would do to a source whose first batch is not released."""

    source_key: str
    run_id: int
    works: int
    """How many documents of the source clients would see after the run."""
    limit: int
    batch_run: int | None
    """The run that made public what clients see now. None when they see nothing yet."""

    @property
    def reason(self) -> str:
        """Why the run is not published, and what to do. `lawc.health.causes` knows its start."""
        if self.batch_run is None:
            number = "N"
            first = (
                f"publish a first batch of at most {self.limit} documents, check it with the "
                f"list in {CHECKLIST}"
            )
            which = ", where N is the run that published the batch"
        else:
            number = str(self.batch_run)
            first = f"check what is public now with the list in {CHECKLIST}"
            which = ""
        return (
            f"{self.works} documents of {self.source_key} would be public after this run, and a "
            f"new source has at most {self.limit} until the owner has released its first batch; "
            f"nothing of this run is published, not its first {self.limit} either. Next: {first}, "
            f"and let the owner record the release: `{release_command(self.source_key, number)}`"
            f"{which}. Then `lawc release {self.run_id}` publishes this run"
        )


def release_command(source_key: str, run: str) -> str:
    return f"lawc batch release {source_key} --run {run} --by NAME --why TEXT"


def first_batch_limit(source_key: str, config: SourceConfig | None = None) -> int | None:
    """How many documents the source may have before its release; None for a source that has no
    first batch. Without `config` it reads the source's own `source.toml`.

    `source_key` is the name in the database. Whatever a config says or leaves out, a source that is
    not on the list has a limit, and never one above `MAX_FIRST_BATCH`: a copy of a config is not
    validated.
    """
    if config is None:
        path = COLLECTORS_DIR / source_key / "source.toml"
        config = load_source_config(path) if path.is_file() else None
    limit = config.first_batch if config is not None else None
    if limit is None:
        return None if source_key in WITHOUT_FIRST_BATCH else MAX_FIRST_BATCH
    return min(limit, MAX_FIRST_BATCH)


async def published_works(session: AsyncSession, source_id: int) -> int:
    """The source's works that clients see now: also the hold rule's denominator."""
    count = await session.scalar(
        select(func.count())
        .select_from(Work)
        .where(Work.source_id == source_id, work_is_visible(Work.id))
    )
    return int(count or 0)


async def published_by(session: AsyncSession, source_id: int) -> dict[int, int]:
    """Which runs made the works public that clients see now, and how many each, the most first.
    From the change feed: `expression.run_id` moves on to each later run that sees the text."""
    count = func.count(ChangeEvent.work_id.distinct())
    rows = await session.execute(
        select(ChangeEvent.run_id, count)
        .join(Work, Work.id == ChangeEvent.work_id)
        .where(
            Work.source_id == source_id,
            work_is_visible(Work.id),
            ChangeEvent.kind == ChangeKind.ADDED,
            ChangeEvent.details["scope"].astext == "work",
            ChangeEvent.run_id.is_not(None),
        )
        .group_by(ChangeEvent.run_id)
        .order_by(count.desc(), ChangeEvent.run_id)
    )
    return {run_id: works for run_id, works in rows if run_id is not None}


async def over_first_batch(
    session: AsyncSession,
    *,
    source_id: int,
    source_key: str,
    run_id: int,
    config: SourceConfig | None = None,
) -> OverFirstBatch | None:
    """What is wrong with publishing the run that this session has just applied, or None.

    Call it in the transaction that publishes, after the run is applied and with the source's
    publish lock held."""
    limit = first_batch_limit(source_key, config)
    if limit is None:
        return None
    works = await published_works(session, source_id)
    if works <= limit:
        return None
    released = await session.scalar(
        select(FirstBatchRelease.source_id).where(FirstBatchRelease.source_id == source_id)
    )
    if released is not None:
        return None
    batch_run = next(iter(await published_by(session, source_id)), None)
    return OverFirstBatch(source_key, run_id, works, limit, batch_run)
