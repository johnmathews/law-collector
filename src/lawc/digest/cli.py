"""`lawc digest preview`: the daily email as two files. It sends nothing."""

import argparse
from collections.abc import Callable, Iterable
from datetime import UTC, date, datetime
from pathlib import Path

import httpx2

from lawc.collectors.registry import RegisteredSource
from lawc.config import Settings
from lawc.db.session import create_engine, create_session_factory
from lawc.digest.facts import AMSTERDAM
from lawc.digest.jobs import moment_of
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
    """Run `lawc digest preview`: 0 when the files are written, 2 for a time still to come."""
    now = datetime.now(UTC)
    at: datetime = args.at or now
    if at > now:
        error("that time is still to come")
        return 2
    engine = create_engine(settings)
    try:
        service = DigestService(
            settings, create_session_factory(engine), sources, transport=transport, pause=pause
        )
        email = await service.make(at)
    finally:
        await engine.dispose()
    out: Path = args.out
    out.mkdir(parents=True, exist_ok=True)
    (out / "digest.html").write_text(html(email), encoding="utf-8")
    (out / "digest.txt").write_text(text(email), encoding="utf-8")
    print(email.subject)
    print(f"written to {out / 'digest.html'} and {out / 'digest.txt'}; nothing is sent")
    return 0
