"""One list of problems from the facts: each once, and resolved or not (docs/daily-email.md §4).

Resolved means that it works again:

- a run that waits for review: it was released, or a later run published the same days;
- a daily run that was not published: a later one was. After a portal's refusal any later
  published run that asked the portal counts, since the portal answers again;
- a daily run that was cancelled: one was published that day or later;
- a backfill that was not published: its stored files were read again and published, or a later
  run that did the same work was (`collect.redoes`). When the tables cannot tell, it is not
  resolved, and the owner closes it with `lawc runs cancel`;
- a daily run that never came: a later daily run was published;
- a daily copy that is missing, of a source that publishes nothing yet: a later copy is complete;
- a document that could not be collected: we have it now, in a version that we got after it
  failed. Grafana's alert about it ends at the
  next run without a new failure, which says nothing about the document;
- an incident: it is healed;
- any other alert: it stopped firing.

An alert about a run, an incident, a document or a portal that is here already adds nothing. One
that still fires has a line that is not resolved, its own or that one (`_about`).

No text from outside is in a problem, except the id of a document: a run's reason can quote a
document, so only its numbers are used (`lawc.health.causes`).
"""

import re
from bisect import bisect_left
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum

from lawc.db.models import RunKind, RunStatus, RunVerdict
from lawc.db.models.healer import IncidentState
from lawc.digest.commands import COMPOSE, backfill, close, copy, correct, lawc, reread
from lawc.digest.facts import (
    AMSTERDAM,
    CAUSES,
    DAILY,
    SOME,
    AlertFact,
    ClosedPortal,
    CopyFact,
    Facts,
    IncidentFact,
    MissedRun,
    MissingDocument,
    NoteFact,
    RunFact,
    SourceInfo,
    Why,
    day_before,
    day_name,
)
from lawc.digest.names import DUTCH_ONLY, Named, named
from lawc.health.causes import (
    APPLY,
    CORRECTION,
    PROVIDER_ERROR,
    PUBLISH_DIED,
    TOO_MANY_CHANGES,
    cause,
)
from lawc.health.checks import Check
from lawc.runs.copies import LATE_START, NOT_ENDED, OTHER_ROUTE

SERVER = "Server"
SLACK = timedelta(minutes=30)
"""An alert fires, and ends, some minutes after what it is about."""
RELEASING = timedelta(seconds=0.15)
"""How long a release takes per document: the four large ones of December 2026 took 0.07 to 0.13 s.
Its time is that of its start, and an email made before its end still says that the run is held. So
the next one tells it when it may have been going on then, which can be twice. A slower release is
told in neither, nor is one that changed nothing: the tables have no time for that one."""
NAMED = 3
"""So many runs of one kind are named; the others are counted."""
LAWS = 10
"""So many laws with a missing document have a line; the others are counted."""
_ALWAYS = datetime(9000, 1, 1, tzinfo=UTC)
_NEVER = datetime(1000, 1, 1, tzinfo=UTC)

_NUMBERS = re.compile(r"(?:health checks failed: )?(\d+) of (\d+) ")
_FIRST_BATCH = re.compile(r"(\d+) documents of .* a new source has at most (\d+) until ")


@dataclass(frozen=True, slots=True)
class About:
    """One line about one law or document: its name, which is a link, and what we say of it."""

    named: Named
    text: str


class Fault(StrEnum):
    """Where a problem is, as the email says it. Only what the facts show: else `UNCLEAR`."""

    OURS = "Our software."
    SERVER = "The home server."
    PORTAL = "The portal."
    NOBODY = "Nobody."
    UNCLEAR = "Not clear yet."


@dataclass(frozen=True, slots=True)
class Advice:
    """What happens now with a problem that is open, and what the owner does about it."""

    now: str
    you: str = ""
    """Empty when there is nothing for the owner to do."""
    command: str = ""
    """What to type or to open for `you`. Of some commands each is a line."""
    waits: bool = False
    """Only the owner can do it, such as a release. So no note about a repair takes its place."""


@dataclass(frozen=True, slots=True)
class Problem:
    """One thing that went wrong. While it is open it has four answers: what is wrong, whose fault
    it is, what happens now, and what the owner does."""

    name: str
    """What it is about: a source's name, or `SERVER`."""
    what: str
    began: datetime
    ended: datetime | None = None
    wrong: tuple[str, ...] = ()
    """What is wrong: a sentence, and its parts, which become a list."""
    fault: Fault = Fault.UNCLEAR
    because: str = ""
    """Why it is put there."""
    now: str = ""
    """What happens now, when nobody does anything."""
    you: str = ""
    """What the owner does. Empty when that is nothing."""
    repair: str = ""
    """Who repairs it and when that goes live, from a note (`NoteFact`)."""
    waits: bool = False
    """As in `Advice`."""
    solved: str = ""
    """How it was resolved."""
    command: str = ""
    """What to type or to open. Of some commands each is a line. Only with `you`."""
    about: tuple[About, ...] = ()
    """The documents it is about, after the parts of `wrong`."""
    more: str = ""
    """How many there are beside those that it names."""
    source: str | None = None
    runs: frozenset[int] = field(default_factory=frozenset)
    verdict: RunVerdict | None = None
    daily: bool = True
    """False for a backfill, which says nothing about the daily collection."""
    says: Mapping[str, datetime] = field(default_factory=dict)
    """The alerts that this line is about, by rule. An alert that began (much) later than the time
    here is about something else."""
    hosts: frozenset[str] = field(default_factory=frozenset)
    """The closed portals that this line names."""
    unrecorded: bool = False
    """A backfill that was killed, so nothing says what it had to collect."""
    in_order: bool = False
    """A held correction. Once a newer one is released, `lawc release` refuses it."""
    other: str = ""
    """The commands for when nobody needs the work, as `command`."""
    other_text: str = "If nobody needs it:"
    closed: bool = False
    """A person closed it: nobody needs the work, which was not done."""
    known: datetime | None = None
    """When an email can first have shown that it had ended, if that is later than `ended`."""

    @property
    def resolved(self) -> bool:
        return self.ended is not None

    @property
    def needs(self) -> bool:
        """The owner has to do something: so the email says what. Never when it is resolved."""
        return bool(self.you) and not self.resolved

    @property
    def text(self) -> str:
        """All its sentences in the order of the email."""
        open_ = (self.fault.value, self.because, self.now, self.you, self.repair)
        said = (*self.wrong, self.more, *((self.solved,) if self.resolved else open_))
        return " ".join(sentence for sentence in said if sentence)

    def advised(self, advice: Advice) -> "Problem":
        return replace(
            self, now=advice.now, you=advice.you, command=advice.command, waits=advice.waits
        )


def _family(run: RunFact) -> str:
    """Runs that do each other's work."""
    if run.corrects:
        return "correction"
    if run.rereads is not None:
        return "reread"
    return "backfill" if run.kind is RunKind.BACKFILL else "daily"


def _called(run: RunFact) -> str:
    match _family(run):
        case "correction":
            return "correction of published documents"
        case "reread":
            return "second reading of stored files"
        case "backfill":
            return "one-time collection"
    return "daily run" if run.kind is RunKind.SCHEDULED else "run started by hand"


@dataclass(frozen=True, slots=True)
class _History:
    """When the work of each run was done, read once from the last run to the first: a year has
    thousands of runs, and looking through all of them for each one takes seconds.

    One rule holds for all: a run is settled only when the tables show that its own work was
    published."""

    by_id: dict[int, RunFact]
    live: dict[int, datetime | None]
    """When all of a run's documents went live: its own, or those of the run that read all of its
    files again."""
    daily: dict[str, list[RunFact]]
    """The published daily runs of each source, the newest first. One that started late is out."""
    answered: dict[int, datetime | None]
    """When a later run that asked the portal was published. One that reads stored files, or that
    corrects published documents, asks nothing."""
    read_again: dict[int, list[RunFact]]
    """The runs that read a run's files again, the newest first."""
    dailies: dict[str, list[datetime]]
    """When the daily runs of each source were published, in that order."""
    last_judged: dict[str, int]
    """The newest run of each source that has a verdict: what the alerts are about."""
    known: dict[tuple[str, datetime], datetime]
    """For each release, by its source and time: when an email can first have shown it."""

    @classmethod
    def of(cls, runs: Iterable[RunFact]) -> "_History":
        found = cls({}, {}, defaultdict(list), {}, defaultdict(list), defaultdict(list), {}, {})
        portal: dict[str, datetime] = {}
        for run in sorted(runs, key=lambda run: run.id, reverse=True):
            source, family = run.source, _family(run)
            found.by_id[run.id] = run
            if run.verdict is not None:
                found.last_judged.setdefault(source, run.id)
            if run.released and run.published is not None:
                shown = run.published + run.documents * RELEASING
                found.known[source, run.published] = shown
            found.answered[run.id] = portal.get(source)
            again = [r.published for r in found.read_again.get(run.id, ()) if r.whole]
            live = run.published or min((moment for moment in again if moment), default=None)
            found.live[run.id] = live
            if run.rereads is not None:
                found.read_again[run.rereads].append(run)
            if live is None or family in ("reread", "correction"):
                continue
            portal[source] = min(live, portal.get(source, live))
            if family == "daily":
                if not run.late:
                    found.daily[source].append(run)
                found.dailies[source].append(live)
        for moments in found.dailies.values():
            moments.sort()
        return found

    def origin(self, run: RunFact) -> RunFact | None:
        """The run whose work `run` was to finish by reading its files again."""
        first = self.by_id.get(run.rereads) if run.rereads is not None else None
        if first is None or first.published is not None or first.status is RunStatus.CANCELLED:
            return None
        return first

    def settled(self, run: RunFact) -> datetime | None:
        """When `run` stopped being a problem, or None: its work was done, or a person closed it."""
        done = self.done(run)
        if run.published is None and run.closed is not None and (done is None or run.closed < done):
            return run.closed
        return done

    def _followed(self, run: RunFact) -> datetime | None:
        """When a later daily run that read this one's days too was published."""
        moments = (
            self.live[later.id]
            for later in self.daily.get(run.source, ())
            if later.id > run.id
            and (later.since is None or run.since is None or later.since <= run.since)
        )
        return min((moment for moment in moments if moment), default=None)

    def left(self, run: RunFact) -> bool:
        """Whether a later daily run was published and did not read all the days of this one. Then
        the next one will not either."""
        return any(later.id > run.id for later in self.daily.get(run.source, ()))

    def done(self, run: RunFact) -> datetime | None:
        """When the work of `run` was published, by itself or by another run."""
        if run.published is not None:
            return run.published
        match _family(run):
            case "daily" if run.verdict is not RunVerdict.HELD:
                if run.verdict is not RunVerdict.BLOCKED and (live := self.live[run.id]):
                    return live
                return self._followed(run)
            case "reread":
                if (first := self.origin(run)) is not None:
                    done = self.done(first)
                    if done is not None or first.closed is None:
                        return done
                later = (
                    other.published
                    for other in self.read_again.get(run.rereads or 0, ())
                    if other.id > run.id and other.whole >= run.whole
                )
                return min((moment for moment in later if moment), default=None)
        if (live := self.live[run.id]) is not None:
            return live
        if run.corrects:
            return None  # the tables do not say which documents a later correction was about
        if run.verdict is RunVerdict.HELD:
            return self.live.get(run.overtaken_by) if run.overtaken_by is not None else None
        redone = (self.live.get(number) for number in run.redone_by)
        return min((moment for moment in redone if moment), default=None)

    def next_daily(self, run: RunFact) -> datetime | None:
        """When a daily run of the source was first published after `run` had ended."""
        moments = self.dailies.get(run.source, [])
        after = bisect_left(moments, run.ended)
        return moments[after] if after < len(moments) else None


