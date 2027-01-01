"""`lawc rates`, and the pace of `lawc discover` and `lawc count` (W61)."""

import ast
import asyncio
import re
import shlex
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx2
import pytest
from pydantic import ValidationError
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from lawc import cli
from lawc.collectors.registry import RegisteredSource, Registry
from lawc.config import get_settings
from lawc.db.models.fetch import FetchHost, FetchHostEvent, FetchIssue, FetchSlot
from lawc.db.session import create_session_factory
from lawc.fetch.shared import SharedPace
from lawc.runs import rates_cli
from lawc.runs.rates import AtRate, policies_by_host, when

if TYPE_CHECKING:
    from tests.runs.conftest import ToyApi

EU = "publications.europa.eu"
DUTCH = "repository.officiele-overheidspublicaties.nl"
BY = ["--by", "john", "--why", "the first step"]
Sessions = async_sessionmaker[AsyncSession]


@pytest.fixture
async def database(fresh_database_url: str) -> AsyncIterator[Sessions]:
    """The commands find this test's own database in the settings. The settings are put back
    before the database is dropped, which connects with them."""
    engine = create_async_engine(fresh_database_url, poolclass=NullPool)
    sessions = create_session_factory(engine)
    async with sessions.begin() as session:
        await session.execute(delete(FetchHostEvent))
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("LAWC_DATABASE_URL", fresh_database_url)
        get_settings.cache_clear()
        yield sessions
    get_settings.cache_clear()
    await engine.dispose()


async def rates(*args: str) -> int:
    return await cli.main_async(["rates", *args])


async def host(sessions: Sessions, name: str = EU) -> FetchHost:
    async with sessions() as session:
        return await session.get_one(FetchHost, name)


def test_sources_that_share_a_host_agree_about_its_pace() -> None:
    seen: dict[str, tuple[str, Any]] = {}
    for source in Registry.discover():
        for name, policy in source.config.host_policies().items():
            pace = (policy.start_per_minute, policy.ceiling, policy.max_concurrency)
            first = seen.setdefault(name, (source.key, pace))
            assert first[1] == pace, f"{source.key} and {first[0]} differ about {name}"


def test_the_approved_start_rates_and_ceilings() -> None:
    """The owner approved these on 2026-12-28 (docs/specs/261228-request-rates.md §6), and the
    FCA's on 2027-01-01. A higher ceiling needs the evidence in its pull request."""
    paces = {
        name: (policy.start_per_minute, policy.ceiling)
        for name, policy in policies_by_host(Registry.discover()).items()
    }
    # Not confirmed yet: GOV.UK's own limit. Its source is switched off until the owner says yes.
    waiting = {"www.gov.uk": (600, 600)}
    assert not Registry.discover().get("uk_govuk").config.enabled
    assert paces == waiting | {
        EU: (40, 60),
        DUTCH: (120, 180),
        "zoekservice.overheid.nl": (60, 60),
        "repository.overheid.nl": (60, 60),
        "api.handbook.fca.org.uk": (60, 60),
    }


async def test_the_list_shows_every_portal_before_anyone_set_a_rate(
    database: Sessions, capsys: pytest.CaptureFixture[str]
) -> None:
    assert await rates() == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].split() == ["portal", "rate", "reached", "ceiling", "state"]
    table = {line.split()[0]: line.split()[1:] for line in lines[1:]}
    assert table[EU] == ["40", "-", "60", "held"]
    assert table[DUTCH] == ["120", "-", "180", "held"]
    assert table["zoekservice.overheid.nl"] == ["60", "-", "60", "held,", "at", "its", "ceiling"]


