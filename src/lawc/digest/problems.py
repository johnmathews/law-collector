"""One list of problems from the facts: each once, and resolved or not (docs/daily-email.md §4).

Resolved means that it works again:

- a run that waits for review: it was released, or a later run published the same days;
- any other run that was not published: its stored files were read again and published, or a later
  run of its kind was. After a portal's refusal any later published run counts, since the portal
  answers again;
- a daily run that never came: a later daily run was published;
- a document that could not be collected: we have it now. Grafana's alert about it ends at the
  next run without a new failure, which says nothing about the document;
- an incident: it is healed;
- any other alert: it stopped firing.

An alert about a run, an incident, a document or a portal that is here already adds nothing.

No text from outside is in a problem, except the id of a document: a run's reason can quote a
document, so only its numbers are used (`lawc.health.causes`).
"""

import re
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta

from lawc.db.models import RunKind, RunVerdict
from lawc.db.models.healer import IncidentState
from lawc.digest.facts import (
    AlertFact,
    ClosedPortal,
    Facts,
    IncidentFact,
    MissedRun,
    MissingDocument,
    RunFact,
    SourceInfo,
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
    source: str | None = None
    runs: frozenset[int] = field(default_factory=frozenset)
    verdict: RunVerdict | None = None
    daily: bool = True
    """False for a backfill, which says nothing about the daily collection."""

    @property
    def resolved(self) -> bool:
        return self.ended is not None


def _family(run: RunFact) -> str:
    """Runs that do each other's work."""
    if run.corrects:
        return "correction"
    return "backfill" if run.kind is RunKind.BACKFILL else "daily"


def _called(run: RunFact) -> str:
    family = _family(run)
    if family != "daily":
        return family
    return "daily run" if run.kind is RunKind.SCHEDULED else "extra run"


def _published(run: RunFact, runs: Sequence[RunFact]) -> datetime | None:
    """When a run's documents went live: its own, or those of the run that read its stored files
    again."""
    if run.published is not None:
        return run.published
    again = [_published(r, runs) for r in runs if r.rereads == run.id and r.id > run.id]
    return min((moment for moment in again if moment), default=None)


def _settled(run: RunFact, runs: Sequence[RunFact]) -> datetime | None:
    """When `run` stopped being a problem, or None."""
    if (published := _published(run, runs)) is not None:
        return published
    later = [r for r in runs if r.source == run.source and r.id > run.id]
    if run.verdict is RunVerdict.HELD:
        later = [r for r in later if r.id == run.overtaken_by]
    elif run.verdict is not RunVerdict.BLOCKED:
        # Reading a run again does that run's work only, so it counts through that run.
        later = [r for r in later if r.rereads is None and _family(r) == _family(run)]
    return min((moment for r in later if (moment := _published(r, runs))), default=None)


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
        return f"{called} stopped halfway", "Its process ended before the run did."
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
            return f"{called} rejected", "Some documents have a form that is not known yet."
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


def _advice(run: RunFact, facts: Facts) -> tuple[bool, str, str]:
    """For a run that is not resolved: whether it needs the owner, what to do, and the command."""
    if run.verdict is RunVerdict.HELD:
        return True, "Look at its changes, then release it:", f"lawc release {run.id}"
    if any(going.source == run.source for going in facts.going_on):
        return False, "Another run is going on now.", ""
    if run.verdict is RunVerdict.BLOCKED:
        hosts = next((s.hosts for s in facts.sources if s.key == run.source), ())
        closed = [portal.host for portal in facts.closed if portal.host in hosts]
        if closed or not facts.closed_known:
            return True, _PORTAL, f"lawc rates show {(closed or list(hosts) or ['HOST'])[0]}"
        return False, "The portal is open again. The next run shows whether it answers.", ""
    if _family(run) == "daily" and run.source not in facts.scheduled:
        return False, "", ""  # somebody tried a source that is not collected daily yet
    if _family(run) == "daily":
        again = "The next daily run tries again. To try now:"
        return True, again, f"lawc run {run.source} --defer"
    return True, "Nothing starts it again by itself.", ""


_PORTAL = (
    "Nothing is asked of the portal until you decide. This shows the page that it sent, and how "
    "to open it again:"
)


def _runs(facts: Facts, names: dict[str, str]) -> list[Problem]:
    found: list[Problem] = []
    enabled = {source.key for source in facts.sources if source.enabled}
    for run in facts.runs:
        if (run.published and not run.released) or run.status == "cancelled":
            continue
        ended = _settled(run, facts.runs)
        what, text = _story(run)
        if run.released and run.verdict is RunVerdict.PUBLISHABLE:
            held = replace(run, verdict=RunVerdict.HELD)
            what, text = _story(held)
        needs, command = False, ""
        if ended is None:
            if run.source not in enabled and run.ended <= facts.since:
                continue  # nobody waits for a source that is switched off
            needs, advice, command = _advice(run, facts)
            text = f"{text} {advice}".strip()
        elif run.released:
            text = f"{text} You released it.".strip()
        elif run.verdict is RunVerdict.BLOCKED:
            what, text = "the portal refused access", "A later run was published."
        else:
            text = f"{text} {_how(run, facts.runs)}".strip()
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
                verdict=RunVerdict.HELD if run.released else run.verdict,
                daily=_family(run) == "daily" or run.verdict is RunVerdict.BLOCKED,
            )
        )
    return found


