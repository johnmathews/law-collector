"""Texts that do not say the same as the source's file: the rows of `text_check` (W88).

A row is open when its run is published, nobody and nothing has settled it, and its document is
live: a text that was taken out of the collection has none. Rows of a held run wait with it.
One document can have rows of several runs; they are counted once and settled together.
"""

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from itertools import batched
from typing import Any

from sqlalchemy import (
    ColumnElement,
    CompoundSelect,
    Select,
    Text,
    and_,
    case,
    cast,
    exists,
    func,
    literal,
    or_,
    select,
    union_all,
    update,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from lawc.db.models import Expression, Run, RunVerdict, Source, Work
from lawc.db.models.text_check import CheckState, SettledHow, TextCheck
from lawc.db.repository import expression_is_visible

_BATCH = 1_000  # rows of one INSERT: Postgres takes at most 65,535 parameters
_OPEN = (CheckState.DIFFERS, CheckState.FAILED)
_WORSE = (CheckState.CONTRADICTS, CheckState.NOT_CHECKED, CheckState.FAILED, CheckState.DIFFERS)
"""From the least to the worst."""


@dataclass(frozen=True, slots=True)
class Finding:
    """What a comparison said of one document."""

    native_id: str
    raw_sha256: str
    state: CheckState
    detail: str
    kinds: dict[str, int] = field(default_factory=dict)
    shown_sha256: str | None = None
    """Our text as it was compared, or None when that is not known."""


@dataclass(frozen=True, slots=True)
class OpenText:
    """A document with open rows, as it is live now."""

    native_id: str
    found_at: datetime
    checked_at: datetime


@dataclass(frozen=True, slots=True)
class OpenRow:
    id: int
    finding: Finding


@dataclass(frozen=True, slots=True)
class Unknown:
    """A name in the files that the code did not know."""

    texts: int
    """In how many texts."""
    first: str
    """The first document that had it."""


@dataclass(frozen=True, slots=True)
class Word:
    """What a person said of a text."""

    how: SettledHow
    by: str
    why: str
    at: datetime


def _covers(said: type[TextCheck], found: type[TextCheck] | Finding) -> ColumnElement[bool]:
    """Whether a person's word counts for this finding: only for the same file and the same text
    of ours, and until a comparison finds another difference. One that failed has found none."""
    state: ColumnElement[Any] | Any = found.state
    shown: ColumnElement[Any] | Any = found.shown_sha256
    if isinstance(found, Finding):  # as parameters, for SQL to compare
        # `== None` would ask for NULL, and two texts that nobody knows are not the same.
        state, shown = literal(found.state.value), literal(found.shown_sha256, Text)
    return and_(
        said.native_id == found.native_id,
        said.raw_sha256 == found.raw_sha256,
        said.shown_sha256 == shown,
        said.settled_how.in_((SettledHow.RIGHT, SettledHow.BY_HAND)),
        or_(
            state != CheckState.DIFFERS,
            and_(
                said.settled_how == SettledHow.RIGHT,
                said.state == state,
                said.kinds == found.kinds,
                said.detail == found.detail,
            ),
        ),
    )


def _how_bad(state: Any) -> ColumnElement[int]:
    return case({name.value: n for n, name in enumerate(_WORSE)}, value=cast(state, Text))


def worst_of(findings: Iterable[Finding]) -> dict[str, Finding]:
    """One finding for each document: a run can read two files of one, and the worst counts."""
    worst: dict[str, Finding] = {}
    for finding in findings:
        known = worst.get(finding.native_id)
        if known is None or _WORSE.index(finding.state) > _WORSE.index(known.state):
            worst[finding.native_id] = finding
    return worst


async def record_findings(
    session: AsyncSession, source_id: int, run_id: int, findings: Iterable[Finding]
) -> int:
    """Write a run's rows. Returns how many a person has settled before (`_covers`). Those are
    settled again in that person's name."""
    for batch in batched(worst_of(findings).values(), _BATCH, strict=False):
        rows = insert(TextCheck)
        new = rows.excluded
        await session.execute(
            rows.values(
                [
                    {
                        "source_id": source_id,
                        "run_id": run_id,
                        "native_id": finding.native_id,
                        **_found(finding),
                    }
                    for finding in batch
                ]
            ).on_conflict_do_update(
                index_elements=["run_id", "native_id"],
                set_={
                    "raw_sha256": new.raw_sha256,
                    "shown_sha256": new.shown_sha256,
                    "state": new.state,
                    "kinds": new.kinds,
                    "detail": new.detail,
                    **_UNSETTLED,
                },
                where=_how_bad(new.state) > _how_bad(TextCheck.state),
            )
        )
    return await _settle_as_before(session, source_id, run_id)


async def _settle_as_before(session: AsyncSession, source_id: int, run_id: int) -> int:
    """Settle the rows of a run for which a person's earlier word counts; returns how many."""
    before = aliased(TextCheck)
    settled = await session.scalars(
        update(TextCheck)
        .where(
            TextCheck.run_id == run_id,
            TextCheck.settled_at.is_(None),
            before.source_id == source_id,
            _covers(before, TextCheck),
        )
        .values(
            settled_at=before.settled_at,
            settled_how=before.settled_how,
            settled_by=before.settled_by,
            settled_why=before.settled_why,
        )
        .returning(TextCheck.id)
        .execution_options(synchronize_session=False)
    )
    return len(set(settled))


async def name_as_published(
    session: AsyncSession, source_id: int, run_id: int, names: Mapping[tuple[str, str], str]
) -> None:
    """A run compares a text before it is published, and writes it down under the id that the
    source gives it. Where publishing gave the version an id of its own, its row gets that one: a
    later look has to find this text, and not an earlier version with the same content. `names`
    has the published id for each (id of the source, file)."""
    rows = await session.execute(  # all of the run: a query has no room for every name
        select(TextCheck.id, TextCheck.native_id, TextCheck.raw_sha256).where(
            TextCheck.run_id == run_id
        )
    )
    found = {row.id: names.get((row.native_id, row.raw_sha256)) for row in rows.all()}
    for row_id, published in found.items():
        if published is not None:
            await session.execute(
                update(TextCheck).where(TextCheck.id == row_id).values(native_id=published)
            )
    await _settle_as_before(session, source_id, run_id)


def name_unsaved(stats: dict[str, Any], names: Mapping[tuple[str, str], str]) -> dict[str, Any]:
    """A run's `stats` in which the findings that it could not write down (`unsaved`) have the
    published ids too."""
    second = stats.get("second_reading") or {}
    if not second.get("unsaved"):
        return stats
    waiting = {
        names.get((own, sha256), own): [sha256, state]
        for own, (sha256, state) in second["unsaved"].items()
    }
    return {**stats, "second_reading": {**second, "unsaved": waiting}}


def is_open() -> ColumnElement[bool]:
    """Whether a row of `text_check` is open. Correlates to the enclosing query."""
    return and_(TextCheck.settled_at.is_(None), TextCheck.state.in_(_OPEN), _is_shown())


def texts_under(source: str, native_id: str) -> CompoundSelect[int]:
    """The ids of the texts of a source that are compared under `native_id`: their own id, or that
    of their document when the source gives its versions none."""
    of_source = (
        select(Expression.id)
        .join(Work, Work.id == Expression.work_id)
        .join(Source, Source.id == Work.source_id)
        .where(Source.key == source)
    )
    return union_all(
        of_source.where(Expression.native_id == native_id),
        of_source.where(Work.native_id == native_id, Expression.native_id.is_(None)),
    )


def _is_shown(*more: ColumnElement[bool]) -> ColumnElement[bool]:
    """Whether a row's run is published and its document is live, with a text for which `more`
    holds. As in `texts_under`, a text without an id of its own stands under its document's."""
    live = (
        Work.id == Expression.work_id,
        Work.source_id == TextCheck.source_id,
        expression_is_visible(Expression.id, Work.id),
        *more,
    )
    return and_(
        exists().where(Run.id == TextCheck.run_id, Run.verdict == RunVerdict.PUBLISHABLE),
        or_(
            exists().where(Expression.native_id == TextCheck.native_id, *live),
            exists().where(
                Work.native_id == TextCheck.native_id, Expression.native_id.is_(None), *live
            ),
        ),
    )


async def open_texts(
    session: AsyncSession, source_id: int, documents: Sequence[str] | None = None
) -> list[OpenText]:
    """The source's documents with open rows, those first that were compared longest ago."""
    query = (
        select(
            TextCheck.native_id,
            func.min(TextCheck.found_at),
            func.min(TextCheck.checked_at).label("checked"),
        )
        .where(TextCheck.source_id == source_id, is_open())
        .group_by(TextCheck.native_id)
        .order_by("checked", TextCheck.native_id)
    )
    if documents is not None:
        query = query.where(TextCheck.native_id.in_(documents))
    return [OpenText(*row) for row in await session.execute(query)]


async def contradicting(session: AsyncSession, source_id: int, kind: str) -> list[str]:
    """The live documents of which a run found the file at odds with itself (`number`), or our
    number with the title in the file (`other_number`)."""
    query = (
        select(TextCheck.native_id)
        .where(
            TextCheck.source_id == source_id,
            TextCheck.state == CheckState.CONTRADICTS,
            TextCheck.kinds.has_key(kind),
            _is_shown(),
        )
        .distinct()
        .order_by(TextCheck.native_id)
    )
    return list(await session.scalars(query))


async def count_open(session: AsyncSession, source: str) -> dict[CheckState, int]:
    """How many live texts of a source are open: those that differ and those that could not be
    compared."""
    rows = await session.execute(
        select(TextCheck.state, func.count(TextCheck.native_id.distinct()))
        .join(Source, TextCheck.source_id == Source.id)
        .where(Source.key == source, is_open())
        .group_by(TextCheck.state)
    )
    return {state: count for state, count in rows}


def _unread(source: str) -> Select[str]:
    """The live documents of a source with a file that nothing read a second time, and that
    nobody compared by hand."""
    return (
        select(TextCheck.native_id)
        .join(Source, TextCheck.source_id == Source.id)
        .where(
            Source.key == source,
            TextCheck.state == CheckState.NOT_CHECKED,
            TextCheck.settled_at.is_(None),
            _is_shown(Expression.raw_sha256 == TextCheck.raw_sha256),
        )
        .distinct()
    )


async def unread_texts(session: AsyncSession, source: str) -> list[str]:
    return list(await session.scalars(_unread(source).order_by(TextCheck.native_id)))


async def count_unread(session: AsyncSession, source: str) -> int:
    count = select(func.count()).select_from(_unread(source).subquery())
    return await session.scalar(count) or 0


async def unknown_names(session: AsyncSession, source: str) -> tuple[dict[str, Unknown], int]:
    """The names that the source's published runs did not know, those that the code has learned
    since included, and how often a run left one out because it had `MAX_NAMES` already."""
    second = Run.stats["second_reading"]
    runs = await session.execute(
        select(second["unknown"], second["unknown_left_out"])
        .join(Source, Source.id == Run.source_id)
        .where(
            Source.key == source,
            Run.verdict == RunVerdict.PUBLISHABLE,
            second["unknown"].astext != "{}",
        )
        .order_by(Run.id)
    )
    names: dict[str, Unknown] = {}
    left_out = 0
    for of_run, more in runs.all():
        left_out += more or 0
        for name, (texts, first) in of_run.items():
            known = names.get(name, Unknown(0, first))
            names[name] = Unknown(known.texts + texts, known.first)
    return names, left_out


async def unsaved(session: AsyncSession, source: str) -> dict[int, list[Finding]]:
    """What is left of the findings that a published run could not write down, for the documents
    that have no row of that run yet. A difference is lost, so it says that nobody has compared
    the text; the next comparison tells."""
    names = Run.stats["second_reading"]["unsaved"]
    runs = await session.execute(
        select(Run.id, names)
        .join(Source, Source.id == Run.source_id)
        .where(
            Source.key == source,
            Run.verdict == RunVerdict.PUBLISHABLE,
            names.astext != "{}",
        )
    )
    why = "the run could not write down what it found"
    waiting: dict[int, list[Finding]] = {}
    for run_id, documents in runs.all():
        written = set(
            await session.scalars(select(TextCheck.native_id).where(TextCheck.run_id == run_id))
        )
        left = [
            Finding(name, sha256, CheckState.FAILED if state in _OPEN else CheckState(state), why)
            for name, (sha256, state) in documents.items()
            if name not in written
        ]
        if left:
            waiting[run_id] = left
    return waiting


async def write_unsaved(session: AsyncSession, source: str, source_id: int) -> None:
    """Give the documents of `unsaved` a row. No earlier word settles it: nobody knows what this
    run had found, nor in which text of ours."""
    for run_id, found in (await unsaved(session, source)).items():
        await record_findings(session, source_id, run_id, found)


def _found(finding: Finding) -> dict[str, Any]:
    return {
        "raw_sha256": finding.raw_sha256,
        "shown_sha256": finding.shown_sha256,
        "state": finding.state,
        "kinds": finding.kinds,
        "detail": finding.detail,
    }


_UNSETTLED = dict.fromkeys(("settled_at", "settled_how", "settled_by", "settled_why"))


async def open_rows(session: AsyncSession, source_id: int, native_id: str) -> list[OpenRow]:
    """A document's open rows, the newest first. Read them before a comparison and settle only
    these: a row that opens meanwhile speaks of a text that the comparison did not see."""
    query = (
        select(TextCheck)
        .where(TextCheck.source_id == source_id, TextCheck.native_id == native_id, is_open())
        .order_by(TextCheck.id.desc())
    )
    return [
        OpenRow(
            row.id,
            Finding(
                native_id,
                row.raw_sha256,
                row.state,
                row.detail,
                dict(row.kinds),
                row.shown_sha256,
            ),
        )
        for row in await session.scalars(query)
    ]


async def note_checked(
    session: AsyncSession, rows: Collection[int], finding: Finding | None
) -> None:
    """The live text of these rows was compared again and is not right, or that was tried (None).
    Of a comparison that found no difference, as it failed or cannot be made, only the rows of the
    same file that knew of none either are written again: a known difference stays."""
    mine = update(TextCheck).where(TextCheck.id.in_(rows), is_open())
    mine = mine.execution_options(synchronize_session=False)
    await session.execute(mine.values(checked_at=func.now()))
    if finding is None:
        return
    if finding.state is not CheckState.DIFFERS:
        mine = mine.where(
            TextCheck.state != CheckState.DIFFERS, TextCheck.raw_sha256 == finding.raw_sha256
        )
    await session.execute(mine.values(**_found(finding)))


async def word_for(session: AsyncSession, source_id: int, finding: Finding) -> Word | None:
    """What a person said that counts for this finding too."""
    row = await session.scalar(
        select(TextCheck)
        .where(TextCheck.source_id == source_id, _covers(TextCheck, finding))
        .order_by(TextCheck.settled_at.desc())
        .limit(1)
    )
    if row is None or row.settled_how is None or row.settled_at is None:
        return None
    return Word(row.settled_how, row.settled_by or "", row.settled_why or "", row.settled_at)


async def reopen(session: AsyncSession, source_id: int, run_id: int, finding: Finding) -> None:
    """A live text without an open row is not right, or cannot be compared: write it down with the
    run that stored it. Ask `word_for` first: this takes the place of what a person said."""
    values = _found(finding) | _UNSETTLED
    await session.execute(
        insert(TextCheck)
        .values(source_id=source_id, run_id=run_id, native_id=finding.native_id, **values)
        .on_conflict_do_update(
            index_elements=["run_id", "native_id"],
            set_={**values, "found_at": func.now(), "checked_at": func.now()},
        )
    )


async def settle(
    session: AsyncSession,
    rows: Collection[int],
    how: SettledHow,
    *,
    by: str | None = None,
    why: str | None = None,
    at: datetime | None = None,
    finding: Finding | None = None,
) -> int:
    """Settle these rows, those that are still open; returns how many. Of two at the same time the
    second one waits for the first and then finds none. `finding` is what a person found right:
    the rows keep it, so that the same difference in the same file is not asked about again."""
    settled = await session.scalars(
        update(TextCheck)
        .where(TextCheck.id.in_(rows), is_open())
        .values(
            settled_at=func.now() if at is None else at,
            checked_at=func.now(),
            settled_how=how,
            settled_by=by,
            settled_why=why,
            **(_found(finding) if finding is not None else {}),
        )
        .returning(TextCheck.id)
        .execution_options(synchronize_session=False)
    )
    return len(settled.all())


async def settle_unread(
    session: AsyncSession, source_id: int, native_id: str, raw_sha256: str
) -> None:
    """This file was compared after all: its rows that say that nothing can are settled."""
    await session.execute(
        update(TextCheck)
        .where(
            TextCheck.source_id == source_id,
            TextCheck.native_id == native_id,
            TextCheck.raw_sha256 == raw_sha256,
            TextCheck.state == CheckState.NOT_CHECKED,
            TextCheck.settled_at.is_(None),
            _is_shown(),  # the text of a run that waits was not the one compared
        )
        .values(settled_at=func.now(), checked_at=func.now(), settled_how=SettledHow.SAME)
        .execution_options(synchronize_session=False)
    )


__all__ = [
    "Finding",
    "OpenRow",
    "OpenText",
    "Unknown",
    "Word",
    "contradicting",
    "count_open",
    "count_unread",
    "is_open",
    "name_as_published",
    "name_unsaved",
    "note_checked",
    "open_rows",
    "open_texts",
    "record_findings",
    "reopen",
    "settle",
    "settle_unread",
    "texts_under",
    "unknown_names",
    "unread_texts",
    "unsaved",
    "word_for",
    "worst_of",
    "write_unsaved",
]