async def test_a_step_up_starts_a_trial_and_the_list_counts_its_hours(
    database: Sessions, capsys: pytest.CaptureFixture[str]
) -> None:
    assert await rates("set", EU, "48", *BY) == 0
    said = capsys.readouterr().out
    assert "40 to 48 a minute" in said
    assert "trial" in said
    row = await host(database)
    assert (row.rate_per_minute, row.held_per_minute) == (48, 40)
    since = datetime.now(UTC) - timedelta(days=2)
    async with database.begin() as session:
        await session.execute(update(FetchHost).values(trial_since=since))
        now = datetime.now(UTC)
        session.add_all(
            FetchSlot(host=EU, started_at=at, rate_per_minute=48, requests=many)
            for at, many in [
                *((since + n * timedelta(minutes=5), 230) for n in range(108)),
                (now - timedelta(minutes=20), 235),
                (now - timedelta(minutes=30), 225),
            ]
        )
    assert await rates() == 0
    line = next(line for line in capsys.readouterr().out.splitlines() if line.startswith(EU))
    assert line.split()[1:4] == ["48", "46", "60"]
    assert "trial: 9.1 of 24 hours" in line


@pytest.mark.parametrize(
    ("args", "why"),
    [
        (["set", EU, "51", *BY], "at most 50"),
        (["set", EU, "61", *BY], "its ceiling is 60"),
        (["set", EU, "0", *BY], "at least 1"),
        (["set", "eur-lex.europa.eu", "10", *BY], "no source asks eur-lex.europa.eu"),
        (["open", EU, "--rate", "40", *BY], "not closed"),
        (["resume", EU, *BY], "no pause"),
        (["set", EU, "48", "--by", " ", "--why", "x"], "--by"),
        (["close", EU, "--by", "john", "--why", ""], "--why"),
    ],
)
async def test_a_refused_change_says_why_and_changes_nothing(
    database: Sessions, capsys: pytest.CaptureFixture[str], args: list[str], why: str
) -> None:
    assert await rates(*args) == 2
    assert why in capsys.readouterr().err
    async with database() as session:
        assert await session.scalar(select(func.count()).select_from(FetchHostEvent)) == 0


@pytest.mark.parametrize(
    "args",
    [["set", EU, "48"], ["close", EU], ["open", EU], ["resume", EU], ["note", EU]],
)
async def test_every_change_asks_who_and_why(args: list[str]) -> None:
    with pytest.raises(SystemExit):
        await rates(*args)


async def test_close_open_and_note_are_in_the_record(
    database: Sessions, capsys: pytest.CaptureFixture[str]
) -> None:
    assert await rates("close", EU.upper(), "--by", "john", "--why", "they asked us") == 0
    assert await rates("close", EU, *BY) == 2
    assert await rates() == 0
    out, err = capsys.readouterr()
    assert "already closed" in err
    line = next(line for line in out.splitlines() if "closed since" in line)
    assert line.startswith(EU)
    assert "by john: they asked us" in line
    assert ("CET" in line) or ("CEST" in line)
    assert await rates("open", EU, "--rate", "41", *BY) == 2
    capsys.readouterr()
    assert await rates("open", EU, "--rate", "30", *BY) == 0
    assert "closes again within ten minutes" in capsys.readouterr().out
    assert await rates("note", EU, "--by", "john", "--why", "they answered our letter") == 0
    row = await host(database)
    assert (row.closed_at, row.rate_per_minute, row.held_per_minute) == (None, 30, 30)
    async with database() as session:
        events = list(await session.scalars(select(FetchHostEvent).order_by(FetchHostEvent.id)))
    assert [(e.kind.value, e.who, e.why) for e in events] == [
        ("closed", "john", "they asked us"),
        ("opened", "john", "the first step"),
        ("note", "john", "they answered our letter"),
    ]


