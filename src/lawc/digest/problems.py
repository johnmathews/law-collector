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
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta

from lawc.db.models import RunKind, RunStatus, RunVerdict
from lawc.db.models.healer import IncidentState
from lawc.digest.commands import COMPOSE, backfill, correct, lawc
from lawc.digest.facts import (
    AMSTERDAM,
    SOME,
    AlertFact,
    ClosedPortal,
    Facts,
    IncidentFact,
    MissedRun,
    MissingDocument,
    RunFact,
    SourceInfo,
    day_before,
    day_name,
)
from lawc.health.causes import (
    APPLY,
    CORRECTION,
    PROVIDER_ERROR,
    PUBLISH_DIED,
    TOO_MANY_CHANGES,
    cause,
)
from lawc.health.checks import Check

SERVER = "Server"
SLACK = timedelta(minutes=30)
"""An alert fires, and ends, some minutes after what it is about."""
NAMED = 3
"""So many missing documents are named; the others are counted."""
MAX_ID = 80
_ALWAYS = datetime(9000, 1, 1, tzinfo=UTC)
_NEVER = datetime(1000, 1, 1, tzinfo=UTC)

_NUMBERS = re.compile(r"(?:health checks failed: )?(\d+) of (\d+) ")


@dataclass(frozen=True, slots=True)
class Problem:
    """One thing that went wrong."""

    name: str
    """What it is about: a source's name, or `SERVER`."""
    what: str
    began: datetime
    ended: datetime | None = None
    needs: bool = False
    """The owner has to do something. Never when it is resolved."""
    text: str = ""
    command: str = ""
    """What to type or to open. Of some commands each is a line."""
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

    @property
    def resolved(self) -> bool:
        return self.ended is not None


def _family(run: RunFact) -> str:
    """Runs that do each other's work."""
    if run.corrects:
        return "correction"
    return "backfill" if run.kind is RunKind.BACKFILL else "daily"


def _called(run: RunFact) -> str:
    match _family(run):
        case "correction":
            return "correction of published documents"
        case "backfill":
            return "one-time collection"
    return "daily run" if run.kind is RunKind.SCHEDULED else "run started by hand"


@dataclass(frozen=True, slots=True)
class _History:
    """When the work of each run was done, read once from the last run to the first: a year has
    thousands of runs, and looking through all of them for each one takes seconds."""

    by_id: dict[int, RunFact]
    live: dict[int, datetime | None]
    """When a run's documents went live: its own, or those of the run that read its files again."""
    followed: dict[int, datetime | None]
    """When a later run of the same family was published. Reading a run again does that run's work
    only, so it counts through that run."""
    answered: dict[int, datetime | None]
    """When a later run that asked the portal was published. One that reads stored files, or that
    corrects published documents, asks nothing."""

    @classmethod
    def of(cls, runs: Iterable[RunFact]) -> "_History":
        found = cls({}, {}, {}, {})
        again: defaultdict[int, list[datetime]] = defaultdict(list)
        family: dict[tuple[str, str], datetime] = {}
        portal: dict[str, datetime] = {}
        for run in sorted(runs, key=lambda run: run.id, reverse=True):
            kind = (run.source, _family(run))
            found.by_id[run.id] = run
            found.followed[run.id] = family.get(kind)
            found.answered[run.id] = portal.get(run.source)
            live = run.published or min(again[run.id], default=None)
            found.live[run.id] = live
            if live is None:
                continue
            if run.rereads is not None:
                again[run.rereads].append(live)
                continue
            family[kind] = min(live, family.get(kind, live))
            if not run.corrects:
                portal[run.source] = min(live, portal.get(run.source, live))
        return found

    def settled(self, run: RunFact) -> datetime | None:
        """When `run` stopped being a problem, or None."""
        if run.published is not None:
            return run.published
        if run.verdict is RunVerdict.BLOCKED and _family(run) == "daily":
            return self.answered[run.id]
        if run.verdict is not RunVerdict.BLOCKED and (live := self.live[run.id]) is not None:
            return live
        if run.verdict is RunVerdict.HELD:
            return self.live.get(run.overtaken_by) if run.overtaken_by is not None else None
        if _family(run) == "backfill":
            redone = (self.live.get(number) for number in run.redone_by)
            return min((moment for moment in redone if moment), default=None)
        return self.followed[run.id]