def _share(reason: str | None, sentence: str, numbers: re.Pattern[str] = _NUMBERS) -> str:
    """`sentence` with the two numbers that the reason starts with; empty without them."""
    found = numbers.match(reason or "")
    if found is None:
        return ""
    some, whole = (f"{int(number):,}" for number in found.groups())
    return sentence.format(some=some, whole=whole)


@dataclass(frozen=True, slots=True)
class _Story:
    """What went wrong with a run, and whose fault it is."""

    what: str
    wrong: str
    fault: Fault
    because: str = ""


_ASKS_A_PERSON = "So many changes at once wait until a person has looked at them."


_NO_GOOD_ANSWER = "It gave an error or did not answer."


def _story(run: RunFact) -> _Story:
    """What went wrong with a run. Its second part is empty when no number or fact is known."""
    called = _called(run)
    held, rejected = f"{called} held for review", f"{called} rejected"
    if run.verdict is None:
        because = "Our server restarted, or somebody stopped it. We do not know which."
        # Nor is what it had to do: it can be a collection or a correction.
        if called == "one-time collection" and not run.again and not run.reads_copy:
            called = "run started by hand"
        return _Story(f"{called} stopped halfway", "It did not finish.", Fault.UNCLEAR, because)
    why = cause(run.verdict, run.reason, corrects=run.corrects)
    some = "{some} of {whole} documents "
    match why:
        case Check.BLOCKED:
            return _Story("the portal refuses access", "", Fault.PORTAL, "It refuses our requests.")
        case Check.UNVERIFIED:
            text = f"{some}are not the same as the portal says that they are: their size or "
            text += "checksum differs."
            because = "The files can be damaged, or what the portal says about them is wrong."
            return _Story(held, _share(run.reason, text), Fault.UNCLEAR, because)
        case Check.FIRST_BATCH:
            text = "With this run the source would have {some} documents. It may have at most "
            text += "{whole} until its first batch is released."
            because = "A new source waits until you have looked at its first documents."
            return _Story(held, _share(run.reason, text, _FIRST_BATCH), Fault.NOBODY, because)
        case _ if why in (CORRECTION, TOO_MANY_CHANGES):
            text = "It changes {some} of {whole} published documents."
            return _Story(held, _share(run.reason, text), Fault.NOBODY, _ASKS_A_PERSON)
        case _ if run.verdict is RunVerdict.HELD:
            because = "One of our checks stopped it, so that a person looks at it first."
            return _Story(held, "", Fault.NOBODY, because)
        case Check.FETCH_FAILURES:
            text = f"{some}could not be downloaded."
            because = "The portal did not send them, or our software did not take its answers."
            return _Story(rejected, _share(run.reason, text), Fault.UNCLEAR, because)
        case Check.PARSE_FAILURES:
            text, because = f"{some}could not be read.", "Our reader does not understand the files."
            return _Story(rejected, _share(run.reason, text), Fault.OURS, because)
        case Check.SCHEMA_DRIFT:
            text = "The portal used a new version of its file format."
            return _Story(rejected, text, Fault.OURS, "Our reader does not know that version yet.")
        case Check.NULL_RATE:
            text = "A field that every document has was often empty."
            because = "The portal left it out, or our reader missed it."
            return _Story(rejected, text, Fault.UNCLEAR, because)
        case Check.VOLUME:
            because = "The portal listed too few, or we asked in a wrong way."
            return _Story(rejected, "It found too few documents.", Fault.UNCLEAR, because)
        case Check.COMPLETION if run.silent_host:
            text = f"The run stopped after {run.silent_requests:,} requests in a row without a "
            text += "good answer."
            because = f"{run.silent_host} gave an error or did not answer."
            return _Story(f"{called} failed", text, Fault.PORTAL, because)
        case Check.COMPLETION if run.unreachable:
            return _Story(f"{called} failed", "It did not finish.", Fault.PORTAL, _NO_GOOD_ANSWER)
        case Check.COMPLETION:
            text = "It stopped on an error before its list was complete."
            return _Story(
                f"{called} failed", text, Fault.UNCLEAR, "The worker's log has the error."
            )
        case _ if why in (APPLY, PROVIDER_ERROR, PUBLISH_DIED):
            because = "Publishing it stopped on an error."
            return _Story(f"{called} not published", "", Fault.OURS, because)
        case _:
            because = "This email does not know the reason. The run's row has it."
            return _Story(rejected, "Its health checks failed.", Fault.UNCLEAR, because)


def _closed(run: RunFact, facts: Facts, history: _History) -> str | None:
    """The portal that refused `run` and is still closed, or None. For a day long ago nobody
    knows which portals were closed: then it was, unless a later run got through."""
    hosts = next((s.hosts for s in facts.sources if s.key == run.source), ())
    if closed := [portal.host for portal in facts.closed if portal.host in hosts]:
        return closed[0]
    if facts.closed_known or history.answered[run.id] is not None:
        return None
    return (hosts or ("HOST",))[0]


def _over_first_batch(run: RunFact) -> bool:
    return cause(RunVerdict.HELD, run.reason, corrects=run.corrects) == Check.FIRST_BATCH


def _first_batch(run: RunFact, facts: Facts) -> Advice:
    """What to do about a run that would pass the limit of a new source. `lawc release` refuses it
    until the owner has released the batch."""
    if run.source in facts.batch_released:
        text = "You have released its first batch. Look at the changes of this run, then release "
        return Advice(_WAITS, f"{text}it too:", lawc("release", str(run.id)), waits=True)
    text = "Check its documents, then release the first batch. What to check, and how to release:"
    return Advice(_WAITS, text, FIRST_BATCH_HOW, waits=True)


def _advice(run: RunFact, story: _Story, facts: Facts, host: str | None) -> Advice:
    """For a run that is not resolved: what happens now, and what the owner does. `host` is the
    closed portal that refused it. Only a run that would resolve this one is waited for: nothing
    tells which work a backfill does before it ends."""
    family = _family(run)
    going = {g.kind is RunKind.BACKFILL for g in facts.going_on if g.source == run.source}
    gone = run.corrects and run.overtaken_by is not None  # `lawc release` refuses it now
    if run.verdict is RunVerdict.HELD and not gone:
        if _over_first_batch(run):
            return _first_batch(run, facts)
        text = "Look at its changes, then release it:"
        return Advice(_WAITS, text, lawc("release", str(run.id)), waits=True)
    if host is not None:
        return Advice(_SHUT, _OPEN_IT, lawc("rates", "show", host), waits=True)
    if family == "daily":
        return _next_daily(run, story, facts, going=False in going)
    if run.verdict is None and not run.again and not run.reads_copy:
        return _unrecorded([run], facts) if run.met is None else _met(run, facts)
    return _by_hand(run, going, gone=gone)


def _met(run: RunFact, facts: Facts) -> Advice:
    """What to do about a killed backfill that was started again with its files."""
    number, met, stored = run.met or (0, 0, 0)
    text = f"It is not recorded what run {run.id} had to collect. Run {number} met {met:,} of its "
    text += f"{stored:,} files. "
    if any(going.source == run.source for going in facts.going_on):
        return Advice(_BUSY)
    text += "If that was all its work, close it:"
    return Advice(ALONE, text, lawc("runs", "cancel", str(run.id)))


# `lawc runs cancel` takes the source's lock. And the one that is going on often does its work.
_BUSY = (
    "Another run of this source is going on now. When it has ended, the next email says what to do "
    "about this one."
)