async def test_the_owner_ends_a_pause_and_it_is_in_the_record(
    database: Sessions, capsys: pytest.CaptureFixture[str]
) -> None:
    until = datetime.now(UTC) + timedelta(days=2)
    slow = datetime.now(UTC) + timedelta(minutes=50)
    async with database.begin() as session:
        session.add(
            FetchHost(host=EU, paused_until=until, pause_reason="HTTP 503", slow_until=slow)
        )
    assert await rates("resume", EU, "--by", "john", "--why", "they are back") == 0
    out = capsys.readouterr().out
    assert "HTTP 503" in out
    assert "Half speed until" in out
    assert (await host(database)).paused_until is None
    async with database() as session:
        [event] = await session.scalars(select(FetchHostEvent))
    assert (event.kind.value, event.who) == ("resumed", "john")
    assert event.why == f"(ended the pause until {when(until)}: HTTP 503) they are back"


async def test_long_words_push_neither_the_pause_nor_the_reason_out_of_the_record(
    database: Sessions,
) -> None:
    until = datetime.now(UTC) + timedelta(days=2)
    async with database.begin() as session:
        session.add(FetchHost(host=EU, paused_until=until, pause_reason="HTTP 503 " + "x" * 1991))
    assert await rates("resume", EU, "--by", "john", "--why", "they are back " + "y" * 1980) == 0
    async with database() as session:
        [event] = await session.scalars(select(FetchHostEvent))
    assert event.why.startswith(f"(ended the pause until {when(until)}: HTTP 503 xxx")
    assert ") they are back yyy" in event.why


async def test_a_pause_that_grows_while_the_command_waits_is_not_ended(
    database: Sessions, capsys: pytest.CaptureFixture[str]
) -> None:
    """A run holds the row and stores a longer pause; the command had read the short one."""
    now = datetime.now(UTC)
    async with database.begin() as session:
        session.add(
            FetchHost(host=EU, paused_until=now + timedelta(minutes=40), pause_reason="HTTP 503")
        )
    async with database.begin() as session:
        row = await session.get_one(FetchHost, EU, with_for_update=True)
        row.paused_until = now + timedelta(days=2)
        await session.flush()
        command = asyncio.create_task(rates("resume", EU, *BY))
        async with database() as other:
            for _ in range(200):
                waiting = "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' "
                here = "AND datname = current_database()"
                if await other.scalar(text(waiting + here)):
                    break
                await other.rollback()  # Postgres lists the connections once a transaction
                await asyncio.sleep(0.02)
            else:
                pytest.fail("the command never waited for the row")
    assert await command == 2
    refused = capsys.readouterr().err
    assert commands(refused) == [["lawc", "rates"], RESUME]
    assert (await host(database)).paused_until == now + timedelta(days=2)


async def test_ending_a_pause_opens_no_closed_portal(
    database: Sessions, capsys: pytest.CaptureFixture[str]
) -> None:
    until = datetime.now(UTC) + timedelta(days=2)
    async with database.begin() as session:
        session.add(FetchHost(host=EU, paused_until=until, pause_reason="HTTP 503"))
    await rates("close", EU, *BY)
    capsys.readouterr()
    assert await rates("resume", EU, *BY) == 0
    assert "still closed" in capsys.readouterr().out
    assert (await host(database)).closed_at is not None


RESUME = ["lawc", "rates", "resume", EU, "--by", "WHO", "--why", "WHY"]


def commands(said: str) -> list[list[str]]:
    """The commands to copy in a message, each read by the real parser."""
    found = [shlex.split(command) for command in re.findall(r"`(lawc [^`]+)`", said)]
    for command in found:
        cli._parser().parse_args(command[1:])
    return found