def _share(reason: str | None, sentence: str) -> str:
    """`sentence` with the two numbers that the reason starts with; empty without them."""
    found = _NUMBERS.match(reason or "")
    if found is None:
        return ""
    some, whole = (f"{int(number):,}" for number in found.groups())
    return sentence.format(some=some, whole=whole)


def _story(run: RunFact) -> tuple[str, str]:
    """What went wrong with a run, and one sentence about it."""
    called = _called(run)
    if run.verdict is None:
        return (
            f"{called} stopped halfway",
            "It was cut off before it was done, for example by a restart.",
        )
    why = cause(run.verdict, run.reason, corrects=run.corrects)
    match why:
        case Check.BLOCKED:
            return "the portal refuses access", ""
        case Check.UNVERIFIED:
            text = "{some} of {whole} documents did not match the size and checksum that the "
            text += "portal states."
            return f"{called} held for review", _share(run.reason, text)
        case _ if why in (CORRECTION, TOO_MANY_CHANGES):
            text = "It changes {some} of {whole} published documents."
            return f"{called} held for review", _share(run.reason, text)
        case _ if run.verdict is RunVerdict.HELD:
            return f"{called} held for review", ""
        case Check.FETCH_FAILURES:
            text = "{some} of {whole} documents could not be downloaded."
            return f"{called} rejected", _share(run.reason, text)
        case Check.PARSE_FAILURES:
            text = "{some} of {whole} documents could not be read."
            return f"{called} rejected", _share(run.reason, text)
        case Check.SCHEMA_DRIFT:
            text = "The portal used a new version of its file format, which we could not read yet."
            return f"{called} rejected", text
        case Check.NULL_RATE:
            return f"{called} rejected", "A field that every document has was often empty."
        case Check.VOLUME:
            return f"{called} rejected", "It found too few documents."
        case Check.COMPLETION if run.unreachable:
            return f"{called} failed", "The portal gave an error or did not answer."
        case Check.COMPLETION:
            return f"{called} failed", "It stopped on an error before its list was complete."
        case _ if why in (APPLY, PROVIDER_ERROR, PUBLISH_DIED):
            return f"{called} not published", "Publishing it failed on an error of our own."
        case _:
            return f"{called} rejected", "Its health checks failed."


def _closed(run: RunFact, facts: Facts, history: _History) -> str | None:
    """The portal that refused `run` and is still closed, or None. For a day long ago nobody
    knows which portals were closed: then it was, unless a later run got through."""
    hosts = next((s.hosts for s in facts.sources if s.key == run.source), ())
    if closed := [portal.host for portal in facts.closed if portal.host in hosts]:
        return closed[0]
    if facts.closed_known or history.answered[run.id] is not None:
        return None
    return (hosts or ("HOST",))[0]


def _advice(run: RunFact, facts: Facts, host: str | None) -> tuple[bool, str, str]:
    """For a run that is not resolved: whether it needs the owner, what to do, and the command.
    `host` is the closed portal that refused it. Only a run that would resolve this one is waited
    for: nothing tells which work a backfill does before it ends."""
    family = _family(run)
    going = {g.kind is RunKind.BACKFILL for g in facts.going_on if g.source == run.source}
    if run.verdict is RunVerdict.HELD:
        return True, "Look at its changes, then release it:", lawc("release", str(run.id))
    if host is not None:
        return True, _PORTAL, lawc("rates", "show", host)
    if family == "daily" and False in going:
        return False, "Another run is going on now.", ""
    if family == "daily" and run.verdict is RunVerdict.BLOCKED:
        return False, "The portal is open again. The next run shows whether it answers.", ""
    if family == "daily" and run.source not in facts.scheduled:
        return False, "", ""  # somebody tried a source that is not collected daily yet
    if family == "daily":
        again = "The next daily run tries again. To try now:"
        return True, again, lawc("run", run.source, "--defer")
    if run.verdict is None:
        return True, *_unrecorded([run], facts)
    if family == "correction":
        what = "Nothing makes it again by itself. Put the ids of its documents in documents.txt, "
        what += "one a line"
        command = correct(run.source)
    elif not run.again:
        what = f"It is not recorded what run {run.id} had to collect. If you know, put its days in "
        what += "place of DATE"
        command = backfill(run.id, f"{run.source} --from DATE --to DATE")
    elif run.again.endswith(f" {SOME}"):
        what = f"Nothing starts it again by itself. Its works are in the row of run {run.id}, in "
        what += f"stats.works: put them in place of {SOME}"
        command = backfill(run.id, run.again)
    else:
        what = "Nothing starts it again by itself. Start it again"
        command = backfill(run.id, run.again)
    # One run at a time: a second one of the same source is refused.
    if True in going:
        wait = " when the one-time collection that is going on now has ended, unless that one does "
        return True, f"{what}{wait}this work:", command
    if going:
        return True, f"{what} when the run that is going on now has ended:", command
    return True, f"{what}:", command


