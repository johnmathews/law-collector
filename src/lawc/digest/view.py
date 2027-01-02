"""What the daily email says: its subject, the board, and the problems in their order.

The HTML and the text are both made from the one `Email`, so they cannot differ (`render`).
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

from lawc.db.models import RunKind
from lawc.digest.commands import WHERE, on_the_server
from lawc.digest.facts import AMSTERDAM, Facts, SourceInfo, day_before, day_name
from lawc.digest.names import without_ids
from lawc.digest.problems import SERVER, Problem, problems, takes_turns
from lawc.product import PRODUCT

MOST_NEEDS = 3
"""So many things that need the owner are at the top. The rest stay in the list below."""


class State(StrEnum):
    """How a line of the board looks: green, grey or red."""

    OK = "ok"
    NONE = "none"
    ACT = "act"


@dataclass(frozen=True, slots=True)
class Line:
    """One line of the status board."""

    state: State
    name: str
    text: str


@dataclass(frozen=True, slots=True)
class Entry:
    """One line about one document. Its name is a link to the portal's page about it."""

    name: str
    url: str
    shown: bool
    """False when the address is not for reading: then only the HTML has it, behind the name."""
    text: str


@dataclass(frozen=True, slots=True)
class Item:
    """One problem, in words."""

    title: str
    status: str
    red: bool
    when: str
    text: str
    commands: tuple[str, ...]
    """What to type or to open, each to be copied on its own."""
    entries: tuple[Entry, ...] = ()
    """The documents it is about, before `text`."""
    other_text: str = ""
    others: tuple[str, ...] = ()
    """The same for when nobody needs the work."""


@dataclass(frozen=True, slots=True)
class Email:
    """Everything the email says."""

    subject: str
    title: str
    covers: str
    note: str
    """That days without an email are in this one. Empty as a rule."""
    board: tuple[Line, ...]
    needs: tuple[Item, ...]
    others: tuple[Item, ...]

    @property
    def where(self) -> str:
        """Where the commands are typed. Empty when there are none, only links."""
        commands = (command for item in self.needs + self.others for command in item.commands)
        return WHERE if any(on_the_server(command) for command in commands) else ""

    @property
    def others_title(self) -> str:
        return "Also" if self.needs else "Problems"


def clock(moment: datetime, at: datetime) -> str:
    """A time as short as it can be: "06:45" today, "Sat 10:43" yesterday, else with its date."""
    moment, at = moment.astimezone(AMSTERDAM), at.astimezone(AMSTERDAM)
    if moment.date() == at.date():
        return f"{moment:%H:%M}"
    if moment.date() == at.date() - timedelta(days=1):
        return f"{moment:%a %H:%M}"
    year = "" if at - moment < timedelta(days=180) else f" {moment.year}"
    return f"{day_name(moment)}{year} {moment:%H:%M}"


def _when(problem: Problem, at: datetime) -> str:
    began = clock(problem.began, at)
    if problem.ended is None:
        return f"since {began}"
    same_day = problem.began.astimezone(AMSTERDAM).date() == (
        problem.ended.astimezone(AMSTERDAM).date()
    )
    if same_day:
        return f"{began} to {problem.ended.astimezone(AMSTERDAM):%H:%M}"
    ended = clock(problem.ended, at)
    # A time alone means today, and after another day's time it would read as that day.
    today = problem.ended.astimezone(AMSTERDAM).date() == at.astimezone(AMSTERDAM).date()
    return (
        f"{began} to {problem.ended.astimezone(AMSTERDAM):%a} {ended}"
        if today
        else (f"{began} to {ended}")
    )


def _item(problem: Problem, at: datetime, *, below: bool = False) -> Item:
    # At the top the heading says that it needs the owner. Below, colour alone would.
    low = below and problem.needs
    status = "Unresolved, needs you" if low else "Unresolved"
    if problem.resolved:
        status = "Closed by you" if problem.closed else "Resolved"
    return Item(
        title=without_ids(f"{problem.name}: {problem.what}"),
        status=status,
        red=problem.needs,
        when=_when(problem, at),
        text=without_ids(problem.text),
        commands=tuple(problem.command.splitlines()),
        other_text=problem.other_text if problem.other else "",
        others=tuple(problem.other.splitlines()),
        entries=tuple(
            Entry(
                about.named.name,
                about.named.url,
                about.named.shown,
                f", {about.named.about}: {about.text}" if about.named.about else f": {about.text}",
            )
            for about in problem.about
        ),
    )


def _capital(text: str) -> str:
    return text[:1].upper() + text[1:]


def _needing(count: int) -> str:
    return "1 thing needs you" if count == 1 else f"{count} things need you"


def _red(found: Sequence[Problem], at: datetime) -> str:
    """The oldest thing that needs the owner, and how many more there are."""
    oldest = min(found, key=lambda problem: problem.began)
    more = f", and {len(found) - 1} more" if len(found) > 1 else ""
    what = oldest.what.removesuffix(" today")  # the time says since when
    return f"{_capital(without_ids(what))} since {clock(oldest.began, at)}{more}"


