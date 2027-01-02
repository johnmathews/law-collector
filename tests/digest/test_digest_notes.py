"""`lawc notes`: who repairs an open problem, and when that goes live."""

import argparse
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lawc import cli
from lawc.collectors.registry import RegisteredSource, Registry
from lawc.config import Settings
from lawc.db.models import Run, RunKind, RunStatus, RunVerdict, Source
from lawc.digest.collect import read_notes
from lawc.digest.facts import DAILY, Facts, MissingDocument, NoteFact, Why
from lawc.digest.names import Named
from lawc.digest.notes import MOST, NoteRefusedError, Notes, _id_of, go_live
from lawc.digest.problems import Problem, problems
from lawc.digest.render import html, text
from lawc.digest.view import build

if TYPE_CHECKING:
    from tests.digest.digest_helpers import AT, HOUR, alert, facts, run
else:  # pytest puts this folder on the path, not the repository
    from digest_helpers import AT, HOUR, alert, facts, run

Sessions = async_sessionmaker[AsyncSession]
DAY = timedelta(days=1)
V = RunVerdict


def _lost(name: str = "stcrt-1", why: Why = Why.TOO_LARGE, **more: Any) -> MissingDocument:
    return MissingDocument("daily", name, AT - 20 * HOUR, why, **more)


def _note(about: str = "stcrt-1", said: float = 2, **more: Any) -> NoteFact:
    values = {"who": "Session topics", "what": "We change our reader."} | more
    return NoteFact("daily", about, said=AT - said * HOUR, **values)


def _only(*notes: NoteFact, missing: tuple[MissingDocument, ...] = (_lost(),)) -> Problem:
    (problem,) = problems(facts(missing=missing, notes=notes))
    return problem


# --- what the email says ------------------------------------------------------------ #


def test_a_note_about_removed_passages_goes_before_what_the_email_says_of_them() -> None:
    lost = (_lost(why=Why.REMOVED),)
    assert _only(missing=lost).now.startswith("Our reader can show them now.")
    problem = _only(_note("removed"), missing=lost)
    assert problem.now == "We change our reader. Then the document comes in."
    assert problem.repair.startswith("Session topics works on the repair.")


def test_a_fault_of_ours_without_a_note_needs_the_owner() -> None:
    problem = _only()
    assert problem.needs and problem.now == "Nothing by itself. No repair is planned yet."


@pytest.mark.parametrize(
    ("live", "said", "needs"),
    [
        (None, "Nothing. Session topics works on the repair. No go-live is planned yet.", False),
        (
            AT + 2 * HOUR,
            "Nothing. Session topics works on the repair. Go-live planned: today, 13:00 CET.",
            False,
        ),
        (
            (AT + DAY).astimezone(UTC),
            "Nothing. Session topics works on the repair. Go-live planned: Wed 30 Dec, 11:00 CET.",
            False,
        ),
        (
            date(2026, 12, 29),
            "Nothing. Session topics works on the repair. Go-live planned: today.",
            False,
        ),
        (
            date(2026, 12, 30),
            "Nothing. Session topics works on the repair. Go-live planned: Wed 30 Dec.",
            False,
        ),
        (
            AT - HOUR,
            "Nothing. Session topics works on the repair. The go-live was planned for today, 10:00 "
            "CET, and the problem is still there.",
            False,
        ),
        (
            date(2026, 12, 28),  # over since 11 hours
            "Nothing. Session topics works on the repair. The go-live was planned for Mon 28 Dec, "
            "and the problem is still there.",
            False,
        ),
        (
            AT - DAY,
            "Ask why it is not solved yet. Session topics works on the repair. The go-live was "
            "planned for Mon 28 Dec, 11:00 CET, and the problem is still there.",
            True,
        ),
        (
            date(2026, 12, 27),
            "Ask why it is not solved yet. Session topics works on the repair. The go-live was "
            "planned for Sun 27 Dec, and the problem is still there.",
            True,
        ),
    ],
)
def test_what_you_do_names_who_repairs_it_and_when(
    live: datetime | date | None, said: str, needs: bool
) -> None:
    found = facts(missing=(_lost(),), notes=(_note(live=live),))
    email = build(found)
    (item,) = email.needs + email.others
    assert item.you == said and item.red is needs
    assert item.now == "We change our reader. Then the document comes in."
    assert said in html(email) and said in " ".join(text(email).split())
    assert ("needs you" in email.title) is needs


