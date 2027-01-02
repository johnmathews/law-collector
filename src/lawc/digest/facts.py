"""What the daily email is made from, as of one moment: `at`.

Whatever came after `at` is left out, so an email that is made again later the same day says the
same, and what came later is in the next one.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from enum import StrEnum
from zoneinfo import ZoneInfo

from lawc.db.models import RunKind, RunStatus, RunVerdict
from lawc.db.models.healer import IncidentState
from lawc.digest.names import Named

AMSTERDAM = ZoneInfo("Europe/Amsterdam")
SOME = "ID"
"""In `RunFact.again`, in place of works that are too many to name."""


def day_before(at: datetime, days: int = 1) -> datetime:
    """The same time of the day before, in Amsterdam: 23 or 25 hours when the clock changes."""
    return at.astimezone(AMSTERDAM) - timedelta(days=days)


def day_name(day: date) -> str:
    """Such as "Tue 29 Dec"."""
    return f"{day:%a} {day.day} {day:%b}"


@dataclass(frozen=True, slots=True)
class SourceInfo:
    """A source, as the email names it."""

    key: str
    name: str
    hosts: tuple[str, ...] = ()
    enabled: bool = True
    copies: bool = False
    """Its daily runs only keep copies, and publish nothing (docs/collectors.md section 6.6)."""


@dataclass(frozen=True, slots=True)
class CopyFact:
    """What a run that only keeps copies made."""

    complete: bool
    day: date
    """The day that the copy is of, as the source counts days."""
    why: tuple[str, ...] = ()
    """Why it is not complete (`lawc.runs.copies`). Empty also for a run that was killed."""
    failed: tuple[str, ...] = ()
    """The ids of the documents that failed, as far as the run names them."""
    called: Mapping[str, str] = field(default_factory=dict)
    """What the source's own list calls those, where it says."""
    gave_way: bool = False
    """Whether the run ended because its turn was over (`lawc.runs.copies.GAVE_WAY`)."""


@dataclass(frozen=True, slots=True)
class RunFact:
    """A run that ended, with what it was at `at`: one released later is still held."""

    id: int
    source: str
    kind: RunKind
    status: RunStatus
    verdict: RunVerdict | None
    reason: str | None
    ended: datetime
    published: datetime | None = None
    """When its documents went live: its end, or for a held run its release."""
    released: bool = False
    corrects: bool = False
    rereads: int | None = None
    """The run whose stored files it read again."""
    whole: bool = False
    """It read all of them again (`lawc reparse --all`), not only those that had failed."""
    since: datetime | None = None
    """From when a daily run read, when its row says so."""
    late: bool = False
    """It was started by hand from a later moment than its own start, so it did not read all days
    since the last run."""
    closed: datetime | None = None
    """When a person said that nobody needs its work (`lawc runs close`)."""
    closed_why: str = ""
    unreachable: bool = False
    """It failed because the portal gave an error or no answer."""
    silent_host: str = ""
    silent_requests: int = 0
    """The portal that the run gave up, after so many requests in a row without an answer."""
    overtaken_by: int | None = None
    """For a held run that was never released: the later run that published the same days."""
    redone_by: tuple[int, ...] = ()
    """For a backfill that was not published: the later runs that did the same work. Empty also
    when the tables cannot tell."""
    met: tuple[int, int, int] | None = None
    """For a backfill that was killed: the last run that started again with its files and was
    published, how many of them it met, and how many there are. No proof: nothing says what else the
    killed run still had to collect."""
    again: str = ""
    """What `lawc backfill` needs to do a backfill's work again. Empty when it is not recorded: a
    run whose process was killed stores neither its route nor its days."""
    work: str = ""
    """What a backfill collected, in a few words: its route, and its days or its number of works."""
    documents: int = 0
    """How many documents it read."""
    listed: int = 0
    """How many documents the portal listed for it."""
    copy: CopyFact | None = None
    """For a run that only keeps copies. It has no verdict for good, and nothing to publish."""
    reads_copy: bool = False
    """It read a copy of an earlier run, to publish it (`lawc read-copies`)."""
    reads_part: bool = False
    """It read only some documents of that copy (`--works`)."""


@dataclass(frozen=True, slots=True)
class GoingOn:
    """A run that had not ended at `at`."""

    source: str
    kind: RunKind
    started: datetime


@dataclass(frozen=True, slots=True)
class IncidentFact:
    """A source that the repair agent looks after, from the run that failed until it is healed."""

    key: str
    source: str
    state: IncidentState
    run_id: int
    last_run_id: int
    opened: datetime
    closed: datetime | None = None
    pull_request: str | None = None


@dataclass(frozen=True, slots=True)
class MissedRun:
    """A daily run that did not start when it was due, nor before the next one was."""

    source: str
    due: datetime
    ended: datetime | None
    """When a later daily run was published."""
    times: int = 1


