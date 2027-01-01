"""Since when an article is deleted, as far as our versions tell (W86).

A version's metadata lists the provisions that a later act deleted, with the act
(`DELETED_KEY`). The start of the first version with a deletion is its date, but only when the
version just before it is here too, was read by a reader that knows deletions, does not have
it, and no version between the two is known to be missing or was withdrawn. Otherwise nobody
can say, and the answer is None. It is worked out when it is asked for, so a version that
arrives or is corrected later changes it.
"""

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date

from sqlalchemy import Integer, Text, column, func, select, tuple_, values
from sqlalchemy.ext.asyncio import AsyncSession

from lawc.collectors.base import DELETED_KEY
from lawc.db.models import ChangeEvent, Expression, Work
from lawc.db.models.missing import MissingVersion
from lawc.db.repository import expression_not_tombstoned

type _Law = tuple[int, str]


@dataclass(frozen=True, slots=True)
class _Version:
    id: int
    valid_from: date
    is_here: bool  # not withdrawn
    knows: bool  # its reader looked for deletions
    act: str | None  # the one that deleted the provision


async def deleted_since(session: AsyncSession, events: Sequence[ChangeEvent]) -> dict[int, date]:
    """The date by event id, for the events of a deletion whose date is known."""
    of_deletions = [
        event for event in events if event.details.get("deleted_by") and event.expression_id
    ]
    if not of_deletions:
        return {}
    versions = await _versions(session, of_deletions)
    laws = {(event.work_id, event.details["language"]) for event in of_deletions}
    missing = await _missing(session, laws)
    found = {}
    for event in of_deletions:
        since = _since(
            versions[event.work_id, event.details["language"], event.details["path"]],
            missing[event.work_id, event.details["language"]],
            event.expression_id or 0,
            event.details["deleted_by"],
        )
        if since is not None:
            found[event.id] = since
    return found


def _since(versions: list[_Version], missing: list[date], version_id: int, act: str) -> date | None:
    at = next((i for i, version in enumerate(versions) if version.id == version_id), 0)
    while at > 0 and versions[at].is_here:
        first, before = versions[at], versions[at - 1]
        if not (before.is_here and before.knows):
            return None
        if any(before.valid_from <= start <= first.valid_from for start in missing):
            return None
        if before.act != act:
            return first.valid_from
        at -= 1
    return None


async def _versions(
    session: AsyncSession, events: list[ChangeEvent]
) -> dict[tuple[int, str, str], list[_Version]]:
    """The versions of each law, in order, with what each says of the provision. Only that is
    asked for: a law can have hundreds of deletions in each of its versions."""
    asked = values(
        column("work_id", Integer),
        column("language", Text),
        column("path", Text),
        name="asked",
    ).data(
        sorted({(e.work_id, str(e.details["language"]), str(e.details["path"])) for e in events})
    )
    rows = await session.execute(
        select(
            Expression.id,
            Expression.work_id,
            Expression.language,
            asked.c.path,
            Expression.valid_from,
            expression_not_tombstoned(Expression.id).label("is_here"),
            Expression.source_metadata.has_key(DELETED_KEY).label("knows"),
            func.jsonb_extract_path_text(
                Expression.source_metadata, DELETED_KEY, asked.c.path
            ).label("act"),
        )
        .join(
            asked,
            (Expression.work_id == asked.c.work_id) & (Expression.language == asked.c.language),
        )
        .order_by(Expression.valid_from, Expression.observed_at, Expression.id)
    )
    found: dict[tuple[int, str, str], list[_Version]] = defaultdict(list)
    for row in rows:
        version = _Version(row.id, row.valid_from, row.is_here, row.knows, row.act)
        found[row.work_id, row.language, row.path].append(version)
    return found


async def _missing(session: AsyncSession, laws: set[_Law]) -> dict[_Law, list[date]]:
    rows = await session.execute(
        select(Work.id, MissingVersion.language, MissingVersion.valid_from)
        .join(
            MissingVersion,
            (MissingVersion.source_id == Work.source_id)
            & (MissingVersion.work_native_id == Work.native_id),
        )
        .where(tuple_(Work.id, MissingVersion.language).in_(laws))
    )
    found: dict[_Law, list[date]] = defaultdict(list)
    for work_id, language, start in rows:
        found[work_id, language].append(start)
    return found