def _unrecorded(runs: Sequence[RunFact], facts: Facts) -> Advice:
    """What to do about backfills of one source that were killed. They store nothing about their
    work, so the owner compares them with those that came later."""
    source, numbers = runs[0].source, sorted(run.id for run in runs)
    one = len(numbers) == 1
    said = f"run {numbers[0]}" if one else f"runs {_and([str(number) for number in numbers])}"
    text = f"It is not recorded what {said} had to collect."
    if any(going.source == source for going in facts.going_on):
        return Advice(_BUSY if one else _BUSY.replace("this one.", "these."))
    since = [
        (run.documents, run.id, run.published, run.work or "route not recorded")
        for run in facts.runs
        if run.source == source
        and run.id > numbers[0]
        and _family(run) == "backfill"
        and run.published is not None
    ]
    # The largest first: a killed run is one of days, and later ones are often of a few documents.
    later = [
        f"run {number} on {day_name(when.astimezone(AMSTERDAM))} ({work}; {count:,} documents)"
        for count, number, when, work in sorted(since, reverse=True)
    ]
    close = "close it" if one else "close each of them"
    their = "its" if one else "their"
    if later:
        listed = _and(
            [*later[:NAMED], *([f"{len(later) - NAMED} smaller"] if later[NAMED:] else [])]
        )
        text = f"{text} Published since: {listed}. If they did {their} work, or nobody needs it, "
    else:
        text = f"{text} No other one-time collection was published since. If nobody needs it, "
    commands = [lawc("runs", "cancel", str(number)) for number in numbers[:NAMED]]
    if numbers[NAMED:]:
        close += f" (here are {NAMED}, and {len(numbers) - NAMED} more go the same way)"
    return Advice(ALONE, f"{text}{close}:", "\n".join(commands))


def _and(names: Sequence[str]) -> str:
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


ALONE = "Nothing by itself."


_WAITS = "Nothing by itself: it waits for you."


def _next_daily(run: RunFact, story: _Story, facts: Facts, *, going: bool) -> Advice:
    """What becomes of a daily run that was not published. The next one tries again. The owner has
    to act only when that one can fail in the same way."""
    if going:
        return Advice("Another run is going on now.")
    if run.verdict is RunVerdict.BLOCKED:
        return Advice("The portal is open again. The next daily run tries again.")
    if run.source not in facts.scheduled:
        return Advice("This source is still being set up, so it has no daily run yet.")
    if story.fault is Fault.PORTAL or run.verdict is None:
        return Advice("The next daily run tries again.")
    return Advice(
        "The next daily run tries again, but it can fail in the same way.",
        "Find out what went wrong, or try again now:",
        lawc("run", run.source, "--defer"),
    )


def _by_hand(run: RunFact, going: Collection[bool], *, gone: bool) -> Advice:
    """What to do about a run that nothing starts again by itself. `going`: for each run of the
    source that goes on now, whether it is a backfill."""
    if _family(run) == "correction":
        what = f"Run {run.overtaken_by} corrected documents since, so this one can no longer be "
        what = f"{what}released. " if gone else ""
        what += "Check whether another correction did its work. To make it again, put the ids of "
        what += "its documents in documents.txt, one on each line. Then start it"
        command = correct(run.source)
    elif run.rereads is not None:
        what, command = f"Read the files of run {run.rereads} once more", ""
        command = reread(run.source, run.rereads, whole=run.whole)
    elif run.reads_part:
        what = f"Read its documents once more. Their ids are in the row of run {run.id}, in "
        what += f"stats.read_copies.works: put them in place of {SOME}. Start it"
        command = lawc("read-copies", run.source, "--works", SOME)
    elif run.reads_copy:
        what, command = "Read the daily copy once more", lawc("read-copies", run.source)
    elif not run.again:
        what = f"It is not recorded what run {run.id} had to collect. If you know, put its days in "
        what += "place of DATE, and start it again"
        command = backfill(f"{run.source} --from DATE --to DATE")
    elif run.again.endswith(f" {SOME}"):
        what = f"Start it again. Its works are in the row of run {run.id}, in stats.works: put "
        what += f"them in place of {SOME}. Start it"
        command = backfill(run.again)
    else:
        what, command = "Start it again", backfill(run.again)
    # One run at a time: a second one of the same source is refused.
    if True in going:
        what += " when the one-time collection that is going on now has ended, unless that one did "
        return Advice(ALONE, f"{what}this work:", command)
    if going:
        what += " when the run that is going on now has ended"
    return Advice(ALONE, f"{what}:", command)


_SHUT = "Nothing by itself: we ask this portal for nothing until somebody opens it again."


_OPEN_IT = "Find out why it refused, then open it again. This shows why, and how to open it:"


_UNPUBLISHED = "Nothing of this run is published."


_VERDICT_ALERTS = {
    RunVerdict.BLOCKED: "source blocked",
    RunVerdict.QUARANTINED: "run quarantined",
    RunVerdict.HELD: "run held for review",
}


def _cancelled(run: RunFact, facts: Facts, names: Mapping[str, str]) -> Problem | None:
    """A daily run that was cancelled, when no other was published that day or since. A cancelled
    backfill is work that nobody waits for."""
    if _family(run) != "daily" or run.source not in facts.scheduled:
        return None
    day = run.ended.astimezone(AMSTERDAM).date()
    if any(
        other.published is not None
        and not other.late
        and other.source == run.source
        and _family(other) == "daily"
        and other.published.astimezone(AMSTERDAM).date() >= day
        for other in facts.runs
    ):
        return None
    return Problem(
        name=names[run.source],
        what=f"{_called(run)} cancelled",
        began=run.ended,
        wrong=("Nothing was published that day.",),
        fault=Fault.NOBODY,
        because="A person cancelled the run.",
        now="The next daily run tries again.",
        source=run.source,
        runs=frozenset({run.id}),
        says={"source stale": _ALWAYS},
    )


def _runs(facts: Facts, names: dict[str, str]) -> list[Problem]:
    found: list[Problem] = []
    runs = [run for run in facts.runs if run.copy is None]  # the others: `_copies`
    history = _History.of(runs)
    enabled = {source.key for source in facts.sources if source.enabled}
    for run in runs:
        if run.published and not run.released:
            continue
        if run.status is RunStatus.CANCELLED:
            if (cancelled := _cancelled(run, facts, names)) is not None:
                found.append(cancelled)
            continue
        if (first := history.origin(run)) is not None and first.closed is None:
            continue  # its work is that of the run whose files it read, and so is its line
        again = [
            r
            for r in history.read_again.get(run.id, ())
            if r.published is None and r.status is not RunStatus.CANCELLED and r.closed is None
        ]
        if run.published is not None or run.closed is not None:
            again = []  # each has a line of its own: closing this run says nothing about them
        ended = history.settled(run)
        last = max([run.ended, *(r.ended for r in again)])
        if ended is None and run.source not in enabled and last <= facts.since:
            continue  # nobody waits for a source that is switched off
        found.append(_run(run, again, ended, facts, history, names))
    return found


def _run(
    run: RunFact,
    again: Sequence[RunFact],
    ended: datetime | None,
    facts: Facts,
    history: _History,
    names: Mapping[str, str],
) -> Problem:
    """The line of a run that was not published, or that was released. `again` are the runs that
    read its files again and were not published either: they are in this line."""
    verdict = RunVerdict.HELD if run.released else run.verdict
    story = _story(replace(run, verdict=verdict))
    daily = _family(run) == "daily"
    advice, solved, other, host = Advice(""), "", "", None
    wrong = [story.wrong or ("" if run.released else _UNPUBLISHED)]
    if ended is None:
        if run.verdict is RunVerdict.BLOCKED:
            host = _closed(run, facts, history)
        waiting = next((r for r in again if r.verdict is RunVerdict.HELD), None)
        advice = _advice(waiting or run, story, facts, None if waiting else host)
        unread = (
            daily
            and run.verdict is not RunVerdict.HELD
            and host is None
            and run.source in facts.scheduled
            and history.left(run)
        )
        if unread:
            advice = Advice(_UNREAD, "Read those days now:", _its_days(run))
        if waiting is not None:
            wrong.append(f"Run {waiting.id} read its files again and was held for review.")
        elif again:
            number = again[0].id
            wrong.append(f"Run {number} read its files again and was not published either.")
        if host is None and advice.you:
            lines = _other([*again, run], facts, daily=history.left(run))
            other = "\n".join(line for line in lines if line not in advice.command.splitlines())
    elif ended == run.closed:
        solved = f"You closed it. Your reason: {run.closed_why}"
    elif run.released:
        solved = "You released it."
    else:
        solved = _how(run, history)
    if run.verdict is RunVerdict.BLOCKED and ended is not None and daily:
        story = replace(story, what="the portal refused access")
    if run.verdict is RunVerdict.BLOCKED and not daily and host is None:
        story = replace(story, what=f"{_called(run)} refused by the portal")  # it answers again
    says: dict[str, datetime] = {}
    for one in (run, *again):
        its = RunVerdict.HELD if one.released else one.verdict
        if its in _VERDICT_ALERTS:
            rule = _VERDICT_ALERTS[its]
            # Its alert can start again at any time, such as after a deploy, while the run waits or
            # is the source's newest: it is still about this one.
            about = its is RunVerdict.HELD or history.last_judged.get(run.source) == one.id
            until = _ALWAYS if ended is None and about else one.ended
            says[rule] = max(until, says.get(rule, until))
    if daily:
        # An alert that began later is about what stopped publishing after that.
        says["source stale"] = history.next_daily(run) or _ALWAYS
    known = None if ended is None else history.known.get((run.source, ended))
    closed = ended is not None and ended == run.closed
    if ended is not None and again:
        ended = max(ended, *(r.ended for r in again))
    return Problem(
        name=names[run.source],
        what=story.what,
        began=run.ended,
        ended=ended,
        wrong=tuple(part for part in wrong if part),
        fault=story.fault,
        because=story.because,
        solved=solved,
        source=run.source,
        runs=frozenset({run.id}),
        verdict=verdict,
        daily=daily or host is not None,
        says=says,
        hosts=frozenset() if host is None else frozenset({host}),
        unrecorded=ended is None
        and run.verdict is None
        and run.met is None
        and not daily
        and not run.again
        and not run.reads_copy,
        in_order=ended is None
        and run.corrects
        and run.verdict is RunVerdict.HELD
        and run.overtaken_by is None,
        other=other,
        closed=closed,
        known=known if known is None or ended is None else max(known, ended),
    ).advised(advice)


_UNREAD = "Nothing by itself: the runs since then did not read all of its days."