def _how(run: RunFact, runs: Sequence[RunFact]) -> str:
    """How a run that was not published itself was resolved."""
    if _published(run, runs) is not None:
        return "Its files were read again and published."
    family = _family(run)
    plain = family == "daily" or run.verdict is RunVerdict.HELD
    return f"A later {'run' if plain else family} was published."


def _with_incident(incident: IncidentFact, runs: list[Problem], facts: Facts) -> Problem:
    """An incident and the runs that it is about, as one problem."""
    story = max(runs, key=lambda problem: max(problem.runs), default=None)
    names = {source.key: source.name for source in facts.sources}
    problem = story or Problem(
        name=names.get(incident.source, incident.source),
        what="repair needed",
        began=incident.opened,
        source=incident.source,
    )
    began = min([problem.began, *(run.began for run in runs)])
    together = frozenset().union(*(run.runs for run in runs))
    problem = replace(problem, began=began, runs=together, verdict=RunVerdict.QUARANTINED)
    if incident.closed is not None:
        ends = [run.ended for run in runs]
        ended = None if None in ends else max([incident.closed, *(e for e in ends if e)])
        return replace(problem, ended=ended)
    text = "" if story is None else _SENTENCE.match(story.text)[0]  # type: ignore[index]
    needs, advice, command = _repair(incident, facts)
    if not advice:
        return replace(problem, ended=None, needs=story is None or story.needs)
    text = f"{text} {advice}".strip()
    return replace(problem, ended=None, needs=needs, text=text, command=command)


_SENTENCE = re.compile(r"[^.]*\.?")


def _repair(incident: IncidentFact, facts: Facts) -> tuple[bool, str, str]:
    request = incident.pull_request or "lawc agent list"
    match incident.state:
        case IncidentState.FIX_PROPOSED:
            return True, "The repair agent proposes a fix. Review its pull request:", request
        case IncidentState.PARTLY_HEALED:
            return True, "The repair agent has half a fix. Look at its pull request:", request
        case IncidentState.UNHEALED:
            text = "The repair agent could not repair it. Its sessions:"
            return True, text, "lawc agent list"
        case IncidentState.INVESTIGATING:
            return False, "The repair agent is working on it.", ""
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
        rest = [problem for problem in rest if problem not in about]
        found.append(_with_incident(incident, about, facts))
    return found + rest


def _together(problems: Iterable[Problem]) -> list[Problem]:
    """Runs that failed the same way and ended with the same later run, as one problem."""
    groups: defaultdict[tuple[object, ...], list[Problem]] = defaultdict(list)
    for problem in problems:
        alone = (problem.command, problem.runs) if problem.verdict is RunVerdict.HELD else ()
        groups[problem.name, problem.what, problem.ended, problem.needs, alone].append(problem)
    found = []
    for same in groups.values():
        newest = max(same, key=lambda problem: problem.began)
        runs = frozenset().union(*(problem.runs for problem in same))
        what = newest.what if len(runs) < 2 else f"{newest.what} ({len(runs)} times)"
        began = min(problem.began for problem in same)
        found.append(replace(newest, what=what, began=began, runs=runs))
    return found