def test_a_note_ends_with_its_problem() -> None:
    came = _only(_note(), missing=(_lost(arrived=AT - HOUR),))
    assert came.resolved and not came.repair


def test_a_note_about_an_earlier_failure_says_nothing_of_a_new_one() -> None:
    assert _only(_note(said=30)).needs


def test_a_note_about_one_document_leaves_the_others_alone() -> None:
    both = (_lost(), _lost("stcrt-2"))
    found = problems(facts(missing=both, notes=(_note(),)))
    assert [(p.needs, [a.named.name for a in p.about]) for p in found] == [
        (True, ["stcrt-2"]),
        (False, ["stcrt-1"]),
    ]


def test_a_law_has_one_note_for_all_its_versions() -> None:
    missing = tuple(_lost(f"law-1_{number}", law="law-1") for number in range(2))
    assert not _only(_note("law-1"), missing=missing).needs
    # One of a version is not enough: the other has none.
    assert _only(_note("law-1_0"), missing=missing).needs


def test_a_note_about_a_cause_is_for_each_document_with_it() -> None:
    both = (_lost(), _lost("stcrt-2"))
    problem = _only(_note("too_large", said=30), missing=both)  # said before they failed
    assert not problem.needs and problem.now.endswith("Then the documents come in.")
    assert _only(_note("removed"), missing=both).needs
    other = MissingDocument("eu", "a", AT - HOUR, Why.TOO_LARGE)
    assert _only(_note("too_large"), missing=(other,)).needs  # another source


def test_a_note_about_a_cause_does_not_cover_what_fails_after_the_repair() -> None:
    live = AT - 21 * HOUR
    assert not _only(_note("too_large", said=40, live=live + 2 * HOUR)).needs
    after = _only(_note("too_large", said=40, live=live))
    assert after.needs and not after.repair


def test_the_note_about_a_document_goes_before_the_one_about_its_cause() -> None:
    cause = _note("too_large", said=1, who="Session other")
    assert "Session topics" in _only(cause, _note()).repair


def test_a_daily_run_can_have_a_note() -> None:
    failed = run(1, V.QUARANTINED, 4, reason="it got 0 documents")
    (without,) = problems(facts(failed))
    assert without.needs and without.command
    (problem,) = problems(facts(failed, notes=(_note(DAILY),)))
    assert not problem.needs and not problem.command and not problem.other
    assert problem.now == "We change our reader."
    # Its alert adds no second line.
    stale = alert("source stale", 3, source="daily")
    assert len(problems(facts(failed, notes=(_note(DAILY),), alerts=(stale,)))) == 1


def test_no_note_hides_what_only_the_owner_can_do() -> None:
    held = run(52, V.HELD, 4, reason="5 of 37 documents are unverified")
    (problem,) = problems(facts(held, notes=(_note(DAILY),)))
    assert problem.needs and "release" in problem.command and not problem.repair


def test_the_words_of_a_note_are_text_and_not_html() -> None:
    note = _note(who="<b>Ann</b>", what="A & B <script>.")
    page = html(build(facts(missing=(_lost(),), notes=(note,))))
    assert "<script>" not in page and "&lt;b&gt;Ann&lt;/b&gt;" in page and "A &amp; B" in page