def _unrecorded(runs: Sequence[RunFact], facts: Facts) -> tuple[str, str]:
    """What to do about backfills of one source that were killed, and the commands. They store
    nothing about their work, so the owner compares them with those that came later."""
    source, numbers = runs[0].source, sorted(run.id for run in runs)
    one = len(numbers) == 1
    said = f"run {numbers[0]}" if one else f"runs {_and([str(number) for number in numbers])}"
    text = f"It is not recorded what {said} had to collect."
    if any(going.source == source for going in facts.going_on):
        # `lawc runs cancel` takes the source's lock.
        them = "this one" if one else "these"
        return (
            f"{text} Another run of this source is going on now. Wait until it ends: before that, "
            f"{them} cannot be closed.",
            "",
        )
    since = [
        (run.documents, run.id, run.published, run.work or "route not recorded")
        for run in facts.runs
        if run.source == source
        and run.id > numbers[0]
        and _family(run) == "backfill"
        and run.rereads is None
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
    return f"{text}{close}:", "\n".join(commands)


def _and(names: Sequence[str]) -> str:
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


_PORTAL = (
    "We stopped asking this portal for documents after it refused. This shows why, and how to "
    "start again:"
)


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
        text="Nothing was published that day. The next daily run tries again.",
        source=run.source,
        runs=frozenset({run.id}),
        says={"source stale": _ALWAYS},
    )


def _runs(facts: Facts, names: dict[str, str]) -> list[Problem]:
    found: list[Problem] = []
    history = _History.of(facts.runs)
    enabled = {source.key for source in facts.sources if source.enabled}
    for run in facts.runs:
        if run.published and not run.released:
            continue
        ended = None if run.status is RunStatus.CANCELLED else history.settled(run)
        if ended is None and run.source not in enabled and run.ended <= facts.since:
            continue  # nobody waits for a source that is switched off
        if run.status is RunStatus.CANCELLED:
            if (cancelled := _cancelled(run, facts, names)) is not None:
                found.append(cancelled)
            continue
        verdict = RunVerdict.HELD if run.released else run.verdict
        what, text = _story(replace(run, verdict=verdict))
        daily = _family(run) == "daily"
        needs, command, host = False, "", None
        if ended is None:
            if run.verdict is RunVerdict.BLOCKED:
                host = _closed(run, facts, history)
                if host is None and not daily:
                    # The portal answers again, and the work is still not done.
                    what = f"{_called(run)} refused by the portal"
            needs, advice, command = _advice(run, facts, host)
            text = f"{text} {advice}".strip()
        elif run.released:
            text = f"{text} You released it.".strip()
        elif run.verdict is RunVerdict.BLOCKED:
            what, text = "the portal refused access", _how(run, history)
        else:
            text = f"{text} {_how(run, history)}".strip()
        says = {_VERDICT_ALERTS[verdict]: run.ended} if verdict in _VERDICT_ALERTS else {}
        if daily:
            says["source stale"] = _ALWAYS
        found.append(
            Problem(
                name=names[run.source],
                what=what,
                began=run.ended,
                ended=ended,
                needs=needs,
                text=text,
                command=command,
                source=run.source,
                runs=frozenset({run.id}),
                verdict=verdict,
                daily=daily or host is not None,
                says=says,
                hosts=frozenset() if host is None else frozenset({host}),
                unrecorded=ended is None and run.verdict is None and not daily,
            )
        )
    return found


def _how(run: RunFact, history: _History) -> str:
    """How a run that was not published itself was resolved."""
    if run.verdict is not RunVerdict.BLOCKED and history.live[run.id] is not None:
        return "Its files were read again and published."
    if _family(run) == "backfill":
        return "A later run did the same work."
    return "A later run was published."


_INCIDENT_ALERTS = {
    "incident unhealed": IncidentState.UNHEALED,
    "fix proposed": IncidentState.FIX_PROPOSED,
    "incident partly healed": IncidentState.PARTLY_HEALED,
}
"""The alerts that an incident's own line tells, while it is in that state. The one about a session
that was lost is not here: the incident still says that the repair agent has it."""