def _copied(source: SourceInfo, facts: Facts, still: str, *, wrong: bool) -> Line:
    """A source whose daily runs only keep copies. What a reading of them published is not today's
    copy, so it is not told here."""
    ends = [
        run.ended
        for run in facts.runs
        if run.source == source.key and run.copy is not None and run.copy.complete
    ]
    last = max(ends, default=None)
    if last is not None and last > day_before(facts.at) and not wrong:
        said = f"Copied, not published ({clock(last, facts.at)})"
        return Line(State.OK, source.name, f"{said}, next run {still}" if still else said)
    if still:
        return Line(State.NONE, source.name, _capital(still))
    if last is None:
        return Line(State.NONE, source.name, "No complete copy yet")
    return Line(State.NONE, source.name, f"Last copied {clock(last, facts.at)}, not published")


def _source(source: SourceInfo, facts: Facts, found: Iterable[Problem]) -> Line:
    """A source: what became of its daily run, and what needs the owner. When today's run was
    published the line says so and counts the rest, which is told in full below the board."""
    about = [problem for problem in found if problem.source == source.key]
    acting = [problem for problem in about if problem.needs]
    going = [run for run in facts.going_on if run.source == source.key]
    now = [run for run in going if run.kind is not RunKind.BACKFILL]
    still = f"still going since {clock(now[-1].started, facts.at)}" if now else ""
    ends = {
        daily: [
            run.published
            for run in facts.runs
            if run.source == source.key
            and run.published is not None
            and (run.kind is not RunKind.BACKFILL) is daily
        ]
        for daily in (True, False)
    }
    wrong = any(problem.daily and not problem.resolved for problem in about)
    if source.copies:
        if acting:
            return Line(State.ACT, source.name, _red(acting, facts.at))
        if not still and takes_turns(facts, source.key):
            still = "not done yet, goes on after other runs"
        return _copied(source, facts, still, wrong=wrong)
    last = max(ends[True], default=None)
    # Always a day: after days without an email the period is longer, and a run of days ago is
    # not good news.
    recent = day_before(facts.at)
    if last is not None and last > recent and not wrong:
        published = f"Published {clock(last, facts.at)}{f', next run {still}' if now else ''}"
        if acting:
            return Line(State.ACT, source.name, f"{published}. {_needing(len(acting))}")
        return Line(State.OK, source.name, published)
    if acting:
        return Line(State.ACT, source.name, _red(acting, facts.at))
    if now:
        return Line(State.NONE, source.name, _capital(still))
    if source.key not in facts.scheduled:
        backfill = max(ends[False], default=None)
        if backfill is not None and backfill > recent and not wrong:
            return Line(State.OK, source.name, f"Published {clock(backfill, facts.at)}")
        return Line(State.NONE, source.name, "No daily run yet")
    if last is None:
        return Line(State.NONE, source.name, "Nothing published yet")
    return Line(State.NONE, source.name, f"Last published {clock(last, facts.at)}")


def _server(facts: Facts, found: Iterable[Problem]) -> Line:
    """The server and all that is not about one source. What is not known is never green."""
    open_ = [problem for problem in found if problem.source is None and not problem.resolved]
    parts = [_red(open_, facts.at)] if open_ else []
    if facts.alerts.gap is not None:
        parts.append(without_ids(f"Not known: {facts.alerts.gap}"))
    if parts:
        red = facts.alerts.gap is not None or any(problem.needs for problem in open_)
        return Line(State.ACT if red else State.NONE, SERVER, ". ".join(parts))
    ended = any(problem.source is None for problem in found)
    return Line(State.OK, SERVER, "No alerts now" if ended else "No alerts")


def _title(needs: int, gap: str | None) -> str:
    if needs:
        return _needing(needs)
    return "Nothing needs you" if gap is None else "Could not check everything"


def _covers(since: datetime, at: datetime) -> str:
    """The period, with its time zone: once, or twice when the clock changed in between."""
    first = f"{day_name(since)} {since:%H:%M}"
    if since.tzname() != at.tzname():
        first = f"{first} {since:%Z}"
    return f"{first} to {day_name(at)} {at:%H:%M %Z}"


def _note(facts: Facts) -> str:
    """Which days had no email, and how far back this one goes for it."""
    today = facts.at.astimezone(AMSTERDAM).date()
    if facts.last_sent is None or (today - facts.last_sent).days < 2:
        return ""
    first, last = facts.last_sent + timedelta(days=1), today - timedelta(days=1)
    days = (today - facts.since.astimezone(AMSTERDAM).date()).days
    if days < (today - facts.last_sent).days:
        return (
            f"No email was sent since {day_name(facts.last_sent)}. This one goes back {days} days: "
            "what was resolved before that is not in it."
        )
    when = (
        f"on {day_name(first)}" if first == last else f"from {day_name(first)} to {day_name(last)}"
    )
    return f"No email was sent {when}, so this one covers {days} days."


def build(facts: Facts) -> Email:
    """The email about these facts."""
    found = problems(facts)
    needing = [problem for problem in found if problem.needs]
    top = needing[:MOST_NEEDS]
    lines = [_source(source, facts, found) for source in facts.sources if source.enabled]
    lines.append(_server(facts, found))
    title = _title(len(needing), facts.alerts.gap)
    at, since = facts.at.astimezone(AMSTERDAM), facts.since.astimezone(AMSTERDAM)
    order = list(State)
    return Email(
        subject=f"[{PRODUCT}] {day_name(at)}: {title}",
        title=title,
        covers=_covers(since, at),
        note=_note(facts),
        board=tuple(sorted(lines, key=lambda line: order.index(line.state))),
        needs=tuple(_item(problem, at) for problem in top),
        others=tuple(_item(problem, at, below=True) for problem in found if problem not in top),
    )
