"""What earlier runs of a source could not collect, as their rows recorded it.

`lawc compare` names the last failure of a document with it (`last_failures`). The look-back
leaves out a document that would only be refused again, and tries one whose download failed
after the others (`tried_before`).
"""

import hashlib
import json
import re
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, cast

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from lawc.collectors.base import DocRef
from lawc.collectors.marks import FileChecks
from lawc.db.models import Run

UNKNOWN_MARK = "unknown_mark"
"""The file has a mark without a decision, or one that is refused (`lawc.collectors.marks`). What
the reader makes of it is not used."""
PARSE_STAGES = frozenset({"parse", "invalid_document", UNKNOWN_MARK})
TOO_LARGE = "too_large"
"""How a run's row calls a file over the download limit: a `fetch` failure like another in its
counts, and a refusal here."""
WEB_PAGE = "web_page"
"""A page for people came in place of the document. No refusal: the next answer can be good."""
READ_STAGES = PARSE_STAGES | {WEB_PAGE}
"""Where a reader can refuse a stored file, which `lawc reparse` then reads again. A web page that
the fetch layer knew has no stored file."""
BLANK_FIELD, UNKNOWN_SCHEMA = "blank_field", "schema_drift"
"""What only a look-back refuses: a document that would keep the whole run back."""
REFUSALS = PARSE_STAGES | {TOO_LARGE, BLANK_FIELD, UNKNOWN_SCHEMA}
_OVER_THE_LIMIT = "bytes limit"  # how the fetch layer words a body it does not take


@dataclass(frozen=True, slots=True)
class Failure:
    refused: bool
    """The file came and was not taken: the reader refused it, or it is over the download
    limit. Asking again gives the same answer until the code or the document changes."""
    note: str
    run_id: int | None = None


@dataclass(frozen=True, slots=True)
class TriedBefore:
    """What the runs of some days tried in vain."""

    refused: defaultdict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    """Per document, how it was described each time it was refused (`made_from`)."""
    not_downloaded: dict[str, int] = field(default_factory=dict)
    """Per document whose download failed, the last run that tried it."""


_UNSTORABLE = re.compile("[\0\ud800-\udfff]")


def storable[T](value: T) -> T:
    """`value` with every character Postgres cannot store as U+FFFD: a run's record holds
    the source's own ids and error texts, and writing it must never fail."""
    if isinstance(value, str):
        return cast(T, _UNSTORABLE.sub("\ufffd", value))
    if isinstance(value, dict):
        return cast(T, {storable(key): storable(item) for key, item in value.items()})
    if isinstance(value, list | tuple):
        return cast(T, [storable(item) for item in value])
    return value


def too_large(reason: str) -> bool:
    """Whether a failed download's reason says that the file is over the limit."""
    return _OVER_THE_LIMIT in reason


def made_from(ref: DocRef, checks: FileChecks | None = None) -> str:
    """A short digest of what a document is read from: the source's description of it and the
    format asked for. A refusal holds only as long as this is the same. For an `UNKNOWN_MARK` the
    list of marks belongs to it (`checks`): once that is mended, the document is tried again."""
    described = json.dumps(
        [ref.accept, ref.hints] + ([sorted(checks.marks.items())] if checks else []),
        sort_keys=True,
    )
    return hashlib.sha256(described.encode()).hexdigest()[:16]


async def tried_before(session: AsyncSession, source_id: int, since: datetime) -> TriedBefore:
    """What the runs started since `since` could not collect, of any kind and however they
    ended. A row of before W71 does not say how a document was described, so its refusals
    are not in it: those documents are tried once more."""
    query = (
        select(
            Run.id, Run.stats["failed_expressions"], Run.stats["look_back"]["failed_expressions"]
        )
        .where(Run.source_id == source_id, Run.started_at >= since)
        .order_by(Run.id)
    )
    before = TriedBefore()
    for run_id, normal, late in await session.execute(query):
        for document, stage, digest in (*(normal or ()), *(late or ())):
            if stage in REFUSALS:
                before.refused[document].add(digest)
            else:
                before.not_downloaded[document] = run_id
    return before


async def last_failures(session: AsyncSession, source_id: int) -> dict[str, Failure]:
    """The last recorded failure of each document, by its id in the source, in all runs: of
    any kind, and however they ended.

    A run gives the reason of its first 50 failures and, since W71, the stage of up to
    10,000 (`failed_expressions`). An older run names up to 10,000 parse failures, so another
    failed download of it may be unnamed.
    """
    stats = Run.stats
    columns = (
        stats["failed_snapshots"],
        stats["failed_expressions"],
        stats["look_back"]["failed_expressions"],
        stats["failed_documents"],
        stats["look_back"]["failed_documents"],
    )
    query = select(Run.id, *columns).where(Run.source_id == source_id).order_by(Run.id)
    failures: dict[str, Failure] = {}
    for run_id, snapshots, normal, late, named, late_named in await session.execute(query):
        for document, _ in snapshots or ():
            failures[document] = Failure(True, f"run {run_id}, parse", run_id)
        for document, stage, _ in (*(normal or ()), *(late or ())):
            what = "fetch: over the download limit" if stage == TOO_LARGE else stage
            failures[document] = Failure(stage in REFUSALS, f"run {run_id}, {what}", run_id)
        for entry in (*(named or ()), *(late_named or ())):
            failures[entry["expression_native_id"]] = _failure(run_id, entry)
    return failures


def _failure(run_id: int, entry: Mapping[str, Any]) -> Failure:
    stage, reason = str(entry["stage"]), " ".join(str(entry["reason"]).split())
    return Failure(
        refused=stage in REFUSALS or too_large(reason),
        note=f"run {run_id}, {stage}: {reason}",
        run_id=run_id,
    )
