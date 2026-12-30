"""Which versions we know of and do not have (`missing_version`, W75).

A run names each document it could not collect in `stats["failed_versions"]`, when the
collector can date it from the source's description (`BaseCollector.version_of`). Publishing the
run writes the rows (`record_missing`), in the publish transaction: a run that is held,
quarantined or failed changes nothing. A document that is in the database, withdrawn or not, is
never missing, so storing one removes its row. Nothing else that a run does removes a row: a
source may leave a document out for a while, and the look-back does not try a refused file twice,
so a row removed too early would not come back.
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from itertools import batched
from typing import Any, Self

from sqlalchemy import Select, SQLColumnExpression, delete, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from lawc.db.models import Expression, Work
from lawc.db.models.missing import MissingReason, MissingVersion

MAX_ID_BYTES = 2_000
"""The longest id a row takes: the table indexes it, as staging does (`lawc.pipeline.staging`)."""
_BATCH = 1_000  # rows of one INSERT: Postgres takes at most 65,535 parameters


@dataclass(frozen=True, slots=True)
class Missing:
    """A document that the source lists and we do not have."""

    native_id: str
    work_native_id: str
    language: str
    valid_from: date
    name: str | None
    reason: MissingReason
    run_id: int | None = None
    """The last run that tried it, or None when no run is known to have tried."""

    def as_json(self) -> list[str | None]:
        """As a run's record holds it: a short list, since a run may name thousands."""
        starts = self.valid_from.isoformat()
        return [
            self.native_id,
            self.work_native_id,
            self.language,
            starts,
            self.name,
            self.reason.value,
        ]

    @classmethod
    def from_json(cls, value: Sequence[Any], run_id: int) -> Self:
        native_id, work, language, starts, name, reason = value
        valid_from = date.fromisoformat(starts)
        return cls(native_id, work, language, valid_from, name, MissingReason(reason), run_id)


def failed_versions(stats: Mapping[str, Any], run_id: int) -> list[Missing]:
    """The versions a run could not collect: those a re-parse took over from the run it reads
    again, its own, and its look-back's. The last one named wins.

    A re-parse has a new id and knows only what that earlier run knew, so its rows name that run:
    they must not replace those of a run in between."""
    reparse = stats.get("reparse") or {}
    run_id = reparse.get("of_run", run_id)
    parts = (reparse, stats, stats.get("look_back") or {})
    return [
        Missing.from_json(value, run_id)
        for part in parts
        for value in part.get("failed_versions") or ()
    ]


async def record_missing(session: AsyncSession, source_id: int, missing: Iterable[Missing]) -> None:
    """Add or update a row for each, then remove the rows of what the database holds.

    A row that a newer run wrote stays as it is, so the late release of an older run says nothing
    about it. The caller holds the source's publish lock: no document is stored in between."""
    rows = {
        item.native_id: {
            "source_id": source_id,
            "native_id": item.native_id,
            "work_native_id": item.work_native_id,
            "language": item.language,
            "valid_from": item.valid_from,
            "name": item.name,
            "reason": item.reason,
            "run_id": item.run_id,
        }
        for item in missing
    }
    changing = ("work_native_id", "language", "valid_from", "name", "reason", "run_id")
    for batch in batched(rows.values(), _BATCH, strict=False):
        statement = insert(MissingVersion).values(list(batch))
        new = statement.excluded
        await session.execute(
            statement.on_conflict_do_update(
                index_elements=["source_id", "native_id"],
                set_={column: new[column] for column in changing},
                where=or_(MissingVersion.run_id.is_(None), new.run_id >= MissingVersion.run_id),
            )
        )
    held = _held(MissingVersion.source_id).where(Expression.native_id == MissingVersion.native_id)
    await session.execute(
        delete(MissingVersion)
        .where(MissingVersion.source_id == source_id, held.exists())
        .execution_options(synchronize_session=False)
    )


def _held(source_id: SQLColumnExpression[int] | int) -> Select[str | None]:
    """The documents of a source in the database, withdrawn ones included. By their own id and
    not by their law's: a source may move a document to another law."""
    return (
        select(Expression.native_id)
        .join(Work, Work.id == Expression.work_id)
        .where(Work.source_id == source_id)
    )


async def held_documents(
    session: AsyncSession, source_id: int, documents: Iterable[str]
) -> set[str]:
    """Which of these documents the database holds, withdrawn or not."""
    held: set[str] = set()
    for batch in batched(documents, _BATCH, strict=False):
        found = await session.scalars(_held(source_id).where(Expression.native_id.in_(batch)))
        held.update(document for document in found if document is not None)
    return held


async def missing_documents(session: AsyncSession, source_id: int) -> list[str]:
    """The id of every document the source has a row for."""
    query = select(MissingVersion.native_id).where(MissingVersion.source_id == source_id)
    return list(await session.scalars(query.order_by(MissingVersion.native_id)))


async def forget_missing(session: AsyncSession, source_id: int, documents: Iterable[str]) -> None:
    """Remove the rows of documents that the source has dropped, as the operator decided."""
    for batch in batched(documents, _BATCH, strict=False):
        await session.execute(
            delete(MissingVersion).where(
                MissingVersion.source_id == source_id, MissingVersion.native_id.in_(batch)
            )
        )
