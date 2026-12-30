"""Whether a run got the documents it had to get (W77, docs/health.md §4).

A run reads `overlap_hours` that the run before read too, so a document that changed in those
hours and that the earlier run listed must be listed again. Each run's row holds the ids it
listed (`run.stats["listed"]`, written by `lawc.runs.service`): under `again` those that the
next run must list too, under `other` the rest. This does not depend on the size of the day,
which a volume does: an ordinary quiet day has a third of the documents of the day before.

The earlier runs are the last published run that moved the start of the next one, and the
`short` runs after it, on the same route: another route lists less by design.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from lawc.db.models import Run, RunKind, RunStatus, RunVerdict
from lawc.health.thresholds import HealthThresholds
from lawc.pipeline.verdicts import RunFacts
from lawc.runs.service import SHORT

START_MOVED = "start_moved"
"""The `run.stats` key of a run that got too little and moved the start all the same."""
MAX_NAMED = 1000
"""How many documents that did not come back a run's row names."""


@dataclass(frozen=True, slots=True)
class KnownAgain:
    """The documents due in a run: how many there are, and which did not come back."""

    due: int = 0
    missing: tuple[str, ...] = ()
    start_stood: timedelta = timedelta()
    """How long the start has stood still: the age of the last run that moved it."""

    @property
    def back(self) -> int:
        return self.due - len(self.missing)

    def too_few(self, thresholds: HealthThresholds) -> bool:
        """Under the share that must come back, of enough documents to say so."""
        if self.due < thresholds.known_again_due_min:
            return False
        return self.back < thresholds.known_again_ratio_min * self.due

    def named(self) -> list[str]:
        return list(self.missing[:MAX_NAMED])


def marks(run: RunFacts, known: KnownAgain, thresholds: HealthThresholds) -> dict[str, Any]:
    """What the run's row must say about a run that got too little, empty for any other.

    `SHORT` keeps the start where it is; its `why` is `missing` when too few of the documents
    due came back, and `empty` for a run that found nothing where little was due. A run that
    found nothing never moves it: an empty window costs nothing to read again, and moving on
    after a week of silence would hide what was missed. A run that read documents moves it
    after `start_days_max` days, or its window grows for ever, and names what never came back
    (`START_MOVED`)."""
    if run.kind is RunKind.BACKFILL:
        return {}
    few, empty = known.too_few(thresholds), run.discovered_count == 0
    if not few and not empty:
        return {}
    if not empty and known.start_stood >= timedelta(days=thresholds.start_days_max):
        return {
            START_MOVED: {
                "days": known.start_stood.days,
                "count": len(known.missing),
                "missing": known.named(),
            }
        }
    return {
        SHORT: {
            "why": "missing" if few else "empty",
            "due": known.due,
            "back": known.back,
            "missing": known.named() if few else [],
        }
    }


def shortfall(marks: Mapping[str, Any]) -> str | None:
    """What a run did not get, in words, from the marks in its row; None for a whole run."""
    if short := marks.get(SHORT):
        if not short["missing"]:
            return "it found nothing"
        return (
            f"{short['due'] - short['back']} of {short['due']} documents that earlier runs "
            "listed did not come back"
        )
    if moved := marks.get(START_MOVED):
        return (
            f"{moved['count']} documents that earlier runs listed did not come back in "
            f"{moved['days']} days"
        )
    return None


def described(marks: Mapping[str, Any]) -> str:
    """The end of the verdict's reason: what the run did not get, and what follows."""
    why = shortfall(marks)
    if why is None:
        return ""
    follows = "so the next run reads the same days again" if SHORT in marks else "and it moves on"
    return f"; {why}, {follows}"


def _ids(listed: object, *names: str) -> set[str]:
    if not isinstance(listed, Mapping):
        return set()
    return {str(document) for name in names for document in listed.get(name) or ()}


async def load_known_again(session: AsyncSession, run: RunFacts, overlap: timedelta) -> KnownAgain:
    """What earlier runs say that this run had to list. Nothing for a backfill, for a run that
    did not start where the schedule does (a person gave it a later start), and for one that
    listed more than a row holds."""
    listed, since = run.stats.get("listed"), run.stats.get("since")
    if run.kind is RunKind.BACKFILL or not isinstance(listed, Mapping) or since is None:
        return KnownAgain()
    begun = await session.scalar(select(Run.started_at).where(Run.id == run.id))
    mine = (
        Run.source_id == run.source_id,
        Run.id != run.id,
        Run.started_at < begun,
        Run.status == RunStatus.SUCCEEDED,
        Run.verdict == RunVerdict.PUBLISHABLE,
        Run.kind != RunKind.BACKFILL,
        Run.stats["route"].astext == run.stats.get("route"),
    )
    anchor: datetime | None = await session.scalar(
        select(func.max(Run.started_at)).where(*mine, Run.stats[SHORT].is_(None))
    )
    if begun is None or anchor is None:
        return KnownAgain()
    stood = begun - anchor
    if listed.get("cut") or datetime.fromisoformat(since) > anchor - overlap:
        return KnownAgain(start_stood=stood)
    rows: Iterable[Any] = await session.scalars(
        select(Run.stats["listed"]).where(*mine, Run.started_at >= anchor)
    )
    due = set[str]().union(*(_ids(row, "again") for row in rows))
    missing = tuple(sorted(due - _ids(listed, "again", "other")))
    return KnownAgain(len(due), missing, stood)
