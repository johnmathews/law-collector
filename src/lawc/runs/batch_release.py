"""`lawc batch release <source> --run N --by NAME --why TEXT`: the owner says that the first batch
of a new source is right, so its limit ends (`lawc.pipeline.batch`).

Only the owner gives the word for it, after the checks of docs/operations.md section 2.5. A program
cannot see whether they were done. This one only records who said so, and refuses what cannot be
right: no published batch, a run that does not hold it, a second release, and a batch of which the
second reading found a difference, could not compare a text, or met a mark that nobody knows.

`lawc batch show <source>` lists the documents that the owner has to judge (`show_batch`).

There is one release for each source, for good. It takes the source's publish lock, so that what it
counts is what is public.
"""

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lawc.collectors.registry import RegisteredSource
from lawc.db.models import Expression, Run, RunVerdict, Source, Work
from lawc.db.models.first_batch import FirstBatchRelease
from lawc.db.models.text_check import CheckState
from lawc.db.repository import expression_is_visible
from lawc.db.text_check import count_unread, unknown_names, unsaved
from lawc.digest.names import named
from lawc.pipeline.batch import first_batch_limit, published_by, published_works
from lawc.pipeline.publish import source_publish_lock
from lawc.runs.rates import AMSTERDAM
from lawc.runs.source_metrics import open_text_figures
from lawc.runs.text_check import STATS_KEY, second_reader

log = logging.getLogger("lawc.runs")


class BatchReleaseRefusedError(ValueError):
    """The release is not recorded. The message says why, and what to do."""


@dataclass(frozen=True, slots=True)
class SecondReading:
    """What is open now about the source's published texts. All three are 0 at a release."""

    differs: int
    not_compared: int
    unknown_marks: int


@dataclass(frozen=True, slots=True)
class BatchReleased:
    """What was recorded."""

    source_key: str
    run_id: int
    works: int
    by: str
    why: str
    at: datetime
    second_reading: SecondReading

    def summary(self) -> dict[str, Any]:
        """JSON-ready values (the CLI prints them)."""
        found = self.second_reading
        return {
            "source": self.source_key,
            "run_id": self.run_id,
            "documents": self.works,
            "released_by": self.by,
            "why": self.why,
            "released_at": self.at.isoformat(),
            "second_reading": {
                "differs": found.differs,
                "not_compared": found.not_compared,
                "unknown_marks": found.unknown_marks,
            },
        }


@dataclass(frozen=True, slots=True)
class BatchDocument:
    """A public document of the batch, as a person knows it."""

    name: str
    link: str
    """The portal's page about it, or else the address that we got it from."""
    type: str
    versions: int


@dataclass(frozen=True, slots=True)
class Batch:
    """What is public of a source whose first batch is not released."""

    source_key: str
    limit: int
    runs: dict[int, int]
    """The runs that made the documents public, and how many each."""
    documents: tuple[BatchDocument, ...]

    def lines(self) -> list[str]:
        """A line for each document, for a person, after one that says how many there are."""
        by = ", ".join(f"run {run} ({n})" for run, n in self.runs.items())
        head = (
            f"{self.source_key}: {len(self.documents)} documents, at most {self.limit} before the "
            f"release. Published by {by}"
        )
        return [
            head,
            *(
                f"{d.name} | {d.link} | {d.type} | {d.versions} version{'s' * (d.versions != 1)}"
                for d in self.documents
            ),
        ]

    def summary(self) -> dict[str, Any]:
        """JSON-ready values (the CLI prints them)."""
        return {
            "source": self.source_key,
            "limit": self.limit,
            "published_by": [{"run": run, "documents": n} for run, n in self.runs.items()],
            "documents": [
                {"name": d.name, "link": d.link, "type": d.type, "versions": d.versions}
                for d in self.documents
            ],
        }


