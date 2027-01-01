"""`lawc rates`, and the pace of the commands that ask a portal without a run.

A change reaches the running jobs at their next request, so nothing restarts. Each change
asks who and why, and stays in the record (docs/operations.md, "A portal's request rate").
"""

import argparse
import asyncio
import math
import sys
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.exc import DBAPIError, SQLAlchemyError

from lawc.collectors.registry import Registry
from lawc.config import Settings, get_settings
from lawc.db.models.fetch import FetchHost, FetchHostEventKind
from lawc.db.session import create_engine, create_session_factory
from lawc.fetch import Clock, SystemClock, rules
from lawc.fetch.pace import MemoryPace, Pace
from lawc.fetch.rules import RateRefusedError
from lawc.fetch.shared import LOOK_AGAIN_SECONDS, SharedPace, is_answer
from lawc.runs import rates
from lawc.runs.rates import AMSTERDAM, HostRate, HostRecord, when

CONNECT_SECONDS = 5.0


def add_parser(commands: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    """Add `lawc rates` and its subcommands."""
    parser = commands.add_parser(
        "rates", help="show and change how fast each portal is asked, while runs collect"
    )
    actions = parser.add_subparsers(dest="rates_command")

    def action(name: str, text: str) -> argparse.ArgumentParser:
        added = actions.add_parser(name, help=text, description=text)
        added.add_argument("host", type=str.lower, help="the portal's host name")
        return added

    showing = action("show", "what a portal answered at each rate, its problems and its history")
    showing.add_argument(
        "--last",
        type=_positive,
        default=20,
        metavar="N",
        help="how many problems and changes to show, newest first (default: %(default)s)",
    )
    setting = action("set", "set a portal's rate; above the last rate that held, a trial starts")
    setting.add_argument("rate", type=int, help="requests per minute")
    closing = action("close", "stop every request to a portal")
    opening = action("open", "open a closed portal again")
    opening.add_argument(
        "--rate", type=int, required=True, help="requests per minute, at most the last that held"
    )
    resuming = action("resume", "end a pause that a portal asked for")
    noting = action("note", "write something down about a portal")
    for changing in (setting, closing, opening, resuming, noting):
        changing.add_argument("--by", required=True, metavar="WHO", help="who decided it")
        changing.add_argument("--why", required=True, metavar="TEXT", help="the reason")


async def run_rates(
    args: argparse.Namespace, settings: Settings, registry: Registry, error: Callable[[str], None]
) -> int:
    """Run one `lawc rates` command: 0 when it is done, 2 when it is refused, 1 without a
    database."""
    policies = rates.policies_by_host(registry)
    command: str | None = args.rates_command
    if command not in (None, "show"):
        for name in ("by", "why"):
            if not getattr(args, name).strip():
                error(f"--{name} is empty; it goes into the record")
                return 2
        if args.host not in policies:
            error(f"no source asks {args.host}; the portals are: {', '.join(policies)}")
            return 2
    engine = create_engine(settings)
    try:
        sessions = create_session_factory(engine)
        if command is None:
            async with sessions() as session:
                print(table(await rates.overview(session, policies)))
            return 0
        if command == "show":
            async with sessions() as session:
                found = await rates.record(
                    session, args.host, policies.get(args.host), last=args.last
                )
            if found.empty and args.host not in policies:
                error(f"no source asks {args.host}; the portals are: {', '.join(policies)}")
                return 2
            print(shown(found))
            return 0
        host, policy = args.host, policies[args.host]
        said = {"by": args.by.strip(), "why": args.why.strip()}
        async with sessions.begin() as session:
            if command == "set":
                before = await session.get(FetchHost, host) or FetchHost(host=host)
                old = rules.set_or_start_rate(before, policy)
                row = await rates.set_rate(session, host, policy, args.rate, **said)
                message = f"{host}: {old} to {args.rate} a minute."
                if row.trial_since is not None:
                    message += " This is a trial: it holds after 24 hours of collecting."
                message += _slowed(row)
            elif command == "close":
                row = await rates.close(session, host, policy, **said)
                message = f"{host} is closed. {rules.open_command(row, policy)} opens it."
            elif command == "open":
                row = await rates.reopen(session, host, policy, args.rate, **said)
                message = f"{host} is open at {args.rate} a minute."
                if row.paused_until is not None and row.paused_until > _now():
                    message += (
                        f" It is still paused until {when(row.paused_until)}, as it asked; "
                        f"`lawc rates resume {host} --by WHO --why WHY` ends that."
                    )
                message += (
                    " If it closes again within ten minutes, no new message comes: look at "
                    "`lawc rates` ten minutes from now."
                )
            elif command == "resume":
                before = await session.get(FetchHost, host) or FetchHost(host=host)
                until, asked = before.paused_until, before.pause_reason
                row = await rates.resume(session, host, policy, until, **said)
                message = f"{host}: the pause until {when(until or _now())} is over ({asked})."
                if row.closed_at is not None:
                    message += " The portal is still closed."
                message += _slowed(row)
                message += " A run that stopped because of the pause has to be started again."
            else:
                await rates.note(session, host, **said)
                message = f"{host}: noted."
        if command != "note":
            message += (
                f" Running jobs follow within {LOOK_AGAIN_SECONDS:.0f} seconds; a container "
                "from an image without `lawc rates` does not (docs/operations.md section 2.1)."
            )
        print(message)
        return 0
    except RateRefusedError as refused:
        error(str(refused))
        return 2
    except (DBAPIError, OSError) as away:
        name = type(away.orig if isinstance(away, DBAPIError) else away).__name__
        if is_answer(away):
            error(f"the database refused it ({name}), so nothing was changed")
            return 1
        error(
            f"no answer from the database ({name}); when it is back, `lawc rates` shows "
            "whether a change was stored"
        )
        return 1
    finally:
        await engine.dispose()


def _slowed(row: FetchHost) -> str:
    if row.slow_until is None or not rules.is_slow(row, _now()):
        return ""
    return f" {rules.speed(row).capitalize()} until {when(row.slow_until)}, as before."


def _now() -> datetime:
    return datetime.now(AMSTERDAM)


def table(lines: list[HostRate]) -> str:
    width = max([len(line.host) for line in lines] + [len("portal")])
    said = [f"{'portal':{width}} {'rate':>5} {'reached':>8} {'ceiling':>8}  state"]
    for line in lines:
        rate = ceiling = "-"
        if line.policy is not None:
            rate = str(rules.rate_in_force(line.row, line.policy, line.now))
            ceiling = str(line.policy.ceiling)
        reached = "-" if line.reached is None else f"{line.reached:.0f}"
        said.append(f"{line.host:{width}} {rate:>5} {reached:>8} {ceiling:>8}  {state(line)}")
    return "\n".join(said)


def shown(found: HostRecord) -> str:
    """The record of one portal, as `lawc rates show` prints it."""
    said = [table([found.line]), ""]
    if found.rates:
        said.append(
            f"{'rate':>5} {'hours':>7} {'requests':>9} {'reached':>8} {'5xx':>5} {'no answer':>10} "
            f"{'told to wait':>13} {'refused':>8} {'half within':>12} {'95% within':>11}"
        )
        said += [
            f"{at.rate:>5} {at.hours:>7.1f} {at.requests:>9} {at.reached:>8.0f} "
            f"{at.server_errors:>5} {at.no_answer:>10} {at.pauses:>13} {at.refusals:>8} "
            f"{at.within(0.5):>12} {at.within(0.95):>11}"
            for at in found.rates
        ]
    else:
        said.append("no requests recorded yet")
    said += ["", _heading(found.issue_count, len(found.issues), "problem")]
    for issue in found.issues:
        run = "no run" if issue.run_id is None else f"run {issue.run_id}"
        said.append(
            f"  {_dated(issue.at)}  at {issue.rate_per_minute}  {issue.status or 'no answer'}  "
            f"{issue.outcome}  {run}  {issue.detail}  {issue.url}"
        )
    said += ["", _heading(found.event_count, len(found.events), "change")]
    for event in found.events:
        steps = [str(rate) for rate in (event.old_rate, event.new_rate) if rate is not None]
        said.append(
            f"  {_dated(event.at)}  {event.kind.replace('_', ' ')}  "
            f"{' to '.join(dict.fromkeys(steps)) or '-'}  {event.who}: {event.why}"
            + (f" ({event.origin})" if event.origin else "")
        )
    return "\n".join(said)


def _heading(count: int, listed: int, what: str) -> str:
    if not count:
        return f"no {what}s"
    several = f"{count} {what}{'s' if count > 1 else ''}"
    return f"{several}, the last {listed}:" if listed < count else f"{several}:"


def _dated(moment: datetime) -> str:
    return f"{moment.astimezone(AMSTERDAM):%-d %b %Y %H:%M %Z}"


def _positive(text: str) -> int:
    number = int(text)
    if number < 1:
        msg = f"{number} is less than 1"
        raise argparse.ArgumentTypeError(msg)
    return number


def state(line: HostRate) -> str:
    """What holds a portal's rate now, in words."""
    row, policy = line.row, line.policy
    if policy is None:
        return "no source asks it"
    if row.closed_at is not None:
        return f"closed since {when(row.closed_at)} by {row.closed_by}: {row.closed_reason}"
    parts = []
    if row.paused_until is not None and row.paused_until > line.now:
        parts.append(f"paused until {when(row.paused_until)}, as it asked: {row.pause_reason}")
    if row.slow_until is not None and rules.is_slow(row, line.now):
        parts.append(f"{rules.speed(row)} until {when(row.slow_until)}")
    base = rules.set_or_start_rate(row, policy)
    if row.rate_per_minute is not None and row.rate_per_minute != base:
        parts.append(f"the rate set, {row.rate_per_minute}, is out of bounds: start rate used")
    if row.trial_since is not None:
        hours = math.floor(10 * line.trial_hours) / 10
        parts.append(f"trial: {hours:g} of 24 hours, no strain")
    elif base < rules.held_rate(row, policy):
        parts.append(f"below the last rate that held, {rules.held_rate(row, policy)}")
    else:
        parts.append("held, at its ceiling" if base == policy.ceiling else "held")
    if line.last is not None and line.last.kind is FetchHostEventKind.TRIAL_ENDED:
        ended = f"the trial at {line.last.old_rate} ended {when(line.last.at)}"
        parts.append(f"{ended}: {line.last.why}")
    return "; ".join(parts)


@asynccontextmanager
async def command_pace(who: str, clock: Clock | None) -> AsyncIterator[Pace]:
    """The pace for a command that needs no database: `lawc discover` and `lawc count`.

    It is the shared one when the settings lead to a migrated database. Otherwise the
    command says so and keeps to the start rate by itself, but never in production: there a
    slow database or a missing setting would let it ask a portal that is closed. So wrong
    settings stop the command (they count as production without `LAWC_ENV`). Tests bring
    their own `clock`."""
    if clock is not None:
        yield MemoryPace(clock)
        return
    settings = get_settings()
    engine = create_engine(settings)
    try:
        sessions = create_session_factory(engine)
        if settings.env == "production":
            yield SharedPace(sessions, who=who)
            return
        try:
            async with asyncio.timeout(CONNECT_SECONDS):
                async with sessions() as session:
                    await session.execute(select(FetchHost.host).limit(1))
        except (SQLAlchemyError, OSError, TimeoutError) as error:
            yield _alone(error)
        else:
            yield SharedPace(sessions, who=who)
    finally:
        await engine.dispose()


def _alone(error: Exception) -> Pace:
    print(
        f"lawc: no database ({type(error).__name__}), so this command keeps to the start rate "
        "by itself. It cannot see the other jobs, nor whether a portal is closed: ask a portal "
        "from the server.",
        file=sys.stderr,
    )
    return MemoryPace(SystemClock())