def _its_days(run: RunFact) -> str:
    since = [] if run.since is None else ["--since", run.since.isoformat()]
    return lawc("run", run.source, *since, "--defer")


def _other(runs: Sequence[RunFact], facts: Facts, *, daily: bool = False) -> list[str]:
    """The commands for when nobody needs the work of these runs. None for a run that was
    killed, when nothing says what it had to do: the advice is about that. Nor for a daily run,
    whose work the next one does, unless `daily` says that it does not. Each takes the source's
    lock, so there are none while another run is going on."""
    if any(going.source == runs[0].source for going in facts.going_on):
        return []
    return [
        close(run.id) if run.verdict is not None else lawc("runs", "cancel", str(run.id))
        for run in runs
        if run.verdict is RunVerdict.HELD
        or (
            (daily or _family(run) != "daily")
            and (
                run.verdict is not None
                or bool(run.again)
                or run.rereads is not None
                or run.reads_copy
            )
        )
    ]


def _in_order(runs: Sequence[RunFact]) -> tuple[tuple[str, ...], Advice]:
    """What some held corrections of one source change, and what to do about them."""
    changes = (
        f"Run {run.id} changes {_share(run.reason, '{some}') or 'some'} documents." for run in runs
    )
    text = "Look at the changes of each, then release them in this order. After a newer one, an "
    commands = "\n".join(lawc("release", str(run.id)) for run in runs)
    return (f"{len(runs)} corrections wait:", *changes), Advice(
        _WAITS, f"{text}older one is refused:", commands, waits=True
    )


def _how(run: RunFact, history: _History) -> str:
    """How a run that was not published itself was resolved."""
    refused = run.verdict is RunVerdict.BLOCKED and _family(run) == "daily"
    if not refused and history.live[run.id] is not None:
        return "Its files were all read again and published."
    if _family(run) == "daily":
        return "A later run was published."
    return "A later run did the same work."


_INCIDENT_ALERTS = {
    "incident unhealed": IncidentState.UNHEALED,
    "fix proposed": IncidentState.FIX_PROPOSED,
    "incident partly healed": IncidentState.PARTLY_HEALED,
}
"""The alerts that an incident's own line tells, while it is in that state. The one about a session
that was lost is not here: the incident still says that the repair agent has it."""


def _with_incident(incident: IncidentFact, runs: list[Problem], facts: Facts) -> Problem:
    """An incident and the daily runs that it is about, as one problem."""
    names = {source.key: source.name for source in facts.sources}
    healed = incident.closed is not None
    newest = max(runs, key=lambda problem: max(problem.runs), default=None)
    if newest is not None:
        what, wrong = newest.what, newest.wrong
        fault, because = newest.fault, newest.because
    else:
        was = next((run for run in facts.runs if run.id == incident.run_id), None)
        story = None if was is None or was.published is not None else _story(was)
        kind = "one-time" if was is not None and _family(was) != "daily" else "daily"
        what = f"the {kind} collection {'needed' if healed else 'needs'} a repair"
        wrong = (story.wrong,) if story and story.wrong else ()
        fault = story.fault if story else Fault.UNCLEAR
        because = story.because if story else "The run that failed is not known here."
    says = _merged(runs) | {
        rule: _ALWAYS if not healed and state is incident.state else _NEVER
        for rule, state in _INCIDENT_ALERTS.items()
    }
    return Problem(
        name=names.get(incident.source, incident.source),
        what=what,
        began=min([run.began for run in runs], default=incident.opened),
        ended=max([incident.closed, *(run.ended for run in runs if run.ended)])
        if incident.closed is not None
        else None,
        wrong=wrong or (_UNPUBLISHED,),
        fault=fault,
        because=because,
        solved="A later run was published.",
        source=incident.source,
        runs=frozenset().union(*(run.runs for run in runs)),
        verdict=RunVerdict.QUARANTINED,
        says=says,
    ).advised(Advice("") if healed else _repair(incident, facts))


def _merged(same: Iterable[Problem]) -> dict[str, datetime]:
    """The alerts of some lines that become one, each with its latest time."""
    says: dict[str, datetime] = {}
    for problem in same:
        for rule, until in problem.says.items():
            says[rule] = max(until, says.get(rule, until))
    return says


_SESSIONS = lawc("agent", "list")


def _repair(incident: IncidentFact, facts: Facts) -> Advice:
    request = incident.pull_request or _SESSIONS
    match incident.state:
        case IncidentState.FIX_PROPOSED:
            now = "The repair agent proposes a fix. It waits for your review."
            return Advice(now, "Review its pull request:", request, waits=True)
        case IncidentState.PARTLY_HEALED:
            now = "The repair agent has half a fix. It waits for your review."
            return Advice(now, "Look at its pull request:", request, waits=True)
        case IncidentState.UNHEALED:
            now = "The repair agent could not repair it. Nobody else works on it yet."
            return Advice(now, "Decide who repairs it. What the agent tried:", _SESSIONS)
        case _ if not facts.healer_enabled:
            now = "The repair agent is off, so nothing repairs it. The next daily run tries again."
            you = "Find out what went wrong, or try again now:"
            return Advice(now, you, lawc("run", incident.source, "--defer"))
        case IncidentState.INVESTIGATING:
            return Advice("The repair agent is working on it.")
        case _:
            return Advice("The repair agent will look at it. It has not started yet.")


def _incidents(facts: Facts, runs: list[Problem]) -> list[Problem]:
    """The runs, with the daily ones of an incident taken together. A backfill keeps its own line,
    which says how to do its work, and so does a run that is still open when the incident is not."""
    rest = list(runs)
    found: list[Problem] = []
    for incident in facts.incidents:
        about = [
            problem
            for problem in rest
            if problem.source == incident.source
            and problem.daily
            and problem.verdict is RunVerdict.QUARANTINED
            and (incident.closed is None or problem.resolved)
            and any(incident.run_id <= run <= incident.last_run_id for run in problem.runs)
            and (problem.ended is None or problem.ended > incident.opened)
        ]
        taken = {id(problem) for problem in about}
        rest = [problem for problem in rest if id(problem) not in taken]
        found.append(_with_incident(incident, about, facts))
    return found + rest


def _together(problems: Iterable[Problem], facts: Facts) -> list[Problem]:
    """Runs that failed the same way and ended with the same later run, as one problem."""
    groups: defaultdict[tuple[object, ...], list[Problem]] = defaultdict(list)
    for problem in problems:
        # Each run with work or a command of its own keeps its line.
        own = problem.ended is None and not problem.daily and not problem.unrecorded
        own = (own or problem.verdict is RunVerdict.HELD) and not problem.in_order
        same_way = problem.unrecorded or problem.in_order
        alone = (() if same_way else problem.command, problem.runs if own else ())
        groups[problem.name, problem.what, problem.ended, problem.needs, alone].append(problem)
    found = []
    for same in groups.values():
        newest = max(same, key=lambda problem: problem.began)
        runs = frozenset().union(*(problem.runs for problem in same))
        what = newest.what if len(runs) < 2 else f"{newest.what} ({len(runs)} times)"
        began = min(problem.began for problem in same)
        together = replace(newest, what=what, began=began, runs=runs, says=_merged(same))
        if len(runs) > 1 and newest.unrecorded:
            advice = _unrecorded([run for run in facts.runs if run.id in runs], facts)
            together = replace(together, wrong=("They did not finish.",)).advised(advice)
        if len(runs) > 1 and newest.in_order:
            waiting = sorted((run for run in facts.runs if run.id in runs), key=lambda run: run.id)
            wrong, advice = _in_order(waiting)
            first = "If nobody needs one of them, close that one. This closes the first:"
            other = "\n".join(_other(waiting[:1], facts))
            together = replace(together, wrong=wrong, other=other, other_text=first)
            together = together.advised(advice)
        found.append(together)
    return found


_NO_REPLY = re.compile(r"(\d+) requests? got no answer")


_NOT_GOT = re.compile(r"(\d+) documents? failed \(.*\)")


_NOT_THERE = re.compile(
    r"(\d+) (?:chapters(?: of .+)?|documents) are not there, and at most (\d+) "
)
"""How `lawc.runs.copies` and a collector word the reasons that the email counts as one number."""


@dataclass(frozen=True, slots=True)
class _Gap:
    """Why a copy is not complete."""

    wrong: tuple[str, ...]
    fault: Fault
    because: str = ""
    about: tuple[About, ...] = ()
    more: str = ""


_EXAMPLES = re.compile(r"(\d+ [^:]+): (.+?)(?: and (\d+) more)?")
"""A reason of a copy that ends in the first few of what it counts."""

_NOT_ASKED = re.compile(r"(\d+ documents or attachments) cannot be asked")
_NEXT_EXAMPLE = re.compile(
    r", (?=an attachment of the unknown type |the attachments of |['/]|None )"
)
_UNKNOWN_TYPE = re.compile(r"an attachment of the unknown type (None|'[^']*') in (/\S+)")
_NO_LIST = re.compile(r"the attachments of (/\S+), which names none")
_CUT = 120
"""GOV.UK's collector keeps so many characters of each, so the address in such a one can be cut."""


def _example(source: str, text: str, times: int) -> About | str:
    """One thing that could not be asked for, in words, with a link to its page where one is known.
    `times`: so many of the page have the same."""
    if len(text) < _CUT and (unknown := _UNKNOWN_TYPE.fullmatch(text)):
        what = "" if unknown[1] == "None" else f", {unknown[1]}"
        one = "an attachment does not say what kind of file it is."
        many = f"{times:,} attachments do not say what kind of file they are."
        if what:
            one = f"an attachment is of a kind that we do not know{what}."
            many = f"{times:,} attachments are of a kind that we do not know{what}."
        return About(named(source, unknown[2]), one if times == 1 else many)
    if len(text) < _CUT and (page := _NO_LIST.fullmatch(text)):
        return About(named(source, page[1]), "it does not say which attachments it has.")
    return f"{text[:1].upper()}{text[1:]}{f' ({times:,} times)' if times > 1 else ''}."