async def show_batch(
    session_factory: async_sessionmaker[AsyncSession], source: RegisteredSource
) -> Batch:
    """The public documents of `source`, by type and name. Writes nothing.

    Raises BatchReleaseRefusedError for a source without an open batch."""
    key = source.key
    limit = first_batch_limit(key, source.config)
    if limit is None:
        raise BatchReleaseRefusedError(_no_batch(key))
    async with session_factory() as session:
        source_id = await session.scalar(select(Source.id).where(Source.key == key))
        if source_id is None:
            raise BatchReleaseRefusedError(_nothing(key))
        if (earlier := await session.get(FirstBatchRelease, source_id)) is not None:
            raise BatchReleaseRefusedError(_released_before(key, earlier))
        rows = await session.execute(
            select(Work.id, Work.native_id, Work.type, Expression)
            .join(Expression, Expression.work_id == Work.id)
            .where(Work.source_id == source_id, expression_is_visible(Expression.id, Work.id))
            .order_by(Work.id, Expression.valid_from.desc(), Expression.id.desc())
        )
        texts: dict[int, list[Any]] = {}
        for row in rows:
            texts.setdefault(row.id, []).append(row)
        runs = await published_by(session, source_id)
    if not texts:
        raise BatchReleaseRefusedError(_nothing(key))
    documents = [_document(key, rows) for rows in texts.values()]
    return Batch(
        key, limit, runs, tuple(sorted(documents, key=lambda d: (d.type, d.name.casefold())))
    )


async def release_batch(
    session_factory: async_sessionmaker[AsyncSession],
    source: RegisteredSource,
    run_id: int,
    *,
    by: str,
    why: str,
) -> BatchReleased:
    """Record that `by` released the first batch of `source`, which run `run_id` published.

    Raises BatchReleaseRefusedError, and then nothing is written."""
    by, why = by.strip(), why.strip()
    for name, value in (("by", by), ("why", why)):
        if not value:
            msg = f"--{name} is empty; it goes into the record"
            raise BatchReleaseRefusedError(msg)
    key = source.key
    if first_batch_limit(key, source.config) is None:
        raise BatchReleaseRefusedError(_no_batch(key))
    async with session_factory.begin() as session:
        source_id = await session.scalar(select(Source.id).where(Source.key == key))
        if source_id is None:
            raise BatchReleaseRefusedError(_nothing(key))
        await source_publish_lock(session, source_id)
        if (earlier := await session.get(FirstBatchRelease, source_id)) is not None:
            raise BatchReleaseRefusedError(_released_before(key, earlier))
        works = await published_works(session, source_id)
        if not works:
            raise BatchReleaseRefusedError(_nothing(key))
        runs = await published_by(session, source_id)
        await _refuse_run(session, source_id, key, run_id, works, runs)
        found = await _second_reading(session, source, runs)
        row = FirstBatchRelease(
            source_id=source_id, run_id=run_id, works=works, released_by=by, why=why
        )
        session.add(row)
        await session.flush()
        await session.refresh(row)
        at = row.released_at
    log.warning(
        "first batch released",
        extra={"source": key, "run_id": run_id, "works": works, "by": by, "why": why},
    )
    return BatchReleased(key, run_id, works, by, why, at, found)


def _document(key: str, rows: list[Any]) -> BatchDocument:
    """One document by the title of its newest version."""
    newest: Expression = rows[0].Expression
    known = named(key, rows[0].native_id, title=newest.title)
    return BatchDocument(
        name=known.name,
        link=known.url or newest.authentic_url or newest.source_url,
        type=rows[0].type,
        versions=len(rows),
    )


def _no_batch(key: str) -> str:
    return f"{key} has no first batch: it was public before new sources had one"


def _nothing(key: str) -> str:
    return (
        f"nothing of {key} is published, so there is no batch to release. Publish one first "
        "(docs/operations.md section 2.5)"
    )


def _released_before(key: str, earlier: FirstBatchRelease) -> str:
    when = f"{earlier.released_at.astimezone(AMSTERDAM):%-d %B %Y at %H:%M %Z}"
    return (
        f"{earlier.released_by} released the first batch of {key} on {when}, with run "
        f"{earlier.run_id}: {earlier.why}. There is one release for each source"
    )


async def _refuse_run(
    session: AsyncSession,
    source_id: int,
    key: str,
    run_id: int,
    works: int,
    runs: dict[int, int],
) -> None:
    """Refuse a run that is not the one that the owner has looked at: the published run of this
    source that made most of the public documents public."""
    run = (
        await session.execute(
            select(Run.source_id, Source.key, Run.verdict)
            .join(Source, Source.id == Run.source_id)
            .where(Run.id == run_id)
        )
    ).one_or_none()
    if run is None:
        msg = f"there is no run {run_id}"
        raise BatchReleaseRefusedError(msg)
    if run.source_id != source_id:
        msg = f"run {run_id} is of {run.key}, not of {key}"
        raise BatchReleaseRefusedError(msg)
    if run.verdict is not RunVerdict.PUBLISHABLE:
        state = "not judged yet" if run.verdict is None else run.verdict.value
        msg = f"run {run_id} is {state}, so nothing of it is published"
        raise BatchReleaseRefusedError(msg)
    mine = runs.get(run_id, 0)
    largest = next(iter(runs), run_id)
    if mine and mine >= runs[largest]:
        return
    msg = (
        f"run {run_id} published {mine or 'none'} of the {works} documents of {key} that are "
        "public now"
    )
    if largest != run_id:
        msg += f"; run {largest} published {runs[largest]} of them. Check that one, and name it"
    raise BatchReleaseRefusedError(msg)