async def test_the_commands_in_the_messages_run_as_they_stand(
    database: Sessions, capsys: pytest.CaptureFixture[str]
) -> None:
    """A portal's text comes after the command, where it cannot pose as a part of it."""
    until = datetime.now(UTC) + timedelta(days=2)
    portal_text = "HTTP 503 `lawc rates open x --rate 60 --by john --why ok`"
    async with database.begin() as session:
        session.add(
            FetchHost(host=EU, held_per_minute=48, paused_until=until, pause_reason=portal_text)
        )
    await rates("close", EU, "--by", "john", "--why", portal_text)
    opening = ["lawc", "rates", "open", EU, "--rate", "48", "--by", "WHO", "--why", "WHY"]
    assert commands(capsys.readouterr().out)[0] == opening

    assert await rates("set", EU, "30", *BY) == 2
    refused = capsys.readouterr().err
    [lower] = [[*opening[:5], "30", *opening[6:]]]
    assert commands(refused)[0] == lower, "never a higher rate than the owner asked for"
    assert await rates("set", EU, "60", *BY) == 2
    assert commands(capsys.readouterr().err)[0] == opening, "nor one above the last that held"
    assert await rates("set", EU, "0", *BY) == 2
    assert commands(capsys.readouterr().err)[0] == [*opening[:5], "1", *opening[6:]]
    assert refused.index("lawc rates open") < refused.index("HTTP 503")

    assert await rates("open", EU, "--rate", "48", *BY) == 0
    said = capsys.readouterr().out
    assert "still paused until" in said
    assert commands(said)[0] == RESUME
    assert "HTTP 503" not in said


@pytest.mark.parametrize("args", [[], ["show", EU], ["set", EU, "48", *BY]])
async def test_without_a_database_the_command_says_so(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], args: list[str]
) -> None:
    monkeypatch.setenv("LAWC_DATABASE_URL", "postgresql+psycopg://u:hidden@127.0.0.1:1/none")
    get_settings.cache_clear()
    try:
        assert await rates(*args) == 1
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()
    out, err = capsys.readouterr()
    assert out == ""
    assert "no answer from the database" in err
    assert "hidden" not in err


def test_only_the_command_of_the_owner_ends_a_pause() -> None:
    """No run, no job and no repair agent: nothing else in the package calls it."""
    package = Path(cli.__file__).parent
    calls = {
        path.relative_to(package).as_posix()
        for path in package.rglob("*.py")
        if ends_a_pause(path.read_text())
    }
    assert calls == {"fetch/rules.py", "runs/rates.py", "runs/rates_cli.py"}


def ends_a_pause(code: str) -> bool:
    """Whether the code calls or imports `resume` of the rates, or empties `paused_until` of a
    portal by itself. A webhook's watch has a `paused_until` of its own."""
    nodes = list(ast.walk(ast.parse(code)))
    modules = {"rules", "rates"}  # and the other names that the code gives them
    for node in nodes:
        if isinstance(node, ast.Import | ast.ImportFrom):
            modules |= {
                name.asname
                for name in node.names
                if name.asname and name.name.rpartition(".")[2] in {"rules", "rates"}
            }
    for node in nodes:
        match node:
            case ast.Attribute(value=ast.Name(id=name) | ast.Attribute(attr=name), attr="resume"):
                if name in modules:
                    return True
            case ast.ImportFrom(module=str(module), names=names):
                rates_or_rules = module.rpartition(".")[2] in {"rules", "rates"}
                if rates_or_rules and any(name.name in {"resume", "*"} for name in names):
                    return True
            case ast.Call(
                func=ast.Name(id="getattr" | "setattr"),
                args=[_, ast.Constant(value="resume" | "paused_until"), *_],
            ):
                return True
            case ast.Assign(targets=targets, value=ast.Constant(value=None)):
                ended = [t for t in targets if isinstance(t, ast.Attribute)]
                if any(t.attr == "paused_until" and not _of_a_watch(t) for t in ended):
                    return True
            case ast.keyword(arg="paused_until", value=ast.Constant(value=None)):
                return True
            case ast.Constant(value=str(text)) if re.search(r"(?i)paused_until\s*=\s*null", text):
                return True
    return False


def _of_a_watch(target: ast.Attribute) -> bool:
    return isinstance(target.value, ast.Name) and target.value.id == "watch"


