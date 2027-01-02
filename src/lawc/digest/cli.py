"""`lawc digest preview`: the daily email as two files. It sends nothing.

`lawc notes`: who repairs a problem of that email, and when (`lawc.digest.notes`)."""

import argparse
from collections.abc import Callable, Iterable
from datetime import UTC, date, datetime
from pathlib import Path

import httpx2

from lawc.collectors.registry import RegisteredSource
from lawc.config import Settings
from lawc.db.session import create_engine, create_session_factory
from lawc.digest.facts import AMSTERDAM, CAUSES, DAILY, NoteFact
from lawc.digest.jobs import moment_of
from lawc.digest.notes import NoteRefusedError, Notes
from lawc.digest.render import html, text
from lawc.digest.service import DigestService


def _at(value: str) -> datetime:
    """A day (its email of 11:00) or a time, in Amsterdam when it names no zone."""
    try:
        if len(value) == len("2026-12-31"):
            return moment_of(date.fromisoformat(value))
        moment = datetime.fromisoformat(value)
    except ValueError:
        msg = f"{value!r} is not a day such as 2026-12-31 or a time such as 2026-12-31T11:00"
        raise argparse.ArgumentTypeError(msg) from None
    return moment if moment.tzinfo else moment.replace(tzinfo=AMSTERDAM)


def add_parser(commands: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    """Add `lawc digest` and its subcommand."""
    parser = commands.add_parser("digest", help="the daily email to the owner")
    actions = parser.add_subparsers(dest="digest_command", required=True)
    about = "write the daily email to digest.html and digest.txt, and send nothing"
    preview = actions.add_parser("preview", help=about, description=about)
    preview.add_argument(
        "--at",
        type=_at,
        metavar="TIME",
        help="the end of the day it is about: a time, or a day for its email of 11:00 "
        "(default: now)",
    )
    preview.add_argument(
        "--out", type=Path, required=True, metavar="DIR", help="the folder for the two files"
    )


async def run_digest(
    args: argparse.Namespace,
    settings: Settings,
    sources: Iterable[RegisteredSource],
    error: Callable[[str], None],
    *,
    transport: httpx2.AsyncBaseTransport | None = None,
    pause: float = 2.0,
) -> int:
    """Run `lawc digest preview`: 0 when the files are written, 2 when it cannot be done as asked.
    It never writes over a file: the one that is there can be somebody's."""
    now = datetime.now(UTC)
    at: datetime = args.at or now
    if at > now:
        error("that time is still to come")
        return 2
    out: Path = args.out
    files = (out / "digest.html", out / "digest.txt")
    if there := [str(file) for file in files if file.exists()]:
        error(f"{' and '.join(there)}: there already. Name another folder")
        return 2
    engine = create_engine(settings)
    try:
        service = DigestService(
            settings, create_session_factory(engine), sources, transport=transport, pause=pause
        )
        email = await service.make(at)
    finally:
        await engine.dispose()
    out.mkdir(parents=True, exist_ok=True)
    for file, content in zip(files, (html(email), text(email)), strict=True):
        with file.open("x", encoding="utf-8") as new:
            new.write(content)
    print(email.subject)
    print(f"written to {files[0]} and {files[1]}; nothing is sent")
    return 0


def add_notes_parser(commands: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    """Add `lawc notes` and its subcommands."""
    parser = commands.add_parser("notes", help="who repairs a problem of the daily email, and when")
    actions = parser.add_subparsers(dest="notes_command", required=True)
    about = (
        "say in the daily email who repairs an open problem. It takes the place of an older note "
        "about the same, and prints the problem in the words of the email"
    )
    add = actions.add_parser("add", help=about, description=about)
    remove = actions.add_parser("remove", help="take a note away")
    for action in (add, remove):
        action.add_argument("source")
        action.add_argument(
            "about",
            help="the id or the public number of a document or law that is missing; "
            f"{' or '.join(CAUSES)} for all that are missing for that cause; or {DAILY} for the "
            "source's daily run or copy",
        )
    add.add_argument("--who", required=True, metavar="NAME", help="such as 'Session lane-a'")
    add.add_argument(
        "--what", required=True, metavar="TEXT", help="what is being done, in a whole sentence"
    )
    add.add_argument(
        "--live",
        metavar="TIME",
        help="when it goes live: a time with its zone (2027-01-03T13:00+01:00), or a day when no "
        "hour is known. Leave it out when none is planned",
    )
    add.add_argument("--dry-run", action="store_true", help="only print it, and write nothing")
    actions.add_parser("list", help="every note, and whether the email shows it now")


def _planned(note: NoteFact) -> str:
    if note.live is None:
        return "no go-live planned"
    if isinstance(note.live, datetime):
        return f"go-live {note.live.astimezone(AMSTERDAM):%Y-%m-%d %H:%M %Z}"
    return f"go-live {note.live}"


async def run_notes(
    args: argparse.Namespace,
    settings: Settings,
    sources: Iterable[RegisteredSource],
    error: Callable[[str], None],
) -> int:
    """Run `lawc notes`: 0 when it is done, 2 when it is refused, and then nothing is written."""
    engine = create_engine(settings)
    notes = Notes(create_session_factory(engine), list(sources))
    try:
        if args.notes_command == "add":
            words = await notes.add(
                args.source, args.about, args.who, args.what, args.live, dry_run=args.dry_run
            )
            print(words)
            print("\nnothing is written" if args.dry_run else "\nwritten")
        elif args.notes_command == "remove":
            await notes.remove(args.source, args.about)
            print("removed")
        else:
            for note, name, shown in await notes.every():
                print(f"{note.source}, {name}: {'shown' if shown else 'not shown, remove it'}")
                if name != note.about:
                    print(f"  its id: {note.about}")
                print(f"  {note.who}, {_planned(note)}. {note.what}")
    except NoteRefusedError as refused:
        error(str(refused))
        return 2
    finally:
        await engine.dispose()
    return 0