def _examples(source: str, reason: str) -> _Gap | None:
    """A reason that names the first few of what it counts, as a list with each of them once."""
    if (found := _EXAMPLES.fullmatch(reason)) is None:
        return None
    what, named_, more = found.groups()
    if not_asked := _NOT_ASKED.fullmatch(what):
        what = f"We could not ask the portal for {not_asked[1]}"
    counted = Counter(_NEXT_EXAMPLE.split(named_))
    lines = [_example(source, text, times) for text, times in counted.items()]
    return _Gap(
        (f"{what}:", *(line for line in lines if isinstance(line, str))),
        Fault.UNCLEAR,
        "The portal left something out, or our software does not know it yet.",
        tuple(line for line in lines if isinstance(line, About)),
        f"And {int(more):,} more." if more else "",
    )


def _number(pattern: re.Pattern[str], reasons: Iterable[str]) -> int:
    found = (pattern.fullmatch(reason) for reason in reasons)
    return next((int(match[1]) for match in found if match), 0)


def _gap(run: RunFact, made: CopyFact) -> _Gap:
    """Why a run gave no complete copy, and whose fault that is."""
    if made.gave_way:
        because = "It takes turns with the other runs, and needed more time."
        return _Gap(("It was not done by midnight.",), Fault.NOBODY, because)
    if run.status is RunStatus.CANCELLED:
        because = "A person cancelled the run."
        return _Gap(("It was cancelled before it was done.",), Fault.NOBODY, because)
    if run.status is not RunStatus.SUCCEEDED:
        story = _story(run)
        if not made.why:
            return _Gap((story.wrong,), story.fault, story.because)
        if run.silent_host:
            text = f"It stopped after {run.silent_requests:,} requests in a row without a good "
            because = f"{run.silent_host} gave an error or did not answer."
            return _Gap((f"{text}answer.",), Fault.PORTAL, because)
        if run.unreachable:
            return _Gap(("It stopped before it was done.",), Fault.PORTAL, _NO_GOOD_ANSWER)
        because = "The worker's log has the error."
        return _Gap(("It stopped on an error before it was done.",), Fault.UNCLEAR, because)
    return _lacking(run, [why for why in made.why if why != NOT_ENDED])


def _of(number: int) -> str:
    return "1 document" if number == 1 else f"{number:,} documents"


def _lacking(run: RunFact, reasons: Sequence[str]) -> _Gap:
    """What a copy that ran to its end lacks: one number, and then its parts. A document whose
    request got no answer is in two of the reasons, and counts once."""
    unanswered, failed = _number(_NO_REPLY, reasons), _number(_NOT_GOT, reasons)
    errors = min(unanswered, failed) or unanswered
    strange = max(failed - unanswered, 0)
    there = [(match, why) for why in reasons if (match := _NOT_THERE.match(why))]
    counted = {why for _, why in there}
    rest = [
        why
        for why in reasons
        if why not in counted and not _NO_REPLY.fullmatch(why) and not _NOT_GOT.fullmatch(why)
    ]
    if len(reasons) == len(rest) == 1 and (gap := _examples(run.source, rest[0])) is not None:
        return gap
    parts = []
    if errors:
        parts.append(f"{_of(errors)}: the portal gave an error or did not answer.")
    if strange:
        parts.append(f"{_of(strange)}: the portal's answer was not what we expected.")
    for match, _ in there:
        normal = f"Up to {int(match[2]):,} of these is normal."
        they = "it does" if int(match[1]) == 1 else "they do"
        parts.append(f"{_of(int(match[1]))}: the portal says that {they} not exist. {normal}")
    missing = errors + strange + sum(int(match[1]) for match, _ in there)
    parts += [_LACKS.get(why) or f"{why[:1].upper()}{why[1:]}." for why in rest]
    if missing and not rest:
        one, whole = missing == 1, f" of {run.listed:,}" if run.listed >= missing else ""
        documents = "document" if one and not whole else "documents"
        first = f"{missing:,}{whole} {documents} {'is' if one else 'are'} missing"
        wrong = (f"{first}:", *parts) if len(parts) > 1 else (f"{first}.",)
    else:
        wrong = ("It lacks something:", *parts) if len(parts) > 1 else tuple(parts)
    if errors and len(parts) == 1:
        return _Gap(wrong, Fault.PORTAL, _NO_GOOD_ANSWER)
    if rest and not missing and all(why in _LACKS for why in rest):
        return _Gap(wrong, Fault.NOBODY, "A person started the run in that way.")
    if len(parts) == 1 and there:
        most = int(there[0][0][2])
        text = f"The portal says that they do not exist, and up to {most:,} is normal."
        return _Gap(wrong, Fault.UNCLEAR, text)
    if len(parts) == 1 and strange:
        return _Gap(wrong, Fault.UNCLEAR, "The portal's answer was not what we expected.")
    because = "Somebody has to check whether the portal has a text for them." if missing else ""
    return _Gap(wrong or ("It is not known what it lacks.",), Fault.UNCLEAR, because)


_LACKS = {
    OTHER_ROUTE: "It took a route that does not list everything.",
    LATE_START: "It was started from a later time than was due.",
}
"""The reasons for which nothing goes on from a run: it could never be complete."""
FAILED_NAMED = 3
"""So many failed documents of a copy get a line. The sentence before says how many there are."""


def takes_turns(facts: Facts, source: str) -> bool:
    """Whether today's copy gave way to other runs and goes on by itself after them: a run of the
    source waits, or is going on. A deploy can have cut the newest turn short; the next one goes on
    all the same."""
    today = facts.at.astimezone(AMSTERDAM).date()
    made = [
        run.copy
        for run in facts.runs
        if run.source == source and run.copy is not None and run.copy.day == today
    ]
    gave_way = any(copy.gave_way for copy in made) and not any(copy.complete for copy in made)
    return gave_way and source in facts.queued


def _without_turns(
    runs: Sequence[tuple[RunFact, CopyFact]], done: date | None
) -> list[tuple[RunFact, CopyFact]]:
    """`runs` without those that only gave way. Of a day that ended so, its last one stays. None
    does of the day `done`, whose copy is complete or still goes on."""
    last = {made.day: run.id for run, made in runs}
    return [
        (run, made)
        for run, made in runs
        if not made.gave_way or (made.day != done and last[made.day] == run.id)
    ]


def _copies(facts: Facts, names: Mapping[str, str]) -> list[Problem]:
    """The daily copies that are missing (docs/collectors.md §6.6). The runs of a source since its
    last complete copy are one line: one complete copy is what they all were to give."""
    found: list[Problem] = []
    for source in facts.sources:
        runs = [run for run in facts.runs if run.source == source.key]
        if not any(run.copy for run in runs):
            continue
        lacking: list[tuple[RunFact, CopyFact]] = []
        whole: CopyFact | None = None
        for run in sorted(runs, key=lambda run: run.id):
            ended, how = None, ""
            if run.copy is None:
                if _family(run) == "daily" and not run.late and run.published is not None:
                    ended, how = run.published, "A later run was published."
            elif run.copy.complete:
                ended, how, whole = run.ended, "A later copy is complete.", run.copy
            elif whole is None or run.copy.day != whole.day:  # else that day has its copy
                lacking.append((run, run.copy))
                if run.closed is not None:
                    ended, how = run.closed, f"You closed it. Your reason: {run.closed_why}"
            if run.copy is not None and run.copy.complete:
                lacking = _without_turns(lacking, run.copy.day)
            if ended is not None and lacking:
                line = _copy_line(lacking, names)
                closed = ended == run.closed
                says = dict.fromkeys(line.says, ended)
                found.append(replace(line, ended=ended, solved=how, says=says, closed=closed))
            if ended is not None:
                lacking = []
        goes_on = takes_turns(facts, source.key)
        lacking = _without_turns(
            lacking, facts.at.astimezone(AMSTERDAM).date() if goes_on else None
        )
        if lacking and (source.enabled or lacking[-1][0].ended > facts.since):
            found.append(_open_copy(lacking, source, facts, names, first=whole is None))
    return found


def _failed_in(run: RunFact, made: CopyFact, *, among: bool) -> tuple[About, ...]:
    """The first documents that keep a copy from being complete. One that fails every day is left
    out by a person (docs/collectors.md §2.2), who has to know which. Of a run that stopped they
    say nothing: the portal was down. `among`: the list has other lines too, so that each has to
    say what it is."""
    if run.status is not RunStatus.SUCCEEDED:
        return ()
    text = "one of the missing documents." if among else ""
    return _once(
        About(named(run.source, document, title=made.called.get(document)), text)
        for document in made.failed[:FAILED_NAMED]
    )


def _once(lines: Iterable[About]) -> tuple[About, ...]:
    """Without a line that reads the same as an earlier one: some documents have no name of their
    own."""
    return tuple({(line.named.name, line.named.url, line.text): line for line in lines}.values())


def _copy_line(runs: Sequence[tuple[RunFact, CopyFact]], names: Mapping[str, str]) -> Problem:
    """The line of these runs without a complete copy, without what to do about it."""
    newest, made = runs[-1]
    times = f" ({len(runs)} times)" if len(runs) > 1 else ""
    gap = _gap(newest, made)
    return Problem(
        name=names[newest.source],
        what=f"daily copy not complete{times}",
        began=runs[0][0].ended,
        wrong=gap.wrong,
        fault=gap.fault,
        because=gap.because,
        about=(*gap.about, *_failed_in(newest, made, among=len(gap.wrong) > 1)),
        more=gap.more,
        source=newest.source,
        runs=frozenset(run.id for run, _ in runs),
        says={"daily copy missed": _ALWAYS},
    )


_TWO_STEPS = (
    "Find out why it refused, then open it again. The first command shows why, and how to open it. "
    "Then the second makes the copy:"
)