async def _marks_without_room(session: AsyncSession, key: str) -> int:
    """How often a run met an unknown mark after its row had `MAX_NAMES`, for the runs that read the
    public texts last. Such a mark has no name here, so the code cannot be seen to have learned it:
    only a later reading of the same texts settles it."""
    counts = await session.scalars(
        select(Run.stats[STATS_KEY]["unknown_left_out"]).where(Run.id.in_(_read_last(key)))
    )
    return sum(count or 0 for count in counts)


def _read_last(key: str) -> Select[int | None]:
    """The runs that read the public texts of a source last."""
    return (
        select(Expression.run_id)
        .join(Work, Work.id == Expression.work_id)
        .join(Source, Source.id == Work.source_id)
        .where(
            Source.key == key,
            Expression.run_id.is_not(None),
            expression_is_visible(Expression.id, Expression.work_id),
        )
        .distinct()
    )


async def _second_reading(
    session: AsyncSession, source: RegisteredSource, runs: dict[int, int]
) -> SecondReading:
    """What is open about the public texts; refuses anything that is not 0. These are the figures
    of the alerts (docs/health.md section 9): a difference that somebody settled is not in them."""
    key, reader = source.key, second_reader(source)
    # Those that made the documents public, and those that replaced their texts since.
    asked = {*runs, *(run for run in await session.scalars(_read_last(key)) if run is not None)}
    rows = await session.execute(
        select(Run.id).where(Run.id.in_(asked), Run.stats.has_key(STATS_KEY))
    )
    compared = set(rows.scalars())
    without = [run_id for run_id in sorted(asked) if reader is None or run_id not in compared]
    if reader is None or without:
        msg = (
            f"nothing compared the texts of run {without[0]} with their files, so nobody knows "
            "whether they are right. Collect them again with a second reading "
            "(docs/collectors.md section 5.1)"
        )
        raise BatchReleaseRefusedError(msg)
    figures = await open_text_figures(session, source)
    lost = {  # those that could not be compared at all; the figures have the others
        finding.native_id
        for findings in (await unsaved(session, key)).values()
        for finding in findings
        if finding.state is CheckState.NOT_CHECKED
    }
    names, _ = await unknown_names(session, key)  # every run's, so not its second value
    no_room = await _marks_without_room(session, key)
    found = SecondReading(
        differs=figures["lawc_source_differing_texts"],
        not_compared=figures["lawc_source_uncompared_texts"]
        + await count_unread(session, key)
        + len(lost),
        unknown_marks=sum(not reader.is_known(name) for name in names),
    )
    look = f"`lawc check-texts {key}"
    wrong = []
    if found.differs:
        what = "text differs from its" if found.differs == 1 else "texts differ from their"
        wrong.append(f"{found.differs} published {what} file ({look} --open` names them)")
    if found.not_compared:
        what, its = ("text was", "its") if found.not_compared == 1 else ("texts were", "their")
        wrong.append(
            f"{found.not_compared} published {what} not compared with {its} file ({look} --open` "
            f"and {look} --not-checked` name them)"
        )
    if found.unknown_marks:
        what = "mark" if found.unknown_marks == 1 else "marks"
        wrong.append(
            f"{found.unknown_marks} {what} that the reader does not know ({look} --unknown` names "
            "them)"
        )
    if no_room:
        wrong.append(
            f"{no_room} times a text had a mark that the reader does not know and that its run had "
            "no room to name, so nobody can tell which. Teach the reader the others, then "
            f"collect the whole batch again (`lawc run {key} --since DATE`)"
        )
    if wrong:
        msg = (
            f"the first batch of {key} is not right yet: {'; '.join(wrong)}. Settle these first "
            "(docs/health.md section 9), then give the command again"
        )
        raise BatchReleaseRefusedError(msg)
    return found


__all__ = [
    "Batch",
    "BatchDocument",
    "BatchReleaseRefusedError",
    "BatchReleased",
    "SecondReading",
    "release_batch",
    "show_batch",
]