def _missed(missed: MissedRun, names: dict[str, str]) -> Problem:
    times = "" if missed.times == 1 else f" ({missed.times} times)"
    problem = Problem(
        name=names[missed.source],
        what=f"daily run did not start{times}",
        began=missed.due,
        ended=missed.ended,
        source=missed.source,
    )
    if problem.resolved:
        return replace(problem, text="A later run was published.")
    text, command = "Is the worker running? To run it now:", f"lawc run {missed.source} --defer"
    return replace(problem, needs=True, text=text, command=command)


def _documents(facts: Facts, names: dict[str, str]) -> list[Problem]:
    """The missing documents of a source are one problem; those that came, another."""
    groups: defaultdict[tuple[str, bool], list[MissingDocument]] = defaultdict(list)
    for document in facts.missing:
        if document.arrived is None or document.arrived > facts.since:
            groups[document.source, document.arrived is None].append(document)
    found: list[Problem] = []
    for (source, gone), documents in groups.items():
        count = len(documents)
        what = "1 document missing" if count == 1 else f"{count:,} documents missing"
        arrivals = [document.arrived for document in documents if document.arrived]
        came = "We have it now." if count == 1 else "We have them now."
        found.append(
            Problem(
                name=names[source],
                what=what,
                began=min(document.since for document in documents),
                ended=None if gone else max(arrivals),
                text=_which(documents, facts) if gone else came,
                source=source,
                daily=False,
            )
        )
    return found


def _which(documents: list[MissingDocument], facts: Facts) -> str:
    """The documents by name on the first day. After that the line alone says enough."""
    new = [document for document in documents if document.since > facts.since]
    if not new:
        return ""
    ids = [_short(document.document) for document in new[:NAMED]]
    if len(new) > NAMED:
        ids.append(f"{len(new) - NAMED:,} more")
    said = ids[0] if len(ids) == 1 else f"{', '.join(ids[:-1])} and {ids[-1]}"
    verb = "read" if all(document.unread for document in new) else "collected"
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
    command: str = ""


RULES = {
    "source stale": _Rule("nothing published for 36 hours", "Look at its latest runs."),
    "source blocked": _Rule("the portal refuses access", _PORTAL, command="lawc rates"),
    "portal closed": _Rule("the portal is closed", _PORTAL, command="lawc rates"),
    "portal asked for a long pause": _Rule(
        "the portal asked for a long pause", "Runs that need it wait until then.", needs=False
    ),
    "trial of a rate finished": _Rule(
        "the trial of a request rate ended",
        "You decide about the next step:",
        command="lawc rates",
    ),
    "portals not read": _Rule(
        "the state of the portals is not known", "Look at Postgres and at the worker's log."
    ),
    "run quarantined": _Rule("run rejected", "Look at its latest run."),
    "run held for review": _Rule("run held for review", "Look at its changes, then release it."),
    "known documents missing": _Rule(
        "the portal's list was not complete", "The next runs read the same days again.", needs=False
    ),
    "nothing found for three weekdays": _Rule(
        "nothing found for three weekdays", "Look whether the portal still works as it did."
    ),
    "start stands still": _Rule(
        "no complete run for 14 days", "Look at its held and rejected runs."
    ),
    "moved on without documents": _Rule(
        "went on without some documents", "Look whether the portal still has them."
    ),
    "published without documents": _Rule(
        "published without some documents", "Its latest run names them.", needs=False
    ),
    "web page in place of a document": _Rule(
        "web pages in place of documents", "Look at the page: its address is in the run's error."
    ),
    "incident unhealed": _Rule(
        "the repair agent could not repair it", "Its sessions:", command="lawc agent list"
    ),
    "agent budget exhausted": _Rule(
        "the repair agent's money is spent", "It starts again next month, or raise its cap."
    ),
    "fix proposed": _Rule("a repair waits for your review", "Review its pull request."),
    "incident partly healed": _Rule("half a repair is ready", "Look at its pull request."),
    "repair session lost": _Rule("a repair session is lost", "Look whether the worker still runs."),
    "repair agent at half of its month's money": _Rule(
        "the repair agent spent half of its month's money", needs=False
    ),
    "daily email not sent": _Rule("a daily email was not sent"),
}
"""What the alerts of deploy/grafana/alerts/ are called here. A test compares the two."""