def _open_copy(
    runs: Sequence[tuple[RunFact, CopyFact]],
    source: SourceInfo,
    facts: Facts,
    names: Mapping[str, str],
    *,
    first: bool,
) -> Problem:
    """The same while no complete copy came. `first`: the source never had one. Such a copy can
    take days, and goes on from what an earlier day got (`lawc.runs.collect_only`)."""
    newest, made = runs[-1]
    today = made.day == facts.at.astimezone(AMSTERDAM).date()
    line = replace(
        _copy_line(runs, names),
        what="today's copy is not complete"
        if today
        else f"no complete copy, the last try was of {day_name(made.day)}",
    )
    if made.gave_way and today:
        line = replace(line, wrong=("It is not done. It gave way to other runs.",))
    goes_on = (today or first) and not any(reason in _LACKS for reason in made.why)
    command = lawc("run", source.key, "--defer")
    if first:
        command = copy(source.key, goes_on_from=newest.id if goes_on and not today else None)
    hosts = [portal.host for portal in facts.closed if portal.host in source.hosts]
    if hosts:
        both = f"{lawc('rates', 'show', hosts[0])}\n{command}"
        line = replace(line, hosts=frozenset(hosts[:1]))
        return line.advised(Advice(_SHUT, _TWO_STEPS, both, waits=True))
    going = any(g.source == source.key and g.kind is not RunKind.BACKFILL for g in facts.going_on)
    if going or takes_turns(facts, source.key):
        return line.advised(Advice("Another run is going on now."))
    if source.key not in facts.scheduled:
        now = "This source is still being set up. We start the copy again by hand."
        return line.advised(Advice(now))
    passes = line.fault is Fault.PORTAL or (newest.status is RunStatus.FAILED and not made.why)
    if passes and line.began > day_before(facts.at):
        return line.advised(Advice("The next daily run asks for what is missing."))
    by_hand = line.fault is Fault.NOBODY and not made.gave_way  # the next one is not
    now = "The next daily run tries again" + (
        "." if by_hand else ", but it can fail in the same way."
    )
    now += " What the portal changes until a copy is complete is lost."
    does = "asks only for what is missing" if goes_on else "starts today's copy"
    return line.advised(Advice(now, f"Try again now. This command {does}:", command))


def _missed(
    missed: MissedRun, names: dict[str, str], *, going: bool, copies: bool = False
) -> Problem:
    times = "" if missed.times == 1 else f" ({missed.times} times)"
    problem = Problem(
        name=names[missed.source],
        what=f"daily run did not start{times}",
        began=missed.due,
        ended=missed.ended,
        wrong=("It did not start at its time.",),
        fault=Fault.OURS,
        because="Our worker starts the runs.",
        solved="A later copy is complete." if copies else "A later run was published.",
        source=missed.source,
        says={"source stale": _ALWAYS, "daily copy missed": _ALWAYS},
    )
    if problem.resolved:
        return problem
    if going:
        return problem.advised(Advice("A run of this source is going on now."))
    command = lawc("run", missed.source, "--defer")
    text = "Check whether the worker is running, then start the run now:"
    return problem.advised(Advice("The next daily run starts at its time.", text, command))


class _Lack(StrEnum):
    """What is wrong with a law, as the title says it: now, and when it is over."""

    NEWER = "newer"
    ALL = "all"
    MAYBE = "maybe"

    def words(self, count: int, *, over: bool) -> str:
        one = count == 1
        some = "1 document" if one else f"{count:,} documents"
        if self is _Lack.ALL:
            return f"{some} missing"
        if self is _Lack.MAYBE:
            return f"{some} may have changed"
        verb = ("was" if one else "were") if over else ("is" if one else "are")
        return f"{'a newer version' if one else 'newer versions'} of {some} {verb} missing"


def _lack(documents: Iterable[MissingDocument]) -> _Lack:
    """Of a law in some languages, the one that we do not have decides, and of those one that is
    newer than what we have."""
    kinds = {
        _Lack.MAYBE if document.held else _Lack.NEWER if document.newer else _Lack.ALL
        for document in documents
    }
    return next(kind for kind in _Lack if kind in kinds)


_FAULTS = {
    Why.TOO_LARGE: (Fault.OURS, "The file is larger than our reader can take."),
    Why.REMOVED: (
        Fault.OURS,
        "The file marks removed or new passages. Our reader could not show those when it came.",
    ),
    Why.UNREADABLE: (Fault.OURS, "The portal sent the file, and our reader cannot read it."),
    Why.NOT_DELIVERED: (Fault.PORTAL, "It did not send the file."),
    Why.NOT_LISTED: (Fault.PORTAL, "It listed the document once, and not since."),
    Why.UNKNOWN: (Fault.UNCLEAR, "We could not collect it. The cause is not recorded."),
}


def _cause(documents: Iterable[MissingDocument]) -> Why:
    """Why a law is missing. Of more than one reason, what is true of all of them."""
    reasons = {document.why for document in documents}
    if len(reasons) == 1:
        return reasons.pop()
    return Why.UNREADABLE if all(why.refused for why in reasons) else Why.UNKNOWN


def _because(why: Why, documents: Sequence[MissingDocument]) -> str:
    sizes = {document.size for document in documents}
    if why is Why.TOO_LARGE and len(sizes) <= len({d.language for d in documents}):
        known = [size for size in sizes if size is not None]
        if known and len(known) == len(sizes):
            size, limit = max(known)
            return f"The file is {size / 1e6:.0f} MB. Our reader stops at {limit / 1e6:.0f} MB."
    return _FAULTS[why][1]


def _go_live(note: NoteFact, at: datetime) -> str:
    """Its day, and its hour when one is known: "today, 13:00 CET" or "Sun 3 Jan"."""
    if note.live is None:
        return ""
    hour = ""
    day = note.live
    if isinstance(day, datetime):
        day = day.astimezone(AMSTERDAM)
        hour, day = f", {day:%H:%M %Z}", day.date()
    return f"{'today' if day == at.astimezone(AMSTERDAM).date() else day_name(day)}{hour}"


LATE = timedelta(days=1)
"""So long after its planned go-live a repair needs nobody. After that the owner has to ask."""


def _with_note(problem: Problem, note: NoteFact, at: datetime, then: str = "") -> Problem:
    """A problem that somebody repairs, so the owner does nothing, unless it is late."""
    now = f"{note.what} {then}".strip()
    repair, you = f"{note.who} works on the repair.", ""
    when, due = _go_live(note, at), note.due
    if due is None:
        repair = f"{repair} No go-live is planned yet."
    elif at < due:
        repair = f"{repair} Go-live planned: {when}."
    else:
        repair = f"{repair} The go-live was planned for {when}, and the problem is still there."
        if at >= due + LATE:
            you = "Ask why it is not solved yet."
    return replace(problem.advised(Advice(now, you)), other="", repair=repair)


def _daily_note(problem: Problem, facts: Facts) -> Problem:
    """With the note about its source's daily run or copy. Not when only the owner can act."""
    if problem.resolved or not problem.daily or problem.waits:
        return problem
    for note in facts.notes:
        if (note.source, note.about) == (problem.source, DAILY) and note.said >= problem.began:
            return _with_note(problem, note, facts.at)
    return problem


def _note_about(documents: Sequence[MissingDocument], facts: Facts) -> NoteFact | None:
    """The note about a law, or about the one document of it that is missing; else the one about
    their cause."""

    def about_it(note: NoteFact, document: MissingDocument) -> bool:
        # One that was said before the failure is about an earlier one.
        return note.about in (document.law, document.document) and note.said >= document.since

    def about_cause(note: NoteFact, document: MissingDocument) -> bool:
        # What fails after the repair went live is not solved by it.
        before = note.due is None or document.since < note.due
        return CAUSES.get(note.about) is document.why and before

    for fits in (about_it, about_cause):
        for note in facts.notes:
            if all(
                note.source == document.source and document.arrived is None and fits(note, document)
                for document in documents
            ):
                return note
    return None


def _asked(documents: Iterable[MissingDocument]) -> bool:
    """Whether the next daily run is sure to ask for all of these. That is known only for one that
    we do not have (`_Next` in `collect`): a look-back leaves the others alone."""
    return all(document.asked and not document.held for document in documents)


def _what_now(why: Why, lines: Sequence[Sequence[MissingDocument]]) -> Advice:
    """What happens with documents that are missing for one reason. Of each law it is a list."""
    one = len(lines) == 1
    if why is Why.REMOVED:  # repaired (W87): no run refuses a file for this any more
        come = "The document comes in when we collect it again."
        if not one:
            come = "The documents come in when we collect them again."
        return Advice(f"Our reader can show them now. {come}")
    if why.refused:
        now = "Nothing by itself. No repair is planned yet."
        return Advice(now, "Decide whether we repair our reader for this.")
    them = "it" if one else "them"
    if all(_asked(documents) for documents in lines):
        return Advice(f"The next daily run asks for {them} again.")
    if why is Why.UNKNOWN:
        now = f"It is not certain that a next run asks for {them} again."
        return Advice(now, "Decide whether somebody looks for the cause.")
    if any(document.held for documents in lines for document in documents):
        return Advice(f"We ask for {them} again when the portal lists {them} again.")
    come = "It comes" if one else "They come"
    return Advice(f"{come} in when the portal lists {them} again.")


