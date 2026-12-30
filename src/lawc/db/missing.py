"""Which versions we know of and do not have (`missing_version`, W75).

A run names each document it could not collect in `stats["failed_versions"]`, when the
collector can date it from the source's description (`KnowsVersions`), and in
`stats["no_longer_offered"]` the documents with a row that the source has dropped. Publishing
the run adds and removes the rows (`record_missing`, `forget_missing`), in the publish
transaction: a run that is held, quarantined or failed changes nothing. A document that is in
the database, withdrawn or not, is never missing, so storing one removes its row.
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from itertools import batched
from typing import Any, Self

from sqlalchemy import delete, func, select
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
    def from_json(cls, value: Sequence[Any]) -> Self:
        native_id, work, language, starts, name, reason = value
        return cls(
            native_id, work, language, date.fromisoformat(starts), name, MissingReason(reason)
        )


def failed_versions(stats: Mapping[str, Any]) -> list[Missing]:
    """The versions a run could not collect, its look-back's included."""
    late = stats.get("look_back") or {}
    named = (*(stats.get("failed_versions") or ()), *(late.get("failed_versions") or ()))
    return [Missing.from_json(value) for value in named]


def no_longer_offered(stats: Mapping[str, Any]) -> list[str]:
    """The documents with a row that the source does not offer any more, as a run found."""
    return list(stats.get("no_longer_offered") or ())


async def record_missing(
    session: AsyncSession, source_id: int, missing: Iterable[Missing], *, run_id: int | None
) -> None:
    """Add or update a row for each, then remove the rows of what the database holds.

    The caller holds the source's publish lock, so no document is stored in between.
    `run_id` is the run that tried them; without one a row keeps the run it names."""
    rows = {
        item.native_id: {
            "source_id": source_id,
            "native_id": item.native_id,
            "work_native_id": item.work_native_id,
            "language": item.language,
            "valid_from": item.valid_from,
            "name": item.name,
            "reason": item.reason,
            "run_id": run_id,
        }
        for item in missing
    }
    changing = ("work_native_id", "language", "valid_from", "name", "reason")
    for batch in batched(rows.values(), _BATCH, strict=False):
        statement = insert(MissingVersion).values(list(batch))
        await session.execute(
            statement.on_conflict_do_update(
                index_elements=["source_id", "native_id"],
                set_={column: statement.excluded[column] for column in changing}
                | {"run_id": func.coalesce(statement.excluded.run_id, MissingVersion.run_id)},
            )
        )
    held = (
        select(Expression.id)
        .join(Work, Work.id == Expression.work_id)
        .where(
            Work.source_id == MissingVersion.source_id,
            Work.native_id == MissingVersion.work_native_id,
            Expression.language == MissingVersion.language,
            Expression.native_id == MissingVersion.native_id,
        )
    )
    await session.execute(
        delete(MissingVersion)
        .where(MissingVersion.source_id == source_id, held.exists())
        .execution_options(synchronize_session=False)
    )


async def missing_documents(session: AsyncSession, source_id: int) -> list[str]:
    """The id of every document the source has a row for."""
    query = select(MissingVersion.native_id).where(MissingVersion.source_id == source_id)
    return list(await session.scalars(query.order_by(MissingVersion.native_id)))


async def forget_missing(session: AsyncSession, source_id: int, documents: Iterable[str]) -> None:
    """Remove the rows of documents that the source no longer offers."""
    for batch in batched(documents, _BATCH, strict=False):
        await session.execute(
            delete(MissingVersion).where(
                MissingVersion.source_id == source_id, MissingVersion.native_id.in_(batch)
            )
        )