# --- the command -------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("value", "why"),
    [
        ("2026-12-28", "is over"),
        ("2026-12-29T10:59+01:00", "is over"),
        ("2026-12-29T13:00", "has no zone"),
        ("tomorrow", "is not a day such as"),
        ("2026-13-01", "is not a day such as"),
    ],
)
def test_a_go_live_that_cannot_be_right_is_refused(value: str, why: str) -> None:
    with pytest.raises(NoteRefusedError, match=why):
        go_live(value, AT)


def test_a_go_live_is_a_time_with_a_zone_or_a_day() -> None:
    assert go_live("2026-12-29T12:30+00:00", AT) == AT + 2.5 * HOUR
    assert go_live("2026-12-29", AT) == date(2026, 12, 29)


def test_a_law_with_an_id_for_machines_goes_by_its_number() -> None:
    law = _lost("x", law="uuid-1", named=Named("Regulation (EC) No 396/2005 (32005R0396)"))
    found = facts(missing=(law,))
    assert _id_of(found, "daily", "32005R0396") == "uuid-1"
    assert _id_of(found, "daily", "32005R") == "32005R"
    twice = facts(missing=(law, replace(law, document="y", law="uuid-2")))
    assert _id_of(twice, "daily", "32005R0396") == "32005R0396"


@pytest.fixture
async def notes(sessions: Sessions, source: RegisteredSource) -> Notes:
    """A published run that could not read one document, and a later one that did not get it."""
    async with sessions.begin() as session:
        row = Source(key="daily", name="daily", jurisdiction="nl")
        session.add(row)
        await session.flush()
        reason = "stcrt-1: <Lid wijzigactie='verwijder'> is not read yet"
        failed = {"native_id": "stcrt-1", "stage": "parse", "reason": reason}
        session.add(
            Run(
                source_id=row.id,
                kind=RunKind.SCHEDULED,
                status=RunStatus.SUCCEEDED,
                verdict=V.PUBLISHABLE,
                started_at=AT - 4 * HOUR,
                finished_at=AT - 4 * HOUR,
                stats={"failed_documents": [failed]},
                failed_count=1,
            )
        )
    return Notes(sessions, [source], clock=lambda: AT)


WORDS = {"who": "Session topics", "what": "We change our reader", "live": "2026-12-30"}


async def test_a_note_is_written_shown_and_taken_away(notes: Notes) -> None:
    words = await notes.add("daily", "stcrt-1", **WORDS, dry_run=True)
    assert "Go-live planned: Wed 30 Dec." in " ".join(words.split())
    assert await notes.every() == []  # a dry run writes nothing
    assert await notes.add("daily", "stcrt-1", **WORDS, dry_run=False) == words
    ((note, _, shown),) = await notes.every()
    assert shown and note.live == date(2026, 12, 30) and note.what == "We change our reader."
    # Another about the same takes its place, with a time in place of the day.
    later = WORDS | {"live": "2026-12-30T13:00+01:00"}
    await notes.add("daily", "stcrt-1", **later, dry_run=False)
    ((note, _, _),) = await notes.every()
    assert note.live == AT + DAY + 2 * HOUR
    with pytest.raises(NoteRefusedError, match=r"has no note about x\. It has: stcrt-1"):
        await notes.remove("daily", "x")
    await notes.remove("daily", "stcrt-1")
    assert await notes.every() == []


async def test_the_same_note_can_be_said_again(notes: Notes) -> None:
    first = await notes.add("daily", "removed", **WORDS, dry_run=False)
    assert await notes.add("daily", "removed", **WORDS, dry_run=False) == first