def _documents(facts: Facts, names: dict[str, str]) -> list[Problem]:
    """The missing documents of a source are one problem for each reason, as each reason has its own
    answers. Those of which we have an older version are another, those that we have and could not
    get again a third, and those that came apart from these. In it each law is one line, whatever
    number of versions and languages of it are missing."""
    laws: defaultdict[tuple[str, bool, str], list[MissingDocument]] = defaultdict(list)
    for document in sorted(facts.missing, key=lambda document: document.since, reverse=True):
        if document.arrived is None or document.arrived > facts.since:
            law = document.law or document.document
            laws[document.source, document.arrived is None, law].append(document)
    groups: defaultdict[tuple[str, bool, _Lack, Why, bool, object], list[list[MissingDocument]]] = (
        defaultdict(list)
    )
    for (source, gone, _), documents in laws.items():
        note = _note_about(documents, facts)
        said = None if note is None else (note.who, note.what, note.live)
        kind = _lack(documents), _cause(documents), _asked(documents), said
        groups[source, gone, *kind].append(documents)
    found: list[Problem] = []
    for (source, gone, lack, why, _, _), lines in groups.items():
        every = [document for documents in lines for document in documents]
        rest = f"And {len(lines) - LAWS:,} more." if len(lines) > LAWS else ""
        arrivals = [document.arrived for document in every if document.arrived]
        failed = max(document.failed or document.since for document in every)
        problem = Problem(
            name=names[source],
            what=lack.words(len(lines), over=not gone),
            began=min(document.since for document in every),
            ended=None if gone else max(arrivals),
            about=tuple(_law(documents) for documents in lines[:LAWS]),
            more=rest,
            fault=_FAULTS[why][0],
            because=_because(why, lines[0]) if len(lines) == 1 else _FAULTS[why][1],
            solved="It came in." if len(lines) == 1 else "They came in.",
            source=source,
            daily=False,
            says={"published without documents": failed},
        )
        if gone:
            then = f"Then the {'document comes' if len(lines) == 1 else 'documents come'} in."
            note = _note_about(lines[0], facts)
            problem = (
                problem.advised(_what_now(why, lines))
                if note is None
                else _with_note(problem, note, facts.at, then)
            )
        found.append(problem)
    return found


_LANGUAGES = {"nl": "Dutch", "en": "English", "de": "German", "fr": "French"}


def _day(day: date) -> str:
    return f"{day.day} {day:%B %Y}"


def _law(documents: list[MissingDocument]) -> About:
    """One law, and everything that we miss of it or got of it. Each sentence must be true for all
    of these documents. Where it is not, or the tables cannot tell, there is none."""
    first = documents[0]
    called = first.named or named(first.source, first.law or first.document)
    which, several = _which(documents)
    held = all(document.held for document in documents)
    if first.arrived is not None:
        if not held:
            return About(called, f"we have {which or 'it'} now.")
        again = "read" if all(document.why.refused for document in documents) else "downloaded"
        comma = "," if several else ""
        text = f"{which}{comma} {'were' if several else 'was'} {again} again."
        return About(called, text.strip())
    if held:
        return About(called, f"{which} may have changed.".strip())
    said = [f"{which}." if which else ""]
    if not any(document.held for document in documents):
        said.append(_what_we_have(documents))
    return About(called, " ".join(sentence for sentence in said if sentence))


def _what_we_have(documents: list[MissingDocument]) -> str:
    """Up to when we have a law, when that is the same day in each language that we have, and those
    are all that are missing."""
    have = dict(documents[0].have)
    wanted = {document.language for document in documents if document.language}
    starts = set(have.values())
    if len(starts) != 1 or not wanted <= have.keys():
        return ""
    (start,) = starts
    missing = [document.version for document in documents if document.version]
    # Of a second text of one day it would say that we have what is missing.
    if start == max(missing, default=None):
        return ""
    return f"The newest version that we have is of {_day(start)}."


def _which(documents: list[MissingDocument]) -> tuple[str, bool]:
    """Which versions of a law, in which languages, and whether they are more than one. Empty when
    the day of one is not known."""
    days = [document.version for document in documents if document.version is not None]
    if len(days) < len(documents):
        return "", False
    dates = sorted(set(days))
    languages = sorted({document.language for document in documents if document.language})
    spoken = f" in {len(languages)} languages" if len(languages) > 1 else ""
    if len(languages) == 1 and documents[0].source not in DUTCH_ONLY:
        spoken = f" in {_LANGUAGES.get(languages[0], languages[0])}"
    # Two texts can start on one day.
    twice = len({(document.version, document.language) for document in documents}) < len(documents)
    if len(dates) > 1 or twice:
        number = "some" if twice else f"{len(dates):,}"
        return f"{number} versions{spoken}, the newest of {_day(dates[-1])}", True
    return f"the version of {_day(dates[0])}{spoken}", False


@dataclass(frozen=True, slots=True)
class _Rule:
    """What an alert means for the owner while it fires."""

    what: str
    fault: Fault
    because: str
    now: str
    you: str = ""
    """Empty when the owner has nothing to do."""
    command: str | tuple[str, ...] = ""
    """A link or a whole command, or the words after `lawc`."""


GUIDE = (
    "https://github.com/johnmathews/law-collector/blob/main/docs/health.md"
    "#8-grafana-dashboard-and-alert-rules"
)
"""What to do about each alert, for those that no command answers."""
PULLS = "https://github.com/johnmathews/law-collector/pulls"
_HOW = "https://github.com/johnmathews/law-collector/blob/main/docs/operations.md"
FIRST_BATCH_HOW = f"{_HOW}#25-the-first-batch-of-a-new-source"
_NOW = ("run", "{source}", "--defer")
_RATES = ("rates",)
_TEXTS = ("check-texts", "{source}", "--open")
_UNKNOWN_NAMES = ("check-texts", "{source}", "--unknown")

_AGAIN = "The next daily run tries again, but it can fail in the same way."


_STAYS = "Nothing by itself."


RULES = {
    "source stale": _Rule(
        "nothing published for 36 hours",
        Fault.UNCLEAR,
        "This alert does not know the cause.",
        _AGAIN,
        "Find out why, or try again now:",
        _NOW,
    ),
    "source blocked": _Rule(
        "the portal refuses access",
        Fault.PORTAL,
        "It refuses our requests.",
        _SHUT,
        _OPEN_IT,
        _RATES,
    ),
    "portal closed": _Rule(
        "the portal is closed",
        Fault.PORTAL,
        "It refused our requests, so we stopped asking.",
        _SHUT,
        _OPEN_IT,
        _RATES,
    ),
    "portal asked for a long pause": _Rule(
        "the portal asked for a long pause",
        Fault.PORTAL,
        "It asked us to wait.",
        "Runs that need it go on after the pause.",
    ),
    "trial of a rate finished": _Rule(
        "the trial of a faster pace ended",
        Fault.NOBODY,
        "The trial came to its end.",
        _WAITS,
        "Decide about the next step. This shows how the trial went:",
        _RATES,
    ),
    "portal key ends soon": _Rule(
        "our key for the portal ends soon",
        Fault.NOBODY,
        "A key is valid for some time only. Without a new one the portal refuses us.",
        _STAYS,
        "Ask the portal for a new key, and put it in the worker's settings. How:",
        f"{_HOW}#23-a-portals-key",
    ),
    "daily copy missed": _Rule(
        "no complete copy for more than a day",
        Fault.UNCLEAR,
        "This alert does not know the cause.",
        f"{_AGAIN} What the portal changes until a copy is complete is lost.",
        "Make today's copy now:",
        _NOW,
    ),
    "portals not read": _Rule(
        "the worker does not say which portals are closed",
        Fault.OURS,
        "Our worker has to say it.",
        _STAYS,
        "Check whether the worker is running. Its log says more:",
        f"{COMPOSE} logs --tail 100 worker",
    ),
    "run quarantined": _Rule(
        "run rejected",
        Fault.UNCLEAR,
        "This alert does not know which check failed.",
        _AGAIN,
        "Find out what went wrong, or try again now:",
        _NOW,
    ),
    "run held for review": _Rule(
        "run held for review",
        Fault.NOBODY,
        "One of our checks stopped it, so that a person looks at it first.",
        _WAITS,
        "Look for the run on the dashboard, as this email did not find it:",
        GUIDE,
    ),
    "known documents missing": _Rule(
        "the portal's list was not complete",
        Fault.PORTAL,
        "Its list left out documents that we know.",
        "The next runs read the same days again.",
    ),
    "nothing found for three weekdays": _Rule(
        "nothing found for three weekdays",
        Fault.UNCLEAR,
        "The portal has nothing new, or it changed the way that it works.",
        "The next daily run looks again.",
        "Check whether the portal still works as it did. This shows what it lists for yesterday:",
        ("discover", "{source}", "--date", "{yesterday}"),
    ),
    "start stands still": _Rule(
        "no complete run for 14 days",
        Fault.UNCLEAR,
        "Every run since then was held, rejected or not complete.",
        _AGAIN,
        "Find out why. Where to look:",
        GUIDE,
    ),
    "moved on without documents": _Rule(
        "went on without some documents",
        Fault.UNCLEAR,
        "The portal took them away, or we missed them.",
        "Nothing by itself: no run asks for them again.",
        "Check whether the portal still has them. Where their names are:",
        GUIDE,
    ),
    "published without documents": _Rule(
        "published without some documents",
        Fault.UNCLEAR,
        "This alert does not know the cause.",
        "The dashboard names the run.",
    ),
    "web page in place of a document": _Rule(
        "the portal sent web pages in place of documents",
        Fault.PORTAL,
        "It sent a page for people, such as a notice or a login.",
        "The next daily run asks again. A notice of maintenance passes by itself.",
        "Look at the page that it sent. Where its address is:",
        GUIDE,
    ),
    "text differs from its file": _Rule(
        "a published text does not say the same as the source's file",
        Fault.OURS,
        "We made the text from that file.",
        _STAYS,
        "Look at what differs. This names each text and shows it:",
        _TEXTS,
    ),
    "texts could not be compared": _Rule(
        "texts are published that could not be compared with the source's files",
        Fault.OURS,
        "The comparison is a check of our own.",
        _STAYS,
        "Look at why. This names each text and says it:",
        _TEXTS,
    ),
    "unknown names in the files": _Rule(
        "the source's files have marks that we do not know",
        Fault.OURS,
        "Our reader does not know these marks yet.",
        _STAYS,
        "Decide what they mean. This names each mark and the first document that has it:",
        _UNKNOWN_NAMES,
    ),
    "incident unhealed": _Rule(
        "the repair agent could not repair it",
        Fault.UNCLEAR,
        "The repair agent did not find a repair that works.",
        "Nothing by itself. Nobody else works on it yet.",
        "Decide who repairs it. What the agent tried:",
        _SESSIONS,
    ),
    "agent budget exhausted": _Rule(
        "the repair agent's money for this month is spent",
        Fault.NOBODY,
        "It has a limit for each month.",
        "It starts again next month.",
        "Decide whether it gets more now. How:",
        GUIDE,
    ),
    "fix proposed": _Rule(
        "a repair waits for your review",
        Fault.UNCLEAR,
        "The pull request says what was wrong.",
        _WAITS,
        "Review its pull request:",
        PULLS,
    ),
    "incident partly healed": _Rule(
        "half a repair is ready",
        Fault.UNCLEAR,
        "The pull request says what was wrong.",
        _WAITS,
        "Look at its pull request:",
        PULLS,
    ),
    "repair session lost": _Rule(
        "a repair was cut off",
        Fault.OURS,
        "The repair agent works on our server.",
        _STAYS,
        "Check whether the worker is running. This shows the agent's last sessions:",
        _SESSIONS,
    ),
    "repair agent at half of its month's money": _Rule(
        "the repair agent spent half of its month's money",
        Fault.NOBODY,
        "It has a limit for each month.",
        "It goes on until the limit.",
    ),
    "daily email not sent": _Rule(
        "a daily email was not sent",
        Fault.UNCLEAR,
        "Our worker or the mail service failed.",
        "The next email tells what this one would have told.",
        "Find out why. The worker's log says it:",
        f"{COMPOSE} logs --since 26h worker",
    ),
}
"""What the alerts of deploy/grafana/alerts/ are called here. A test compares the two."""

