"""Whether a run got the documents it had to get (W77, docs/health.md §4).

A run reads `overlap_hours` that the run before read too, so a document that changed in those
hours and that the earlier run listed must be listed again. Each run's row holds the ids it
listed (`run.stats["listed"]`, written by `lawc.runs.service`): under `again` those that the
next run must list too, under `other` the rest. This does not depend on the size of the day,
which a volume does: an ordinary quiet day has a third of the documents of the day before.

The earlier runs are the last published run that moved the start of the next one, and the
`short` runs after it, on the same route: another route lists less by design. A run that had to
read all the days which an earlier one read must list all that it listed.

What a run listed that was not published (held, quarantined, or broken off) is still to come,
unless a published run listed it later. But its list can be wrong. So those documents do not
make a run `short`, and each one that does not come back is named (`UNPUBLISHED`).
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from lawc.collectors.source_config import SourceConfig
from lawc.db.models import Run, RunKind, RunStatus, RunVerdict
from lawc.health.thresholds import HealthThresholds
from lawc.pipeline.verdicts import RunFacts
from lawc.runs.service import SHORT, STARTS_LATE

START_MOVED = "start_moved"
"""The `run.stats` key of a run that got too little and moved the start all the same."""
UNPUBLISHED = "unpublished"
"""The `run.stats` key for documents that an unpublished run listed and that did not come back."""
MAX_NAMED = 1000
"""How many documents that did not come back a run's row names."""


@dataclass(frozen=True, slots=True)
class KnownAgain:
    """The documents due in a run: how many there are, and which did not come back."""

    due: int = 0
    missing: tuple[str, ...] = ()
    short_for: int = 0
    """On how many earlier days a run read documents and got too little, since the last run that
    moved the start. Days with only quarantined, held or empty runs do not count: they gave the
    source no chance to bring the documents back."""
    unpublished: tuple[str, ...] = ()
    """What did not come back of the documents that unpublished runs listed, and no published
    run after them."""
    late: bool = False
    """The run started later than the schedule would have, so nobody read the days between."""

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
    """What the run's row must say about a run that got too little, and which documents of
    unpublished runs it lacks (`UNPUBLISHED`); empty for any other.

    `SHORT` keeps the start where it is; its `why` is `missing` when too few of the documents
    due came back, `empty` for a run that found nothing where little was due, and `late` for a
    run that a person gave a later start. A run that found nothing never moves it: an empty
    window costs nothing to read again, and moving on after a week of silence would hide what
    was missed. A run that read documents moves it once lists were short on `start_days_max`
    days, or its window grows for ever, and names what never came back
    (`START_MOVED`)."""
    if run.kind is RunKind.BACKFILL:
        return {}
    if known.late:
        return {SHORT: {"why": "late", "due": 0, "back": 0, "missing": []}}
    gone = known.unpublished
    unpublished = {UNPUBLISHED: {"count": len(gone), "missing": list(gone[:MAX_NAMED])}}
    return _too_little(run, known, thresholds) | (unpublished if gone else {})


def _too_little(run: RunFacts, known: KnownAgain, thresholds: HealthThresholds) -> dict[str, Any]:
    few, empty = known.too_few(thresholds), run.discovered_count == 0
    if not few and not empty:
        return {}
    if not empty and known.short_for >= thresholds.start_days_max:
        return {
            START_MOVED: {
                "days": known.short_for,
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
        if short["why"] == "late":
            return "it started later than the daily run would have"
        if not short["missing"]:
            return "it found nothing"
        return (
            f"{short['due'] - short['back']} of {short['due']} documents that earlier runs "
            "listed did not come back"
        )
    if moved := marks.get(START_MOVED):
        return (
            f"{moved['count']} documents that earlier runs listed did not come back in the "
            f"lists of {moved['days']} days"
        )
    return None


def described(marks: Mapping[str, Any]) -> str:
    """The end of the verdict's reason: what the run did not get, and what follows."""
    said = ""
    if (why := shortfall(marks)) is not None:
        follows = "so the next run reads the same days again"
        said = f"; {why}, {follows if SHORT in marks else 'and it moves on'}"
    if gone := marks.get(UNPUBLISHED):
        what = "document" if gone["count"] == 1 else "documents"
        said += f"; {gone['count']} {what} that an unpublished run had listed did not come back"
    return said


def listed_ids(listed: object, *names: str) -> set[str]:
    """The ids in a run's `stats["listed"]`: those under `again`, under `other`, or both."""
    if not isinstance(listed, Mapping):
        return set()
    return {str(document) for name in names for document in listed.get(name) or ()}


def _day(at: datetime, zone: ZoneInfo) -> date:
    return at.astimezone(zone).date()


async def load_known_again(
    session: AsyncSession, run: RunFacts, config: SourceConfig
) -> KnownAgain:
    """What earlier runs say that this run had to list. Nothing for a backfill and for a run
    that began later than those runs ask for. Nor for one that listed more than a row holds,
    unless a list was short already: then what is not in its row counts as missing, because a
    run that nobody can judge must not move the start past what that list lacked."""
    listed, since = run.stats.get("listed"), run.stats.get("since")
    if run.kind is RunKind.BACKFILL or not isinstance(listed, Mapping) or since is None:
        return KnownAgain()
    if run.stats.get(STARTS_LATE):
        return KnownAgain(late=True)
    begun = await session.scalar(select(Run.started_at).where(Run.id == run.id))
    mine = (
        Run.source_id == run.source_id,
        Run.id != run.id,
        Run.started_at < begun,
        Run.kind != RunKind.BACKFILL,
        Run.stats["route"].astext == run.stats.get("route"),
    )
    published = and_(Run.status == RunStatus.SUCCEEDED, Run.verdict == RunVerdict.PUBLISHABLE)
    whole, first = (
        await session.execute(
            select(
                func.max(Run.started_at).filter(Run.stats[SHORT].is_(None)),
                func.min(Run.started_at),
            ).where(*mine, published)
        )
    ).one()
    # Without a run that moved the start, every run reads from the first one's own start.
    anchor: datetime | None = whole or first
    if begun is None or anchor is None:
        return KnownAgain()
    start = datetime.fromisoformat(since)
    if whole is not None and start > whole - timedelta(hours=config.schedule.overlap_hours):
        return KnownAgain()
    earlier = (
        await session.execute(
            select(
                Run.started_at,
                Run.discovered_count,
                Run.stats["listed"],
                Run.stats["since"].astext,
                and_(published, Run.stats[SHORT]["why"].astext == "missing"),
                published,
            )
            .where(*mine, Run.started_at >= anchor)
            .order_by(Run.started_at)
        )
    ).all()
    zone = ZoneInfo(config.schedule.timezone)
    short = {_day(at, zone) for at, found, _, _, lacked, _ in earlier if lacked and found}
    if listed.get("cut") and not short:
        return KnownAgain()
    due, unpublished = set[str](), set[str]()
    for _, _, row, its_since, _, was_published in earlier:
        covered = its_since is not None and start <= datetime.fromisoformat(its_since)
        asked = listed_ids(row, "again", "other") if covered else listed_ids(row, "again")
        if was_published:
            due |= asked
            unpublished -= listed_ids(row, "again", "other")
        else:
            unpublished |= asked
    here = listed_ids(listed, "again", "other")
    return KnownAgain(
        len(due),
        tuple(sorted(due - here)),
        short_for=len(short - {_day(begun, zone)}),
        unpublished=tuple(sorted(unpublished - here)),
    )
