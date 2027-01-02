"""Storing the amendments that a source knows of and has not put in a law's text yet
(docs/pipeline.md §3).

The list is the source's state of today, also in the file of an old version. So it belongs to the
law in one language, and the newest file decides. A change of the list changes nothing of the law:
it gives no event and does not count for the hold rule.
"""

from itertools import batched
from typing import Any

from sqlalchemy import and_, delete, exists, func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from lawc.collectors.base import UnappliedAmendment
from lawc.db.models import EffectList, Expression, UnappliedEffect
from lawc.db.repository import expression_not_tombstoned
from lawc.pipeline.staging import StagedDocument
from lawc.pipeline.verdicts import CORRECTS, ChangeSummary, RunFacts

ROWS_AT_ONCE = 1000
"""How many rows one statement writes: Postgres takes 65,535 values in a statement."""


async def store_effects(
    session: AsyncSession,
    run: RunFacts,
    work_id: int,
    entry: StagedDocument,
    changes: ChangeSummary,
) -> None:
    """Make the stored amendments of a law equal to the list in this file, if its list counts.

    An amendment that stays keeps its row, and with it `observed_at`.
    """
    amendments = entry.document.unapplied_effects
    if amendments is None or not await _list_counts(session, run, work_id, entry):
        return
    said = entry.document.expression
    given = {amendment.source_id: _values(amendment) for amendment in amendments}
    rows = await session.execute(
        select(UnappliedEffect.__table__).where(
            UnappliedEffect.work_id == work_id, UnappliedEffect.language == said.language
        )
    )
    stored = {row["source_ref"]: row for row in rows.mappings()}
    added = [ref for ref in given if ref not in stored]
    changed = [
        ref
        for ref, values in given.items()
        if ref in stored and any(stored[ref][name] != value for name, value in values.items())
    ]
    removed = [row["id"] for ref, row in stored.items() if ref not in given]

    for part in batched([*added, *changed], ROWS_AT_ONCE, strict=False):
        written = insert(UnappliedEffect).values(
            [
                {
                    "work_id": work_id,
                    "language": said.language,
                    "source_ref": ref,
                    "observed_at": said.retrieved_at,
                    "run_id": run.id,
                    **given[ref],
                }
                for ref in part
            ]
        )
        await session.execute(
            written.on_conflict_do_update(
                index_elements=["work_id", "language", "source_ref"],
                set_={name: written.excluded[name] for name in ("run_id", *given[part[0]])},
            )
        )
    for ids in batched(removed, ROWS_AT_ONCE, strict=False):
        await session.execute(delete(UnappliedEffect).where(UnappliedEffect.id.in_(ids)))
    changes.effects_added += len(added)
    changes.effects_changed += len(changed)
    changes.effects_removed += len(removed)


async def _list_counts(
    session: AsyncSession, run: RunFacts, work_id: int, entry: StagedDocument
) -> bool:
    """Whether this file's list replaces the stored one; if so, `effect_list` names the file.

    The list of an older file does not. A correction reads stored files again, and its list counts
    in two cases. The stored list is of the same file, and no later run wrote it. Or the file is the
    newest of the law's published versions, and the stored list is of an older one or there is none.
    """
    said = entry.document.expression
    counts = EffectList.retrieved_at <= said.retrieved_at
    if CORRECTS in run.stats:
        has_list = exists().where(
            EffectList.work_id == work_id, EffectList.language == said.language
        )
        has_newer_file = exists().where(
            Expression.work_id == work_id,
            Expression.language == said.language,
            Expression.retrieved_at > said.retrieved_at,
            expression_not_tombstoned(Expression.id),
        )
        listed, outdated = (await session.execute(select(has_list, has_newer_file))).one()
        if outdated and not listed:
            return False
        counts = and_(EffectList.raw_sha256 == entry.raw_sha256, EffectList.run_id <= run.id)
        if not outdated:
            counts = or_(counts, EffectList.retrieved_at < said.retrieved_at)
    written = insert(EffectList).values(
        work_id=work_id,
        language=said.language,
        raw_sha256=entry.raw_sha256,
        retrieved_at=said.retrieved_at,
        run_id=run.id,
    )
    replaced = await session.scalar(
        written.on_conflict_do_update(
            index_elements=["work_id", "language"],
            set_={
                "raw_sha256": written.excluded.raw_sha256,
                # A correction has the time at which the version was published, and the same file
                # can have been seen again since.
                "retrieved_at": func.greatest(
                    EffectList.retrieved_at, written.excluded.retrieved_at
                ),
                "run_id": written.excluded.run_id,
            },
            where=counts,
        ).returning(EffectList.work_id)
    )
    return replaced is not None


def _values(amendment: UnappliedAmendment) -> dict[str, Any]:
    """The columns that say what the source says of an amendment."""
    dates = sorted(amendment.dates, key=lambda date: (date.on, date.part or ""))
    return {
        "affecting_ref": amendment.affecting,
        "affecting_url": amendment.affecting_url,
        "affecting_provisions": amendment.affecting_provisions,
        "affected_provisions": amendment.affected_provisions,
        "effect_type": amendment.effect_type,
        "requires_applied": amendment.requires_applied,
        "in_force_on": dates[0].on if dates else None,
        "dates": [date.model_dump(mode="json") for date in dates],
        "date_to_come": amendment.date_to_come,
    }