_NAS_GONE = f"{_HOW}#103-when-the-share-is-gone"


SERVER_RULES = {
    "Garage blocks unreachable": _Rule(
        "the stored files cannot be reached",
        Fault.SERVER,
        "The files are on the NAS.",
        "Nothing can be collected until the NAS is back.",
        "Bring the NAS back. How:",
        _NAS_GONE,
    ),
    "TrueNAS share not served": _Rule(
        "the NAS does not share its folder",
        Fault.SERVER,
        "The files are in that folder.",
        "Nothing can be collected until it is shared again.",
        "Share the folder again. How:",
        _NAS_GONE,
    ),
    "Scrape target down": _Rule(
        "no answer from the {role}",
        Fault.SERVER,
        "A part of Constanto does not answer there.",
        _STAYS,
        "Check whether it is running. On the server:",
        f"{COMPOSE} ps --all",
    ),
    "Disk Utilization (VM/host)": _Rule(
        "a disk is almost full",
        Fault.SERVER,
        "Its disk is almost full.",
        _STAYS,
        "Make room. What can go:",
        f"{_HOW}#108-housekeeping-reclaiming-disk",
    ),
}
"""The home server's own rules that can be about law-collector. It has more: one that is not here
has the name that it has in Grafana."""
_ROLES = {"api": "website and the API", "worker": "worker"}


def _about(alert: AlertFact, rule: str, sources: Iterable[SourceInfo], problem: Problem) -> bool:
    """Whether `problem` tells what this alert is about.

    An alert that fires now never disappears behind a line that says Resolved, nor behind one about
    something else. When it is not certain, the alert has a line of its own."""
    portal = _portal_of(alert)
    if alert.ended is None:
        if problem.resolved:
            return False
        if rule == "portal closed":
            return portal in problem.hosts
        if rule == "source stale" and not (
            (problem.needs or problem.repair) and problem.says.get(rule) == _ALWAYS
        ):
            # It is for the owner or has a note, and since its run nothing was published.
            return False
    of_portal = {source.key for source in sources if portal in source.hosts}
    if problem.source is None or problem.source not in {alert.labels.get("source"), *of_portal}:
        return False
    if rule == "portal closed":  # and open again since
        return problem.verdict is RunVerdict.BLOCKED and _during(alert, problem)
    if (until := problem.says.get(rule)) is None:
        return False
    if (alert.ended is None or rule == "source stale") and alert.began > until + SLACK:
        return False
    return alert.ended is None or _during(alert, problem)


def _during(alert: AlertFact, problem: Problem) -> bool:
    """Whether the two are of about the same time."""
    starts = problem.ended is None or alert.began <= problem.ended + SLACK
    return starts and (alert.ended is None or problem.began <= alert.ended + SLACK)


def _portal_of(alert: AlertFact) -> str | None:
    portal = alert.labels.get("portal") or alert.labels.get("exported_host")
    return None if portal is None else portal.lower()


def _alert(alert: AlertFact, facts: Facts, problems: Iterable[Problem]) -> Problem | None:
    """An alert as a problem of its own, or None when the email has it already."""
    names = {source.key: source.name for source in facts.sources}
    rule = alert.rule.removeprefix("law-collector:").strip()
    if any(_about(alert, rule, facts.sources, problem) for problem in problems):
        return None
    portal = _portal_of(alert)
    source = alert.labels.get("source") or _of_portal(portal, facts.sources)
    known = RULES.get(rule) or SERVER_RULES.get(rule)
    role = alert.labels.get("role") or alert.labels.get("job") or "server"
    what = known.what.format(role=_ROLES.get(role, role)) if known else f"alert “{rule}”"
    if alert.times > 1:
        what = f"{what} ({alert.times} times)"
    problem = Problem(
        name=names.get(source or "", source or SERVER),
        what=what,
        began=alert.began,
        ended=alert.ended,
        wrong=(f"{what[:1].upper()}{what[1:]}.",),
        fault=known.fault if known else Fault.UNCLEAR,
        because=known.because if known else "This email does not know the alert.",
        solved="The alert stopped.",
        source=source,
        daily=False,
    )
    if problem.resolved:
        return problem
    if known is None:
        return problem.advised(Advice(ALONE, _UNKNOWN))
    if (shut := _closed_newest(source, rule, facts)) is not None:
        # The alert reads the source's newest judged run, and knows nothing of closing one.
        problem = replace(
            problem,
            what="alert about a run that you closed",
            wrong=(f"You closed run {shut}, and its alert still fires.",),
            fault=Fault.NOBODY,
            because="The alert cannot see that a run was closed.",
        )
        return problem.advised(Advice("The alert stops when a later run is judged."))
    command = known.command
    if isinstance(command, tuple):
        if portal and command == _RATES:
            command = ("rates", "show", portal)
        yesterday = day_before(facts.at).date().isoformat()
        filled = {"source": source or "SOURCE", "yesterday": yesterday}
        command = lawc(*(word.format_map(filled) for word in command))
    return problem.advised(Advice(known.now, known.you, command))


def _closed_newest(source: str | None, rule: str, facts: Facts) -> int | None:
    """The source's newest judged run, when this alert is about its verdict and a person closed
    it."""
    judged = [run for run in facts.runs if run.source == source and run.verdict is not None]
    newest = max(judged, key=lambda run: run.id, default=None)
    if newest is None or newest.verdict is None or newest.closed is None:
        return None
    return newest.id if _VERDICT_ALERTS.get(newest.verdict) == rule else None


_UNKNOWN = "Open Grafana, then Alerting, and look for it by this name."


def _of_portal(portal: str | None, sources: Iterable[SourceInfo]) -> str | None:
    if portal is None:
        return None
    return next((source.key for source in sources if portal in source.hosts), None)


def _portal(portal: ClosedPortal, facts: Facts, names: dict[str, str]) -> Problem:
    source = _of_portal(portal.host, facts.sources)
    return Problem(
        name=names.get(source or "", portal.host),
        what="the portal is closed",
        began=portal.since,
        wrong=("Nothing is collected from this portal now.",),
        fault=Fault.PORTAL,
        because="It refused our requests, so we stopped asking.",
        source=source,
        verdict=RunVerdict.BLOCKED,
        hosts=frozenset({portal.host}),
    ).advised(Advice(_SHUT, _OPEN_IT, lawc("rates", "show", portal.host), waits=True))


def _not_read(at: datetime) -> Problem:
    return Problem(
        name=SERVER,
        what="the missing documents could not be read",
        began=at,
        wrong=("This email does not say which documents are missing.",),
        fault=Fault.OURS,
        because="Our database gave an error.",
        daily=False,
    ).advised(
        Advice(
            "The next email tries again.",
            "Find out why. The worker's log says it:",
            f"{COMPOSE} logs --since 26h worker",
        )
    )


def problems(facts: Facts) -> list[Problem]:
    """Every problem of the period, and every older one that is still open, each once: first what
    needs the owner, then what is not resolved, then the rest, each part with the newest first."""
    names = {source.key: source.name for source in facts.sources}
    found = _together(_incidents(facts, _runs(facts, names)), facts)
    # A backfill that is going on does not do the work of a daily run.
    daily = {going.source for going in facts.going_on if going.kind is not RunKind.BACKFILL}
    found += _copies(facts, names)
    copying = {source.key for source in facts.sources if source.copies}
    found += [
        _missed(missed, names, going=missed.source in daily, copies=missed.source in copying)
        for missed in facts.missed
        if missed.source in names
    ]
    found += _documents(facts, names)
    if not facts.missing_known:
        found.append(_not_read(facts.at))
    for closed in facts.closed:
        named = any(closed.host in p.hosts for p in found if not p.resolved)
        if not named and _of_portal(closed.host, facts.sources) is not None:
            found.append(_portal(closed, facts, names))
    found = [_daily_note(problem, facts) for problem in found]
    # Only what is in this email can tell what an alert was about.
    found = [p for p in found if p.ended is None or (p.known or p.ended) > facts.since]
    about = [alert for fact in facts.alerts.found if (alert := _alert(fact, facts, found))]
    recent = found + [p for p in about if p.ended is None or p.ended > facts.since]
    recent.sort(key=lambda p: p.began, reverse=True)
    return sorted(recent, key=lambda p: (not p.needs, p.resolved))