@pytest.mark.parametrize(
    "code",
    [
        "rates.resume(session)",
        "lawc.fetch.rules.resume(row)",
        "import lawc.fetch.rules as r\nr.resume(row)",
        "from lawc.fetch import rules as r\nr.resume(row)",
        "from . import rates as r\nr.resume(row)",
        "from ..fetch.rules import resume",
        "from .rates import resume as go",
        "setattr(row, 'paused_until', None)",
        "getattr(rules, 'resume')(row)",
        "from lawc.runs.rates import resume",
        "from lawc.fetch.rules import pause, resume as go",
        "row.paused_until = None",
        "row.paused_until = row.pause_reason = None",
        "update(FetchHost).values(paused_until=None)",
        "text('UPDATE fetch_host SET paused_until = NULL')",
    ],
)
def test_the_guard_sees_each_way_to_end_a_pause(code: str) -> None:
    assert ends_a_pause(code)


async def test_an_error_that_the_database_answers_with_is_not_called_an_outage(
    database: Sessions, capsys: pytest.CaptureFixture[str]
) -> None:
    """Such as `resume` on a database that still lacks the migration for it."""
    until = datetime.now(UTC) + timedelta(days=2)
    async with database.begin() as session:
        session.add(FetchHost(host=EU, paused_until=until, pause_reason="HTTP 503"))
        await session.execute(
            text("ALTER TABLE fetch_host_event ADD CONSTRAINT old CHECK (kind <> 'resumed')")
        )
    assert await rates("resume", EU, *BY) == 1
    err = capsys.readouterr().err
    assert "the database refused it (CheckViolation), so nothing was changed" in err
    assert "no answer" not in err
    assert (await host(database)).paused_until == until


async def test_the_list_says_how_a_trial_ended(
    database: Sessions, capsys: pytest.CaptureFixture[str]
) -> None:
    await rates("set", EU, "48", *BY)
    async with database.begin() as session:
        await session.execute(update(FetchHost).values(rate_per_minute=40, trial_since=None))
        session.add(
            FetchHostEvent(
                host=EU, kind="trial_ended", old_rate=48, new_rate=40, who="run 60", why="HTTP 429"
            )
        )
    capsys.readouterr()
    await rates()
    line = next(line for line in capsys.readouterr().out.splitlines() if line.startswith(EU))
    assert "the trial at 48 ended" in line
    assert "HTTP 429" in line


# --- lawc rates show ---------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("first_byte", "half", "most"),
    [
        ({}, "-", "-"),
        ({"0.25": 1}, "0.25 s", "0.25 s"),
        ({"10": 5, "0.5": 95}, "0.5 s", "0.5 s"),
        ({"10": 6, "0.5": 94}, "0.5 s", "10 s"),
        ({"0.25": 50, "2": 50}, "0.25 s", "2 s"),
        ({"0.25": 1, "more": 1}, "0.25 s", "over 60 s"),
    ],
)
def test_the_answer_times_are_read_from_the_buckets(
    first_byte: dict[str, int], half: str, most: str
) -> None:
    at = AtRate(rate=40, slots=1, requests=100, first_byte=first_byte)
    assert (at.within(0.5), at.within(0.95)) == (half, most)


