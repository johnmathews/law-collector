"""`lawc topics fill` and `lawc topics apply` (docs/specs/270102-law-topics.md, section 4)."""

import argparse
import sys
from collections.abc import Callable, Collection
from pathlib import Path

from lawc.config import Settings
from lawc.db.models.topics import AskedFor
from lawc.db.session import create_engine, create_session_factory
from lawc.topics.jev import DOLLARS_PER_TOKEN, JevClient
from lawc.topics.store import spent_dollars
from lawc.topics.work import Ended, FillRunningError, apply_rule, fill, works_without_topics

MEAN_TOKENS = 4116
"""Of a document, measured on 360 of them (docs/research/law-topics.md)."""


def _dollars(value: str) -> float:
    try:
        dollars = float(value)
    except ValueError:
        dollars = 0.0
    if not 0 < dollars <= 1000:
        msg = f"{value!r} is not an amount between 0 and 1000 dollars"
        raise argparse.ArgumentTypeError(msg)
    return dollars


def _count(value: str) -> int:
    if not value.isdecimal() or int(value) < 1:
        msg = f"{value!r} is not a number of documents"
        raise argparse.ArgumentTypeError(msg)
    return int(value)


def add_parser(commands: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    """Add `lawc topics` and its subcommands."""
    parser = commands.add_parser("topics", help="what each document is about")
    actions = parser.add_subparsers(dest="topics_command", required=True)
    about = (
        "ask Jev about every document without topics. Without --max-dollars it asks nothing and "
        "says how many there are and what they would cost"
    )
    filling = actions.add_parser("fill", help=about, description=about)
    filling.add_argument(
        "--max-dollars",
        type=_dollars,
        metavar="N",
        help="ask, and never let the fill spend more than this in all, earlier starts included",
    )
    filling.add_argument(
        "--limit", type=_count, metavar="N", help="look at this many documents at most"
    )
    filling.add_argument(
        "--without",
        type=Path,
        metavar="FILE",
        help="leave out the documents whose native ids are in this file, one a line",
    )
    again = "count all topics again from the stored answers, after another cut-off; asks nothing"
    actions.add_parser("apply", help=again, description=again)


async def run_topics(
    args: argparse.Namespace,
    settings: Settings,
    known: Collection[str],
    error: Callable[[str], None],
    *,
    client: Callable[..., JevClient] = JevClient,
) -> int:
    """Run `lawc topics`: 0 when all is done, 1 when something is left, 2 for a wrong use."""
    without: list[str] = []
    if args.topics_command == "fill":
        if not settings.topics_source_set:
            error("LAWC_TOPICS_SOURCES names no source")
            return 2
        if unknown := sorted(settings.topics_source_set - set(known)):
            error(f"LAWC_TOPICS_SOURCES names no source of ours: {', '.join(unknown)}")
            return 2
        if args.max_dollars and not settings.topics_configured:
            error("LAWC_TOPICS_JEV_API_KEY is not set")
            return 2
        if args.without is not None:
            try:
                lines = args.without.read_text(encoding="utf-8").splitlines()
            except (OSError, UnicodeDecodeError) as problem:
                error(f"{args.without}: {type(problem).__name__}")
                return 2
            without = [line.strip() for line in lines if line.strip()]
    engine = create_engine(settings)
    sessions = create_session_factory(engine)
    try:
        if args.topics_command == "apply":
            counted, changed = await apply_rule(sessions)
            print(f"{counted} documents counted again, {changed} have other topics")
            return 0
        sources = settings.topics_source_set
        if args.max_dollars is None:
            async with sessions() as session:
                works = await works_without_topics(
                    session, sources=sources, without=without, most=args.limit
                )
                spent = await spent_dollars(session, AskedFor.FILL)
            cost = len(works) * MEAN_TOKENS * DOLLARS_PER_TOKEN
            print(
                f"{len(works)} documents have no topics yet. Asking about them costs about "
                f"${cost:.2f}; the fill spent ${spent:.2f} so far. Start it with --max-dollars"
            )
            return 0
        async with client(settings.topics_jev_api_key) as jev:
            tally = await fill(
                sessions,
                jev,
                sources=sources,
                cap=args.max_dollars,
                without=without,
                most=args.limit,
                say=lambda line: print(line, file=sys.stderr, flush=True),
            )
        print(
            f"{tally.answered} answered, {tally.settled} without a question, "
            f"{tally.failed} failed, ${tally.dollars:.2f} spent in this start"
        )
        for line in tally.errors[:10]:
            error(line)
        if tally.failed:
            error("the job tries again what failed")
        if tally.ended is Ended.CAP:
            error("the money is spent: start again with a higher --max-dollars to go on")
        elif tally.ended is not Ended.DONE:
            error("it ended early: start it again to go on")
        return 0 if tally.ended is Ended.DONE and not tally.failed else 1
    except FillRunningError as problem:
        error(f"{problem}: wait until it is done, or stop it first")
        return 1
    finally:
        await engine.dispose()