def _with_incident(incident: IncidentFact, runs: list[Problem], facts: Facts) -> Problem:
    """An incident and the runs that it is about, as one problem."""
    story = max(runs, key=lambda problem: max(problem.runs), default=None)
    names = {source.key: source.name for source in facts.sources}
    problem = story or Problem(
        name=names.get(incident.source, incident.source),
        what="the daily collection needs a repair",
        began=incident.opened,
        source=incident.source,
    )
    began = min([problem.began, *(run.began for run in runs)])
    together = frozenset().union(*(run.runs for run in runs))
    says = _merged(runs) | {
        rule: _ALWAYS if incident.closed is None and state is incident.state else _NEVER
        for rule, state in _INCIDENT_ALERTS.items()
    }
    problem = replace(
        problem, began=began, runs=together, verdict=RunVerdict.QUARANTINED, says=says
    )
    if incident.closed is not None:
        ends = [run.ended for run in runs]
        ended = None if None in ends else max([incident.closed, *(e for e in ends if e)])
        if story is None:
            was = next((run for run in facts.runs if run.id == incident.run_id), None)
            why = f"{_story(was)[1]} " if was is not None else ""
            what = "the daily collection needed a repair"
            text = f"{why}It works again: a later run was published."
            problem = replace(problem, what=what, text=text)
        return replace(problem, ended=ended)
    text = "" if story is None else _SENTENCE.match(story.text)[0]  # type: ignore[index]
    needs, advice, command = _repair(incident, facts)
    if not advice and story is not None:
        return replace(problem, ended=None, needs=story.needs)
    if not advice:
        advice = "Its latest run was rejected, and the repair agent is off. To try it again:"
        command = lawc("run", incident.source, "--defer")
    text = f"{text} {advice}".strip()
    return replace(problem, ended=None, needs=needs, text=text, command=command)


def _merged(same: Iterable[Problem]) -> dict[str, datetime]:
    """The alerts of some lines that become one, each with its latest time."""
    says: dict[str, datetime] = {}
    for problem in same:
        for rule, until in problem.says.items():
            says[rule] = max(until, says.get(rule, until))
    return says


_SENTENCE = re.compile(r"[^.]*\.?")


_SESSIONS = lawc("agent", "list")


def _repair(incident: IncidentFact, facts: Facts) -> tuple[bool, str, str]:
    request = incident.pull_request or _SESSIONS
    match incident.state:
        case IncidentState.FIX_PROPOSED:
            return True, "The repair agent proposes a fix. Review its pull request:", request
        case IncidentState.PARTLY_HEALED:
            return True, "The repair agent has half a fix. Look at its pull request:", request
        case IncidentState.UNHEALED:
            text = "The repair agent could not repair it. Its sessions:"
            return True, text, _SESSIONS
        case IncidentState.INVESTIGATING:
            return False, "The repair agent started on it.", ""
        case _ if facts.healer_enabled:
            return False, "The repair agent has not started on it yet.", ""
        case _:
            return True, "", ""


