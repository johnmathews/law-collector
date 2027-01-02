"""`lawc notes`: who repairs an open problem, and when that goes live, for the daily email.

The tables cannot know it, so a person or a session says it. A note is about one document or law
that is missing now, about all that are missing for one cause (`CAUSES`), or about the daily run or
copy of a source that is a problem now (`DAILY`). It is refused when the email would not show it, so
each one is seen. Once its problem is solved nothing shows it any more, and a new failure of the
same document needs a new note. One about a cause is also for what fails later, until the repair is
live, so take it away after that.

The email's own code makes the words that `add` prints, so they are the words of the email.
"""

from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lawc.collectors.registry import RegisteredSource
from lawc.db.models import Source
from lawc.db.models.repair_note import RepairNote
from lawc.digest.collect import collect, read_notes
from lawc.digest.facts import AMSTERDAM, CAUSES, DAILY, Alerts, Facts, NoteFact, day_before
from lawc.digest.names import named
from lawc.digest.problems import Problem, problems
from lawc.digest.render import text_item
from lawc.digest.view import item

MOST = 300
"""So many characters `who` and `what` have at most: it is a line of an email."""


class NoteRefusedError(ValueError):
    """Nothing is written. The message says why, and what to do."""


def go_live(value: str, now: datetime) -> datetime | date:
    """A day, or a time with its zone, that is still to come."""
    try:
        if len(value) == len("2027-01-03"):
            day = date.fromisoformat(value)
            if day < now.astimezone(AMSTERDAM).date():
                msg = f"{value} is over"
                raise NoteRefusedError(msg)
            return day
        moment = datetime.fromisoformat(value)
    except NoteRefusedError:
        raise
    except ValueError:
        msg = f"{value!r} is not a day such as 2027-01-03 or a time such as 2027-01-03T13:00+01:00"
        raise NoteRefusedError(msg) from None
    if moment.tzinfo is None:
        msg = f"{value} has no zone: write it as 2027-01-03T13:00+01:00"
        raise NoteRefusedError(msg)
    if moment <= now:
        msg = f"{value} is over"
        raise NoteRefusedError(msg)
    return moment


def _line(name: str, value: str) -> str:
    """One line of plain text. The email escapes it for the HTML."""
    line = " ".join(value.split())
    if not line:
        msg = f"--{name} is empty"
        raise NoteRefusedError(msg)
    if len(line) > MOST:
        msg = f"--{name} has {len(line)} characters, and {MOST} is the most"
        raise NoteRefusedError(msg)
    return line


def _missing_now(facts: Facts, source: str) -> dict[str, str]:
    """The laws and documents of the source that are missing, by id, with their names."""
    return {
        about: (document.named or named(source, about)).name
        for document in facts.missing
        if document.source == source and document.arrived is None
        for about in (document.law or document.document,)
    }


def _id_of(facts: Facts, source: str, about: str) -> str:
    """The id of a missing law that was named by its public number, such as 32005R0396: some ids
    are for machines only. Anything else as it is."""
    called = [id_ for id_, name in _missing_now(facts, source).items() if f"({about})" in name]
    return called[0] if len(called) == 1 else about


def _shown(facts: Facts, note: NoteFact) -> list[Problem]:
    """The problems of the email that say what the note says, and did not without it."""
    others = tuple(n for n in facts.notes if (n.source, n.about) != (note.source, note.about))
    before = problems(replace(facts, notes=others))
    after = problems(replace(facts, notes=(note, *others)))
    return [problem for problem in after if problem.repair and problem not in before]


@dataclass
class Notes:
    """The notes, and the email that they are for."""

    sessions: async_sessionmaker[AsyncSession]
    sources: Iterable[RegisteredSource]
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)

    async def _facts(self, now: datetime) -> Facts:
        """As for an email of this moment. Grafana is not asked: no note is about an alert."""
        return await collect(
            self.sessions, self.sources, Alerts(), day_before(now), now, clock=self.clock
        )

    def _known(self, source: str) -> None:
        known = sorted(registered.key for registered in self.sources)
        if source not in known:
            msg = f"there is no source {source!r}. The sources are {', '.join(known)}"
            raise NoteRefusedError(msg)

    async def add(
        self, source: str, about: str, who: str, what: str, live: str | None, *, dry_run: bool
    ) -> str:
        """Write the note, in place of an older one about the same, and give the email's words.

        Raises NoteRefusedError, and then nothing is written."""
        now = self.clock()
        self._known(source)
        who, what = _line("who", who), _line("what", what)
        what = what if what.endswith((".", "!", "?")) else f"{what}."
        when = None if live is None else go_live(live, now)
        facts = await self._facts(now)
        note = NoteFact(source, _id_of(facts, source, about), who, what, now, when)
        if not facts.missing_known:
            msg = "the missing documents could not be read, so this cannot be checked. Try again"
            raise NoteRefusedError(msg)
        shown = _shown(facts, note)
        if not shown:
            raise NoteRefusedError(self._why_not(facts, source, about))
        if not dry_run:
            await self._write(note)
        return "\n\n".join(text_item(item(problem, now)) for problem in shown)

    def _why_not(self, facts: Facts, source: str, about: str) -> str:
        if about == DAILY:
            return (
                f"the daily run of {source} has no open problem that a repair solves, so the email "
                "would not show this note"
            )
        missing = _missing_now(facts, source)
        if not missing:
            return f"no document of {source} is missing now"
        lines = "".join(f"\n  {id_}  {name}" for id_, name in sorted(missing.items()))
        said = f"nothing is missing for {about!r}" if about in CAUSES else f"{about} is not missing"
        return f"{said} now. Of {source} these are:{lines}"

    async def _write(self, note: NoteFact) -> None:
        timed = isinstance(note.live, datetime)
        values = {
            "who": note.who,
            "what": note.what,
            "live_at": note.live if timed else None,
            "live_on": None if timed else note.live,
            "said_at": note.said,
        }
        async with self.sessions.begin() as session:
            source_id = await session.scalar(select(Source.id).where(Source.key == note.source))
            await session.execute(
                insert(RepairNote)
                .values(source_id=source_id, about=note.about, **values)
                .on_conflict_do_update(index_elements=["source_id", "about"], set_=values)
            )

    async def every(self) -> list[tuple[NoteFact, str, bool]]:
        """Each note, what it is about in words, and whether the email shows it now."""
        now = self.clock()
        facts = await self._facts(now)
        return [
            (
                note,
                _missing_now(facts, note.source).get(note.about, note.about),
                bool(_shown(facts, note)),
            )
            for note in facts.notes
        ]

    async def remove(self, source: str, about: str) -> None:
        """Raises NoteRefusedError when there is none."""
        self._known(source)
        now = self.clock()
        ids = {about, _id_of(await self._facts(now), source, about)}
        async with self.sessions.begin() as session:
            there = [note.about for note in await read_notes(session, [source], now)]
            if not ids & set(there):
                msg = f"{source} has no note about {about}. It has: {', '.join(there) or 'none'}"
                raise NoteRefusedError(msg)
            source_id = select(Source.id).where(Source.key == source)
            await session.execute(
                delete(RepairNote).where(
                    RepairNote.about.in_(ids), RepairNote.source_id.in_(source_id)
                )
            )
