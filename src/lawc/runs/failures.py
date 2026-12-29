"""What earlier runs of a source could not collect, as their rows recorded it.

`lawc compare` names the last failure of a document with it, and the look-back leaves out a
document that would only be refused again.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from lawc.db.models import Run

PARSE_STAGES = frozenset({"parse", "invalid_document"})
_OVER_THE_LIMIT = "bytes limit"  # how the fetch layer words a body it does not take


@dataclass(frozen=True, slots=True)
class Failure:
    refused: bool
    """The file came and was not taken: the reader refused it, or it is over the download
    limit. Asking again gives the same answer until the code or the document changes."""
    note: str


def too_large(reason: str) -> bool:
    """Whether a failed download's reason says that the file is over the limit."""
    return _OVER_THE_LIMIT in reason


async def last_failures(
    session: AsyncSession, source_id: int, *, since: datetime | None = None
) -> dict[str, Failure]:
    """The last recorded failure of each document, by its id in the source, in the runs
    started since `since`: of any kind, and however they ended.

    A run names its first 50 failures, up to 10,000 parse failures and, since W71, up to
    10,000 too large files (`lawc.runs.service`). So another failed download may be unnamed.
    """
    stats = Run.stats
    columns = (
        stats["failed_snapshots"],
        stats["too_large"],
        stats["failed_documents"],
        stats["look_back"]["failed_documents"],
        stats["look_back"]["failed_snapshots"],
    )
    query = select(Run.id, *columns).where(Run.source_id == source_id).order_by(Run.id)
    if since is not None:
        query = query.where(Run.started_at >= since)
    failures: dict[str, Failure] = {}
    for run_id, snapshots, large, documents, late, late_snapshots in await session.execute(query):
        for document, _ in (*(snapshots or ()), *(late_snapshots or ())):
            failures[document] = Failure(True, f"run {run_id}, parse")
        for document in large or ():
            failures[document] = Failure(True, f"run {run_id}, fetch: over the download limit")
        for entry in (*(documents or ()), *(late or ())):
            failures[entry["expression_native_id"]] = _failure(run_id, entry)
    return failures


def _failure(run_id: int, entry: Mapping[str, Any]) -> Failure:
    stage, reason = str(entry["stage"]), " ".join(str(entry["reason"]).split())
    return Failure(
        refused=stage in PARSE_STAGES or too_large(reason),
        note=f"run {run_id}, {stage}: {reason}",
    )