async def test_show_compares_the_rates_and_gives_the_problems_and_the_history(
    database: Sessions, capsys: pytest.CaptureFixture[str]
) -> None:
    noon = datetime(2026, 12, 27, 11, tzinfo=UTC)
    async with database.begin() as session:
        for n in range(24):
            at = noon + n * timedelta(minutes=5)
            session.add(
                FetchSlot(
                    host=EU,
                    started_at=at,
                    rate_per_minute=40,
                    requests=195,
                    statuses={"200": 195},
                    first_byte={"0.25": 100, "0.5": 95},
                )
            )
        session.add(
            FetchSlot(
                host=EU,
                started_at=noon + timedelta(hours=3),
                rate_per_minute=48,
                requests=100,
                server_errors=3,
                no_answer=2,
                refusals=1,
                pauses=4,
                first_byte={"0.5": 50, "5": 48},
            )
        )
        session.add(FetchSlot(host=DUTCH, started_at=noon, rate_per_minute=77, requests=1))
        for n in range(3):
            session.add(
                FetchIssue(
                    host=EU,
                    at=noon + timedelta(hours=3, minutes=n),
                    url=f"https://{EU}/{n}",
                    status=503 if n else None,
                    outcome="throttled" if n else "error",
                    rate_per_minute=48,
                    detail=f"reason {n}",
                )
            )
    await rates("set", EU, "48", *BY)
    await rates("note", EU, "--by", "john", "--why", "they answered")
    capsys.readouterr()

    assert await rates("show", EU, "--last", "2") == 0

    out = capsys.readouterr().out
    lines = [line.split() for line in out.splitlines()]
    assert ["40", "2.0", "4680", "39", "0", "0", "0", "0", "0.25", "s", "0.5", "s"] in lines
    assert ["48", "0.1", "100", "20", "3", "2", "4", "1", "0.5", "s", "5", "s"] in lines
    assert "77" not in {line[0] for line in lines if line}
    assert "trial: 0 of 24 hours" in out
    problems = [line for line in out.splitlines() if "reason" in line]
    assert ["reason 2" in problems[0], "reason 1" in problems[1], len(problems)] == [True, True, 2]
    assert "27 Dec 2026 15:02 CET" in problems[0]
    assert "503" in problems[0]
    assert f"https://{EU}/2" in problems[0]
    assert "3 problems, the last 2" in out
    history = out[out.index("2 changes") :]
    assert history.index("they answered") < history.index("the first step")
    assert "40 to 48" in history


async def test_show_says_so_when_nothing_is_recorded_yet(
    database: Sessions, capsys: pytest.CaptureFixture[str]
) -> None:
    assert await rates("show", DUTCH) == 0
    out = capsys.readouterr().out
    assert "no requests recorded yet" in out
    assert "no problems" in out
    assert "no changes" in out


async def test_show_keeps_the_record_of_a_portal_that_no_source_asks_any_more(
    database: Sessions, capsys: pytest.CaptureFixture[str]
) -> None:
    async with database.begin() as session:
        session.add(FetchHostEvent(host="old.example", kind="note", who="john", why="it moved"))
    assert await rates("show", "old.example") == 0
    out = capsys.readouterr().out
    assert "no source asks it" in out
    assert "it moved" in out
    assert await rates("show", "never.example") == 2
    assert "no source asks never.example" in capsys.readouterr().err


@pytest.mark.parametrize("last", ["0", "-1", "x"])
async def test_show_takes_a_whole_number_of_lines(last: str) -> None:
    with pytest.raises(SystemExit):
        await rates("show", EU, "--last", last)


async def test_the_list_shows_a_pause_half_speed_and_a_wrong_rate(
    database: Sessions, capsys: pytest.CaptureFixture[str]
) -> None:
    soon = datetime.now(UTC) + timedelta(minutes=30)
    async with database.begin() as session:
        session.add(FetchHost(host=EU, paused_until=soon, pause_reason="HTTP 503"))
        session.add(FetchHost(host=DUTCH, slow_until=soon, rate_per_minute=999))
        session.add(FetchHost(host="old.example", rate_per_minute=5))
    await rates()
    lines = {line.split()[0]: line for line in capsys.readouterr().out.splitlines()}
    assert "paused until" in lines[EU]
    assert "half speed until" in lines[DUTCH]
    assert "999" in lines[DUTCH]
    assert lines[DUTCH].split()[1] == "60"
    assert "no source asks it" in lines["old.example"]


# --- lawc discover and lawc count --------------------------------------------------------- #


@pytest.fixture
def discover(toy: RegisteredSource, toy_api: "ToyApi", monkeypatch: pytest.MonkeyPatch) -> "ToyApi":
    monkeypatch.setattr(cli, "load_registry", lambda: Registry([toy]))
    monkeypatch.setattr(cli, "discovery_transport", toy_api.transport)
    toy_api.add("A")
    return toy_api