_RUN_ALERTS = {
    "source blocked": RunVerdict.BLOCKED,
    "run quarantined": RunVerdict.QUARANTINED,
    "run held for review": RunVerdict.HELD,
}
_INCIDENT_ALERTS = {
    "incident unhealed",
    "fix proposed",
    "incident partly healed",
    "repair session lost",
}


def _during(alert: AlertFact, problem: Problem) -> bool:
    """Whether the two are of about the same time."""
    starts = problem.ended is None or alert.began <= problem.ended + SLACK
    return starts and (alert.ended is None or problem.began <= alert.ended + SLACK)


def _known_already(
    rule: str, alert: AlertFact, source: str | None, facts: Facts, problems: Iterable[Problem]
) -> bool:
    """Whether a problem in the email is what this alert is about."""
    about = [p for p in problems if p.source is not None and p.source == source]
    if (verdict := _RUN_ALERTS.get(rule)) is not None:
        return any(p.verdict is verdict and _during(alert, p) for p in about)
    if rule in _INCIDENT_ALERTS:
        return any(incident.source == source for incident in facts.incidents)
    match rule:
        case "source stale":
            return any(p.daily and _during(alert, p) for p in about)
        case "portal closed":
            return any(p.verdict is RunVerdict.BLOCKED and _during(alert, p) for p in about)
        case "published without documents":
            return any(document.source == source for document in facts.missing)
    return False


def _alert(alert: AlertFact, facts: Facts, problems: Iterable[Problem]) -> Problem | None:
    """An alert as a problem of its own, or None when the email has it already."""
    names = {source.key: source.name for source in facts.sources}
    rule = alert.rule.removeprefix("law-collector:").strip()
    portal = alert.labels.get("portal") or alert.labels.get("exported_host")
    source = alert.labels.get("source") or _of_portal(portal, facts.sources)
    if _known_already(rule, alert, source, facts, problems):
        return None
    known = RULES.get(rule)
    what = known.what if known else rule
    if not known and (role := alert.labels.get("role")):
        what = f"{what} ({role})"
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
        return replace(problem, needs=True, text="Its alert still fires. Look at it in Grafana.")
    command = known.command
    if portal and command == "lawc rates":
        command = f"lawc rates show {portal}"
    return replace(problem, needs=known.needs, text=known.text, command=command)


def _of_portal(portal: str | None, sources: Iterable[SourceInfo]) -> str | None:
    if portal is None:
        return None
    return next((source.key for source in sources if portal.lower() in source.hosts), None)


def _portal(portal: ClosedPortal, facts: Facts, names: dict[str, str]) -> Problem:
    source = _of_portal(portal.host, facts.sources)
    return Problem(
        name=names.get(source or "", portal.host),
        what="the portal is closed",
        began=portal.since,
        needs=True,
        text=_PORTAL,
        command=f"lawc rates show {portal.host}",
        source=source,
        verdict=RunVerdict.BLOCKED,
    )


def problems(facts: Facts) -> list[Problem]:
    """Every problem of the period, and every older one that is still open, each once: first what
    needs the owner, then what is not resolved, then the rest, each part with the newest first."""
    names = {source.key: source.name for source in facts.sources}
    found = _together(_incidents(facts, _runs(facts, names)))
    found += [_missed(missed, names) for missed in facts.missed if missed.source in names]
    found += _documents(facts, names)
    for closed in facts.closed:
        source = _of_portal(closed.host, facts.sources)
        refused = (p for p in found if p.verdict is RunVerdict.BLOCKED and not p.resolved)
        if source is not None and not any(p.source == source for p in refused):
            found.append(_portal(closed, facts, names))
    about = [alert for fact in facts.alerts.found if (alert := _alert(fact, facts, found))]
    recent = [p for p in found + about if p.ended is None or p.ended > facts.since]
    recent.sort(key=lambda p: p.began, reverse=True)
    return sorted(recent, key=lambda p: (not p.needs, p.resolved))