@pytest.mark.parametrize(
    ("key", "about", "more", "why"),
    [
        ("nope", "stcrt-1", {}, "no source 'nope'. The sources are daily"),
        ("daily", "stcrt-2", {}, "stcrt-2 is not missing now. Of daily these are:\n  stcrt-1"),
        ("daily", "too_large", {}, "nothing is missing for 'too_large' now"),
        ("daily", DAILY, {}, "the daily run of daily has no open problem"),
        ("daily", "stcrt-1", {"who": " "}, "--who is empty"),
        ("daily", "stcrt-1", {"what": "x" * (MOST + 1)}, "--what has 301 characters"),
        ("daily", "stcrt-1", {"live": "2026-12-30T13:00"}, "has no zone"),
    ],
)
async def test_a_note_that_cannot_be_checked_is_refused(
    notes: Notes, key: str, about: str, more: dict[str, str], why: str
) -> None:
    with pytest.raises(NoteRefusedError) as refused:
        await notes.add(key, about, **(WORDS | more), dry_run=False)
    assert why in str(refused.value)
    assert await notes.every() == []


async def test_nothing_missing_is_said_so(sessions: Sessions, source: RegisteredSource) -> None:
    empty = Notes(sessions, [source], clock=lambda: AT)
    with pytest.raises(NoteRefusedError, match="no document of daily is missing now"):
        await empty.add("daily", "stcrt-1", **WORDS, dry_run=False)
    with pytest.raises(NoteRefusedError, match="It has: none"):
        await empty.remove("daily", "stcrt-1")


async def test_the_command(
    notes: Notes,
    source: RegisteredSource,
    fresh_database_url: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Through `lawc` itself, with the real clock."""
    settings = Settings(_env_file=None, database_url=fresh_database_url)
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(cli, "load_registry", lambda: Registry([source]))

    async def lawc(*words: str) -> tuple[int, str, str]:
        args: argparse.Namespace = cli._parser().parse_args(["notes", *words])
        code = await cli._dispatch(args)
        said = capsys.readouterr()
        return code, said.out, said.err

    add = ("add", "daily", "stcrt-1", "--who", "Ann", "--what", "We change it.")
    code, out, _ = await lawc(*add, "--dry-run")
    assert code == 0 and "Ann works on the repair." in out and "nothing is written" in out
    assert await lawc("list") == (0, "", "")
    for live, words in (
        ((), "no go-live planned"),
        (("--live", "2999-01-02"), "go-live 2999-01-02."),
        (("--live", "2999-01-02T12:00+00:00"), "go-live 2999-01-02 13:00 CET"),
    ):
        code, out, _ = await lawc(*add, *live)
        assert code == 0 and out.endswith("\nwritten\n")
        code, out, _ = await lawc("list")
        assert code == 0 and "daily, stcrt-1: shown" in out and words in out
    code, _, err = await lawc(*add, "--live", "2020-01-01")
    assert code == 2 and "is over" in err
    assert (await lawc("remove", "daily", "stcrt-1"))[:2] == (0, "removed\n")


async def test_a_law_is_named_by_its_number_in_every_command(
    sessions: Sessions,
    source: RegisteredSource,
    fresh_database_url: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The id of an EU law is for machines: nobody has to type it."""
    law = "b52403d1-f4aa-11f1-a9c0-01aa75ed71a1"
    async with sessions.begin() as session:
        session.add(Source(key="daily", name="daily", jurisdiction="nl"))
    lost = _lost(f"{law}.nl", law=law, named=Named("Regulation (EC) No 396/2005 (32005R0396)"))

    async def read(_: Notes, now: datetime) -> Facts:
        async with sessions() as session:
            return facts(missing=(lost,), notes=await read_notes(session, ["daily"], now))

    monkeypatch.setattr(Notes, "_facts", read)
    settings = Settings(_env_file=None, database_url=fresh_database_url)
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(cli, "load_registry", lambda: Registry([source]))

    async def lawc(*words: str) -> str:
        assert await cli._dispatch(cli._parser().parse_args(["notes", *words])) == 0
        return capsys.readouterr().out

    added = await lawc("add", "daily", "32005R0396", "--who", "Ann", "--what", "We change it.")
    assert "Ann works on the repair." in added
    listed = await lawc("list")
    assert "Regulation (EC) No 396/2005 (32005R0396): shown" in listed and law in listed
    await lawc("remove", "daily", "32005R0396")
    assert await lawc("list") == ""