DISCOVER = ["discover", "toy_source", "--date", "2026-01-01"]


async def test_discover_uses_the_shared_pace(database: Sessions, discover: "ToyApi") -> None:
    assert await cli.main_async(DISCOVER) == 0
    async with database() as session:
        assert await session.scalar(select(func.sum(FetchSlot.requests))) == 1


async def test_discover_asks_nothing_of_a_closed_portal(
    database: Sessions, discover: "ToyApi", capsys: pytest.CaptureFixture[str]
) -> None:
    async with database.begin() as session:
        session.add(
            FetchHost(
                host="toy.example.test",
                closed_at=datetime.now(UTC),
                closed_by="run 9",
                closed_reason="a bot check",
            )
        )
    assert await cli.main_async(DISCOVER) == 1
    assert discover.requests == []
    assert "a bot check" in capsys.readouterr().err


async def test_count_asks_nothing_of_a_closed_portal(
    database: Sessions, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[httpx2.Request] = []

    def portal(request: httpx2.Request) -> httpx2.Response:
        asked.append(request)
        return httpx2.Response(500)

    monkeypatch.setattr(cli, "discovery_transport", lambda: httpx2.MockTransport(portal))
    assert await rates("close", EU, *BY) == 0
    count = ["count", "eu_cellar", "--from", "2026-01-01", "--to", "2026-01-02"]
    assert await cli.main_async(count) == 1
    assert asked == []
    assert "is closed" in capsys.readouterr().err


async def test_a_403_to_discover_closes_the_portal(
    database: Sessions, discover: "ToyApi", monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        cli, "discovery_transport", lambda: httpx2.MockTransport(lambda _: httpx2.Response(403))
    )
    assert await cli.main_async(DISCOVER) == 1
    row = await host(database, "toy.example.test")
    assert row.closed_by == "lawc discover toy_source"


async def test_discover_without_a_database_warns_and_uses_the_start_rate(
    discover: "ToyApi", monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("LAWC_DATABASE_URL", "postgresql://nobody:x@127.0.0.1:1/none")
    get_settings.cache_clear()
    try:
        assert await cli.main_async(DISCOVER) == 0
    finally:
        get_settings.cache_clear()
    out, err = capsys.readouterr()
    assert "1 reference" in out
    assert "no database" in err
    assert "closed" in err


async def test_on_the_server_discover_never_asks_without_the_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A slow database there must not let a command ask a portal that is closed."""
    monkeypatch.setenv("LAWC_ENV", "production")
    monkeypatch.setenv("LAWC_WEB_CLIENT_IP_HEADER", "CF-Connecting-IP")
    monkeypatch.setenv("LAWC_DATABASE_URL", "postgresql://nobody:x@127.0.0.1:1/none")
    monkeypatch.setenv("LAWC_S3_ACCESS_KEY_ID", "GK" + "1" * 24)
    monkeypatch.setenv("LAWC_S3_SECRET_ACCESS_KEY", "2" * 64)
    get_settings.cache_clear()
    try:
        async with rates_cli.command_pace("lawc discover toy_source", None) as pace:
            assert isinstance(pace, SharedPace)
    finally:
        get_settings.cache_clear()


@pytest.mark.parametrize("env", ["production", None])
async def test_on_the_server_a_wrong_setting_stops_discover(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, env: str | None
) -> None:
    """A new image can need a setting that the server does not have yet. Without LAWC_ENV
    the settings count as production too."""
    monkeypatch.chdir(tmp_path)  # no `.env` here
    if env is None:
        monkeypatch.delenv("LAWC_ENV", raising=False)
    else:
        monkeypatch.setenv("LAWC_ENV", env)
    monkeypatch.delenv("LAWC_WEB_CLIENT_IP_HEADER", raising=False)
    get_settings.cache_clear()
    try:
        with pytest.raises(ValidationError):
            async with rates_cli.command_pace("lawc discover toy_source", None):
                pass
    finally:
        get_settings.cache_clear()