class Why(StrEnum):
    """Why a document was not collected."""

    TOO_LARGE = "too large"  # over a limit of ours
    REMOVED = "removed passage"  # the file marks text as removed, which our reader cannot show
    UNREADABLE = "unreadable"  # the file came, and our reader did not take it
    NOT_DELIVERED = "not delivered"  # the portal gave no file, or a page for people
    NOT_LISTED = "not listed"  # an unpublished run listed it, and no run after it did
    UNKNOWN = "unknown"  # also a fault of ours

    @property
    def refused(self) -> bool:
        """The file came and was not taken. It will not come until the portal changes the file, or
        what it says about it, or our reader changes (`lawc.runs.failures.Failure.refused`)."""
        return self in (Why.TOO_LARGE, Why.REMOVED, Why.UNREADABLE)


@dataclass(frozen=True, slots=True)
class MissingDocument:
    """A document that a published run could not collect."""

    source: str
    document: str
    since: datetime
    why: Why
    arrived: datetime | None = None
    held: bool = False
    """We had the document when it failed. The portal listed it again, which does not say that its
    text changed."""
    failed: datetime | None = None
    """The last time that it failed."""
    law: str = ""
    """The id of the law that it is a version of. Empty when it is the document itself."""
    named: Named | None = None
    """What a person calls the law."""
    language: str | None = None
    version: date | None = None
    """When this version starts to apply, which can be a day to come."""
    newer: bool = False
    """It is newer than what else we have of the law: in its language, else in any."""
    have: tuple[tuple[str, date], ...] = ()
    """The start of the newest version that we have of the law, per language."""
    asked: bool = False
    """The next daily run is sure to ask the portal for it again. False also when not known."""
    size: tuple[int, int] | None = None
    """For one that is too large, when the run says it: its bytes, and how many our reader takes."""


@dataclass(frozen=True, slots=True)
class ClosedPortal:
    """A portal that nothing is asked of, since `since`."""

    host: str
    since: datetime


DAILY = "daily"
"""What a note is about when it is about a source's daily run or copy, not about a document."""

CAUSES = {"too_large": Why.TOO_LARGE, "removed": Why.REMOVED}
"""What a note can be about when one repair is for every document of a source that is missing for
that reason, also for those that come later. A file that cannot be read has no single cause."""


@dataclass(frozen=True, slots=True)
class NoteFact:
    """Who repairs a problem, and when that goes live (`lawc.digest.notes`)."""

    source: str
    about: str
    """The id of a law or a document, one of `CAUSES`, or `DAILY`."""
    who: str
    what: str
    """A sentence or more about the repair."""
    said: datetime
    live: datetime | date | None = None
    """When it goes live: a time, a day without an hour, or not planned yet."""

    @property
    def due(self) -> datetime | None:
        """The time after which it must be live: of a day, its end."""
        if self.live is None or isinstance(self.live, datetime):
            return self.live
        return datetime.combine(self.live + timedelta(days=1), time(), AMSTERDAM)


@dataclass(frozen=True, slots=True)
class AlertFact:
    """One alert: a rule and its labels, with every time it fired in the period as one."""

    rule: str
    labels: Mapping[str, str]
    began: datetime
    ended: datetime | None
    times: int = 1


@dataclass(frozen=True, slots=True)
class Alerts:
    """What Grafana said. `gap` says what is not known, and nothing may hide it."""

    found: tuple[AlertFact, ...] = ()
    gap: str | None = None


@dataclass(frozen=True, slots=True)
class Facts:
    """Everything one email is made from."""

    since: datetime
    at: datetime
    sources: tuple[SourceInfo, ...]
    alerts: Alerts
    runs: tuple[RunFact, ...] = ()
    going_on: tuple[GoingOn, ...] = ()
    incidents: tuple[IncidentFact, ...] = ()
    missed: tuple[MissedRun, ...] = ()
    missing: tuple[MissingDocument, ...] = ()
    missing_known: bool = True
    """False when they could not be read: then `missing` is empty and says nothing."""
    closed: tuple[ClosedPortal, ...] = ()
    closed_known: bool = True
    """False for a day long ago: the table knows only which portals are closed now."""
    scheduled: frozenset[str] = field(default_factory=frozenset)
    """The sources that ever had a daily run."""
    queued: frozenset[str] = field(default_factory=frozenset)
    """The sources with a run that waits for the worker, or that it is making. For a day long ago
    nobody knows: then each one counts."""
    healer_enabled: bool = False
    batch_released: frozenset[str] = field(default_factory=frozenset)
    """The sources whose first batch the owner had released by then (`lawc batch release`)."""
    notes: tuple[NoteFact, ...] = ()
    """What was said by then about repairs (`lawc notes add`)."""
    last_sent: date | None = None
    """The day of the last email that was sent before this one, when one is known."""