def _incidents(facts: Facts, runs: list[Problem]) -> list[Problem]:
    """The runs, with those of an incident taken together."""
    rest = list(runs)
    found: list[Problem] = []
    for incident in facts.incidents:
        about = [
            problem
            for problem in rest
            if problem.source == incident.source
            and problem.verdict is RunVerdict.QUARANTINED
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
        # Each command that differs must stay: one line has one command.
        alone = (
            () if problem.unrecorded else problem.command,
            problem.runs if problem.verdict is RunVerdict.HELD else (),
        )
        groups[problem.name, problem.what, problem.ended, problem.needs, alone].append(problem)
    found = []
    for same in groups.values():
        newest = max(same, key=lambda problem: problem.began)
        runs = frozenset().union(*(problem.runs for problem in same))
        what = newest.what if len(runs) < 2 else f"{newest.what} ({len(runs)} times)"
        began = min(problem.began for problem in same)
        together = replace(newest, what=what, began=began, runs=runs, says=_merged(same))
        if len(runs) > 1 and newest.unrecorded:
            text, command = _unrecorded([run for run in facts.runs if run.id in runs], facts)
            text = f"They were cut off before they were done. {text}"
            together = replace(together, text=text, command=command)
        found.append(together)
    return found


def _missed(missed: MissedRun, names: dict[str, str]) -> Problem:
    times = "" if missed.times == 1 else f" ({missed.times} times)"
    problem = Problem(
        name=names[missed.source],
        what=f"daily run did not start{times}",
        began=missed.due,
        ended=missed.ended,
        source=missed.source,
        says={"source stale": _ALWAYS},
    )
    if problem.resolved:
        return replace(problem, text="A later run was published.")
    text, command = "Is the worker running? To run it now:", lawc("run", missed.source, "--defer")
    return replace(problem, needs=True, text=text, command=command)


def _documents(facts: Facts, names: dict[str, str]) -> list[Problem]:
    """The missing documents of a source are one problem, those of which we have an older version
    another, and those that came a third."""
    groups: defaultdict[tuple[str, bool, bool], list[MissingDocument]] = defaultdict(list)
    for document in facts.missing:
        if document.arrived is None or document.arrived > facts.since:
            groups[document.source, document.arrived is None, document.older].append(document)
    found: list[Problem] = []
    for (source, gone, older), documents in groups.items():
        count = len(documents)
        some = "1 document" if count == 1 else f"{count:,} documents"
        arrivals = [document.arrived for document in documents if document.arrived]
        failed = max(document.failed or document.since for document in documents)
        found.append(
            Problem(
                name=names[source],
                what=f"{some} not up to date" if older else f"{some} missing",
                began=min(document.since for document in documents),
                ended=None if gone else max(arrivals),
                text=_which(documents, gone=gone, older=older),
                source=source,
                daily=False,
                says={"published without documents": failed},
            )
        )
    return found


def _which(documents: list[MissingDocument], *, gone: bool, older: bool) -> str:
    """The documents by name, the newest first."""
    newest = sorted(documents, key=lambda document: document.since, reverse=True)
    ids = [_short(document.document) for document in newest[:NAMED]]
    if len(newest) > NAMED:
        ids.append(f"{len(newest) - NAMED:,} more")
    said = _and(ids)
    version = "the newest version of " if older else ""
    if not gone:
        return f"We have {version}{said} now."
    verb = "read" if all(document.unread for document in documents) else "collected"
    if older:
        return f"The newest version of {said} could not be {verb}. We still have an older one."
    return f"{said} could not be {verb}. The rest is published."


def _short(document: str) -> str:
    plain = "".join(char if char.isprintable() else " " for char in document)
    return plain if len(plain) <= MAX_ID else f"{plain[: MAX_ID - 1]}…"


@dataclass(frozen=True, slots=True)
class _Rule:
    """What an alert means for the owner while it fires."""

    what: str
    text: str = ""
    needs: bool = True
    command: str | tuple[str, ...] = ""
    """A link or a whole command, or the words after `lawc`."""


GUIDE = (
    "https://github.com/johnmathews/law-collector/blob/main/docs/health.md"
    "#8-grafana-dashboard-and-alert-rules"
)
"""What to do about each alert, for those that no command answers."""
PULLS = "https://github.com/johnmathews/law-collector/pulls"
_NOW = ("run", "{source}", "--defer")
_RATES = ("rates",)

RULES = {
    "source stale": _Rule("nothing published for 36 hours", "To try now:", command=_NOW),
    "source blocked": _Rule("the portal refuses access", _PORTAL, command=_RATES),
    "portal closed": _Rule("the portal is closed", _PORTAL, command=_RATES),
    "portal asked for a long pause": _Rule(
        "the portal asked for a long pause", "Runs that need it wait until then.", needs=False
    ),
    "trial of a rate finished": _Rule(
        "the trial of a faster pace ended",
        "This shows how it went. You decide about the next step:",
        command=_RATES,
    ),
    "portals not read": _Rule(
        "the worker does not say which portals are closed",
        "Is it running? Its log says more:",
        command=f"{COMPOSE} logs --tail 100 worker",
    ),
    "run quarantined": _Rule("run rejected", "To try again now:", command=_NOW),
    "run held for review": _Rule(
        "run held for review",
        "No run that waits was found for this email. The dashboard shows the newest run:",
        command=GUIDE,
    ),
    "known documents missing": _Rule(
        "the portal's list was not complete", "The next runs read the same days again.", needs=False
    ),
    "nothing found for three weekdays": _Rule(
        "nothing found for three weekdays",
        "Does the portal still work as it did? This shows what it lists for yesterday:",
        command=("discover", "{source}", "--date", "{yesterday}"),
    ),
    "start stands still": _Rule(
        "no complete run for 14 days", "Every run since was held, rejected or short:", command=GUIDE
    ),
    "moved on without documents": _Rule(
        "went on without some documents",
        "Does the portal still have them? Where their names are:",
        command=GUIDE,
    ),
    "published without documents": _Rule(
        "published without some documents", "The dashboard names the run.", needs=False
    ),
    "web page in place of a document": _Rule(
        "the portal sent web pages in place of documents",
        "Look at the page that it sent. Where its address is:",
        command=GUIDE,
    ),
    "incident unhealed": _Rule(
        "the repair agent could not repair it",
        "This shows what it tried:",
        command=_SESSIONS,
    ),
    "agent budget exhausted": _Rule(
        "the repair agent's money for this month is spent",
        "It starts again next month. To give it more now:",
        command=GUIDE,
    ),
    "fix proposed": _Rule(
        "a repair waits for your review", "Review its pull request:", command=PULLS
    ),
    "incident partly healed": _Rule(
        "half a repair is ready", "Look at its pull request:", command=PULLS
    ),
    "repair session lost": _Rule(
        "a repair was cut off",
        "Is the worker running? This shows its last sessions:",
        command=_SESSIONS,
    ),
    "repair agent at half of its month's money": _Rule(
        "the repair agent spent half of its month's money", needs=False
    ),
    "daily email not sent": _Rule(
        "a daily email was not sent",
        "The worker's log says why:",
        command=f"{COMPOSE} logs --since 26h worker",
    ),
}
"""What the alerts of deploy/grafana/alerts/ are called here. A test compares the two."""

_HOW = "https://github.com/johnmathews/law-collector/blob/main/docs/operations.md"
SERVER_RULES = {
    "Garage blocks unreachable": _Rule(
        "the stored files cannot be reached",
        "Nothing can be collected until the NAS is back:",
        command=f"{_HOW}#103-when-the-share-is-gone",
    ),
    "TrueNAS share not served": _Rule(
        "the NAS does not share its folder",
        "Nothing can be collected until it does:",
        command=f"{_HOW}#103-when-the-share-is-gone",
    ),
    "Scrape target down": _Rule(
        "no answer from the {role}",
        "Is it running? On the server:",
        command=f"{COMPOSE} ps --all",
    ),
    "Disk Utilization (VM/host)": _Rule(
        "a disk is almost full",
        "What to clear:",
        command=f"{_HOW}#108-housekeeping-reclaiming-disk",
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
        if rule == "source stale" and not problem.needs:
            return False  # nothing is published for days: that is for the owner
    of_portal = {source.key for source in sources if portal in source.hosts}
    if problem.source is None or problem.source not in {alert.labels.get("source"), *of_portal}:
        return False
    if rule == "portal closed":  # and open again since
        return problem.verdict is RunVerdict.BLOCKED and _during(alert, problem)
    if (until := problem.says.get(rule)) is None:
        return False
    if alert.ended is None:
        return alert.began <= until + SLACK
    return _during(alert, problem)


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
        source=source,
        daily=False,
    )
    if problem.resolved:
        return problem
    if known is None:
        return replace(problem, needs=True, text=_UNKNOWN)
    command = known.command
    if isinstance(command, tuple):
        if portal and command == _RATES:
            command = ("rates", "show", portal)
        yesterday = day_before(facts.at).date().isoformat()
        filled = {"source": source or "SOURCE", "yesterday": yesterday}
        command = lawc(*(word.format_map(filled) for word in command))
    return replace(problem, needs=known.needs, text=known.text, command=command)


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
        needs=True,
        text=_PORTAL,
        command=lawc("rates", "show", portal.host),
        source=source,
        verdict=RunVerdict.BLOCKED,
        hosts=frozenset({portal.host}),
    )


def problems(facts: Facts) -> list[Problem]:
    """Every problem of the period, and every older one that is still open, each once: first what
    needs the owner, then what is not resolved, then the rest, each part with the newest first."""
    names = {source.key: source.name for source in facts.sources}
    found = _together(_incidents(facts, _runs(facts, names)), facts)
    found += [_missed(missed, names) for missed in facts.missed if missed.source in names]
    found += _documents(facts, names)
    for closed in facts.closed:
        named = any(closed.host in p.hosts for p in found if not p.resolved)
        if not named and _of_portal(closed.host, facts.sources) is not None:
            found.append(_portal(closed, facts, names))
    about = [alert for fact in facts.alerts.found if (alert := _alert(fact, facts, found))]
    recent = [p for p in found + about if p.ended is None or p.ended > facts.since]
    recent.sort(key=lambda p: p.began, reverse=True)
    return sorted(recent, key=lambda p: (not p.needs, p.resolved))
