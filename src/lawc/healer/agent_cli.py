"""`lawc agent`: what the repair agent did and what it cost, for the owner (W69).

`lawc agent list` prints the newest sessions, `lawc agent show 13` one of them: what the agent
reported, then every step. Both only read. The texts come from the agent and from the pages
it read, so nothing in them may steer the terminal: `plain` takes the control characters out.
"""

import argparse
import json
import unicodedata
from collections.abc import Callable, Iterator, Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from lawc.config import Settings
from lawc.db.models.healer import AgentSession, AgentSessionStatus, AgentStep, Incident
from lawc.db.session import create_engine, create_session_factory
from lawc.healer.budget import month_money, month_start
from lawc.healer.metrics import ONLY_A_REPORT, outcome_of, stale_after, tokens_of
from lawc.healer.tools import EvidenceReport
from lawc.runs.rates import AMSTERDAM, when

SHORT = 160
"""How much of a step's text one line shows without `--full`."""


def add_parser(commands: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    """Add `lawc agent` and its subcommands."""
    parser = commands.add_parser("agent", help="what the repair agent did and what it cost")
    actions = parser.add_subparsers(dest="agent_command", required=True)
    text = "the repair agent's sessions, newest first"
    listing = actions.add_parser("list", help=text, description=text)
    listing.add_argument(
        "--last", type=int, default=20, metavar="N", help="how many (default: %(default)s)"
    )
    text = "one session: its outcome, its cost and every step"
    showing = actions.add_parser("show", help=text, description=text)
    showing.add_argument("session", type=int, help="the session's number, as `list` shows it")
    showing.add_argument(
        "--full", action="store_true", help="every text whole, as saved, not its first line"
    )
    showing.add_argument(
        "--patch", action="store_true", help="the patch and the result of each fixture as well"
    )


async def run_agent(
    args: argparse.Namespace, settings: Settings, error: Callable[[str], None]
) -> int:
    """Run one `lawc agent` command: 0 when it is done, 2 for a session that does not exist, 1
    without a database."""
    engine = create_engine(settings)
    try:
        async with create_session_factory(engine)() as session:
            if args.agent_command == "list":
                lines = await _list(session, settings, max(args.last, 1))
            else:
                found = await _show(session, settings, args.session, args.full, args.patch)
                if found is None:
                    error(f"there is no session {args.session}; `lawc agent list` shows them")
                    return 2
                lines = found
        print("\n".join(lines))
        return 0
    except (DBAPIError, OSError) as away:
        name = type(away.orig if isinstance(away, DBAPIError) else away).__name__
        error(f"no answer from the database ({name})")
        return 1
    finally:
        await engine.dispose()


def _now() -> datetime:
    return datetime.now(AMSTERDAM)


def plain(text: str) -> str:
    """`text` without what could steer a terminal or reorder a line: control characters,
    escape sequences and invisible marks. Line ends and tabs stay."""
    return "".join(
        char if char in "\n\t" or unicodedata.category(char)[0] != "C" else "\ufffd"
        for char in text
    )


def _cost(row: AgentSession) -> str:
    if row.status is AgentSessionStatus.REFUSED:
        return "nothing"
    if row.spent_usd is None:
        return f"up to ${row.reserved_usd:.2f}"
    return f"${row.spent_usd:.2f}" + (", the whole cap: unknown" if row.spent_is_cap else "")


def _took(row: AgentSession, outcome: str) -> str:
    if row.finished_at is None or outcome in {"worker stopped", "refused"}:
        return "-"
    return f"{(row.finished_at - row.started_at) / timedelta(minutes=1):.0f} min"


async def _money(session: AsyncSession, settings: Settings) -> str:
    money = await month_money(session, month_start(_now()))
    held = f", ${money.held_usd:.2f} held by a running session" if money.held_usd else ""
    return f"${money.spent_usd:.2f} of ${settings.healer_monthly_cap_usd:.2f} this month{held}"


async def _list(session: AsyncSession, settings: Settings, last: int) -> list[str]:
    rows = (
        await session.execute(
            select(AgentSession, Incident.key, ONLY_A_REPORT)
            .outerjoin(Incident, Incident.id == AgentSession.incident_id)
            .options(defer(AgentSession.proposal), defer(AgentSession.replay))
            .order_by(AgentSession.id.desc())
            .limit(last)
        )
    ).all()
    lines = [await _money(session, settings)]
    if not rows:
        return [*lines, "No session yet."]
    table = [("no.", "started", "source", "incident", "attempt", "outcome", "took", "cost", "PR")]
    for row, incident, reported in rows:
        outcome = outcome_of(row, _now(), stale_after(settings), only_a_report=reported)
        table.append(
            (
                str(row.id),
                when(row.started_at),
                row.source_key,
                incident or "-",
                str(row.attempt or "-"),
                outcome,
                _took(row, outcome),
                _cost(row),
                f"#{row.pr_number}" if row.pr_number else "-",
            )
        )
    widths = [max(len(line[i]) for line in table) for i in range(len(table[0]))]
    return lines + [
        "  ".join(cell.ljust(width) for cell, width in zip(line, widths, strict=True)).rstrip()
        for line in table
    ]


async def _show(
    session: AsyncSession, settings: Settings, number: int, full: bool, patch: bool
) -> list[str] | None:
    row = await session.get(AgentSession, number)
    if row is None:
        return None
    incident = await session.get(Incident, row.incident_id) if row.incident_id else None
    given = row.proposal or {}
    reported = "report" in given and "diff" not in given
    outcome = outcome_of(row, _now(), stale_after(settings), only_a_report=reported)
    why = row.outcome_detail or row.refusal_reason or row.ended_detail
    what = f"incident {incident.key}, " if incident is not None else ""
    lines = [
        f"Session {row.id}: {row.source_key}, {what}attempt {row.attempt or 'unknown'}",
        f"  Outcome  {outcome}" + (f": {_line(why, 400)}" if why else ""),
    ]
    if row.pr_url:
        lines.append(f"  PR       {plain(row.pr_url)}")
    ended = f" to {when(row.finished_at)}" if row.finished_at and _took(row, outcome) != "-" else ""
    took = f" ({_took(row, outcome)})" if ended else ""
    lines.append(f"  Time     {when(row.started_at)}{ended}{took}")
    lines.append(f"  Cost     {_cost(row)} ({await _money(session, settings)})")
    tokens = tokens_of(row)
    use = f"{row.model_calls} calls, {tokens:,} tokens" if tokens is not None else "use not known"
    lines.append(f"  Model    {row.model}, {use}")
    lines.append(f"  Steps    {_steps_line(row, settings)}")
    lines += ["", *_report(given.get("report"))]
    steps = await session.scalars(
        select(AgentStep).where(AgentStep.session_id == row.id).order_by(AgentStep.nth)
    )
    for step in steps:
        lines += _step(step, full)
    if row.steps_missing:
        lines.append(f"      {row.steps_missing} steps were not saved")
    if patch:
        lines += ["", *_patch(row)]
    return lines


def _report(given: Any) -> Iterator[str]:
    """What the agent found, whole: it is written for the owner. The host checked its shape."""
    try:
        report = EvidenceReport.model_validate(given)
    except ValidationError:
        return  # no report, or one that an older release saved
    yield "Report of the agent (its own words, not checked)"
    for name, text in (
        ("Summary", report.summary),
        ("Root cause", report.root_cause),
        ("Fields", ", ".join(report.fields_affected) or "none"),
        ("Confidence", report.confidence),
        *(("Seen", f"{item.url}: {item.observation}") for item in report.evidence),
    ):
        first, *rest = plain(text).splitlines() or [""]
        yield f"  {name:<10}  {first}".rstrip()
        yield from (f"{'':14}{line}".rstrip() for line in rest)
    yield ""


def _steps_line(row: AgentSession, settings: Settings) -> str:
    said = str(row.steps + row.steps_missing)
    if row.texts_deleted_at is not None:
        return f"{said}, texts deleted on {row.texts_deleted_at.astimezone(AMSTERDAM):%-d %b %Y}"
    if row.finished_at is None:
        return said
    until = row.finished_at + timedelta(days=settings.healer_text_days)
    return f"{said}, texts kept until {until.astimezone(AMSTERDAM):%-d %b %Y}"


def _line(text: str, limit: int = SHORT) -> str:
    """The text on one line, cut to `limit` characters."""
    one = " ".join(plain(text).split())
    return one if len(one) <= limit else f"{one[:limit]} ... ({len(text):,} characters)"


def _step(step: AgentStep, full: bool) -> list[str]:
    what, text = describe(step.content)
    head = f"{step.nth:>4}  {step.at.astimezone(AMSTERDAM):%H:%M:%S}  {_line(what, 30):<13} "
    if not full:
        return [(head + _line(text)).rstrip()]
    first, *rest = plain(text).splitlines() or [""]
    return [(head + first).rstrip(), *(f"      {line}".rstrip() for line in rest)]


def describe(step: Mapping[str, Any]) -> tuple[str, str]:
    """A step as a word and its text. The runner reports the steps, and the agent's own code
    can run there, so a step may have any shape."""
    kind = step.get("kind")
    if "note" in step:
        return str(kind), str(step["note"])
    if kind == "init":
        return "starts", str(step.get("model"))
    if kind == "text":
        return "says", str(step.get("text", ""))
    if kind == "tool_use":
        name = str(step.get("name")).removeprefix("mcp__lawc__")
        given = step.get("input")
        if isinstance(given, Mapping) and len(given) == 1:
            return name, str(next(iter(given.values())))
        return name, json.dumps(given, ensure_ascii=False)
    if kind == "tool_result":
        return "error" if step.get("is_error") else "answer", str(step.get("content", ""))
    if kind == "result":
        return "ends", f"{step.get('subtype')}, {step.get('num_turns')} turns"
    return "unknown", json.dumps(step, ensure_ascii=False)


def _patch(row: AgentSession) -> Iterator[str]:
    if row.proposal is None or "diff" not in row.proposal:
        gone = row.texts_deleted_at is not None
        yield "The patch and its replay were deleted for their age." if gone else "No patch."
        return
    yield from plain(str(row.proposal.get("diff", ""))).splitlines()
    replay = row.replay
    if replay is None:
        yield "The patch was not replayed."
        return
    yield ""
    yield f"Replay: {replay.get('passed')} of {replay.get('total')} fixtures pass"
    fixtures: Sequence[Mapping[str, Any]] = replay.get("fixtures") or ()
    for fixture in fixtures:
        said = "ok" if fixture.get("ok") else f"FAIL {_line(str(fixture.get('detail', '')))}"
        yield f"  {_line(str(fixture.get('fixture')))}: {said}"
