"""Which chapters a daily copy asks for, once there is a complete one."""

from collections import Counter
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import httpx2
import pytest
from sqlalchemy import text

from lawc.collectors.base import SourceHttp
from lawc.collectors.registry import RegisteredSource
from lawc.collectors.uk_fca_handbook import collector
from lawc.collectors.uk_fca_handbook.collector import (
    AGAIN,
    DATED,
    NEVER,
    SLICES,
    TURN,
    FcaHandbookCollector,
    slice_of,
)
from lawc.db.models import Run
from lawc.runs.collect_only import CopyOutcome, collect
from lawc.runs.service import RunEnvironment

if TYPE_CHECKING:
    from tests.collectors.uk_fca_handbook.conftest import FcaApi

LONDON = ZoneInfo("Europe/London")
LISTS = ["get_latest_glossary", "get_all_handbook_tree", "get_all_technical_standard_tree"]
OLD = "2013-04-01"
NOT_THERE = httpx2.Response(404, json={"detail": "No provisions available"})
FROM_THE_START = datetime(2005, 1, 1, tzinfo=UTC)


def chapter(
    entity_id: str, dated: str | None = OLD, *below: dict[str, Any], name: str = "x"
) -> dict[str, Any]:
    return {
        "name": f"{entity_id} {name}",
        "type": "chapter",
        "entityId": entity_id,
        "lastmodifieddate": dated,
        "parts": list(below),
    }


def today() -> date:
    return datetime.now(LONDON).date()


def turn_in(days: int, count: int = 1) -> list[str]:
    """Made-up chapters whose turn comes that many days from today."""
    due = (today() + timedelta(days=days)).toordinal() % SLICES
    return [name for name in (f"c{n}" for n in range(500)) if slice_of(name) == due][:count]


async def days_ago(env: RunEnvironment, days: int) -> None:
    """Move every run and its answers back in time."""
    ago = {"ago": timedelta(days=days)}
    async with env.session_factory.begin() as session:
        await session.execute(
            text(
                "UPDATE run SET started_at = started_at - :ago, finished_at = finished_at - :ago, "
                "stats = jsonb_set(stats, '{copies,began}', "
                "to_jsonb((stats #>> '{copies,began}')::timestamptz - :ago))"
            ),
            ago,
        )
        await session.execute(text("UPDATE fetch_copy SET fetched_at = fetched_at - :ago"), ago)


async def asked(env: RunEnvironment, fca: RegisteredSource, api: "FcaApi", **more: Any) -> set[str]:
    """The chapters that a complete copy of today asks for."""
    api.asked = []
    outcome = await collect(env, fca, **more)
    assert outcome.complete, outcome.copies["why"]
    names = api.asked_for()
    assert set(LISTS) <= set(names) and len(set(names)) == len(names)
    return set(names) - set(LISTS)


async def counted(env: RunEnvironment, outcome: CopyOutcome) -> Any:
    async with env.session_factory() as session:
        found = (await session.get_one(Run, outcome.run.run_id)).stats["counted"]
    return {"chapters asked": found["chapters asked"]}


@pytest.fixture
def quiet(api: "FcaApi") -> "FcaApi":
    """Two chapters in each list, whose turn comes in three days, and nothing that changed."""
    one, two, three, four = turn_in(3, 4)
    api.chapters, api.standards = [chapter(one), chapter(two)], [chapter(three), chapter(four)]
    return api


async def test_the_first_copy_asks_for_every_chapter(
    env: RunEnvironment, fca: RegisteredSource, quiet: "FcaApi"
) -> None:
    assert await asked(env, fca, quiet) == set(turn_in(3, 4))


async def test_a_quiet_day_asks_for_the_lists_and_the_chapters_whose_turn_it_is(
    env: RunEnvironment, fca: RegisteredSource, quiet: "FcaApi"
) -> None:
    due = turn_in(0, 2)
    quiet.chapters.append(chapter(due[0]))
    quiet.standards.append(chapter(due[1]))
    await asked(env, fca, quiet)
    await days_ago(env, 1)
    assert await asked(env, fca, quiet) == set(due)


async def test_an_empty_standard_is_asked_every_day_unless_the_list_calls_it_revoked(
    env: RunEnvironment, fca: RegisteredSource, quiet: "FcaApi"
) -> None:
    """A revoked one has its turn once a week, and a new date in the list brings it forward."""
    gone, due, empty = (*turn_in(2, 1), *turn_in(0, 1), *turn_in(3, 5)[4:])
    quiet.standards += [
        chapter(gone, name="[revoked]"),
        chapter(due, name="[revoked]"),
        chapter(empty),
    ]
    nothing = httpx2.Response(200, json={"provision": []})
    quiet.answers |= dict.fromkeys((gone, due, empty), nothing)
    await asked(env, fca, quiet)
    await days_ago(env, 1)
    assert await asked(env, fca, quiet) == {due, empty}
    await days_ago(env, 1)
    quiet.standards[2]["lastmodifieddate"] = str(today())
    assert await asked(env, fca, quiet) == {gone, due, empty}


async def test_each_chapter_is_asked_once_in_a_week(
    env: RunEnvironment, fca: RegisteredSource, api: "FcaApi"
) -> None:
    names = [f"c{n}" for n in range(40)]
    api.chapters, api.standards = (
        [chapter(n) for n in names[:20]],
        [chapter(n) for n in names[20:]],
    )
    await asked(env, fca, api)
    seen: Counter[str] = Counter()
    for day in range(1, SLICES + 1):
        # The clock cannot move, so the days of the chapters' turns do.
        moved = {n: (slice_of(n) - day) % SLICES for n in names}
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(collector, "slice_of", lambda n, moved=moved: moved[n])
            await days_ago(env, 1)
            seen.update(await asked(env, fca, api))
    assert seen == dict.fromkeys(names, 1)


@pytest.mark.parametrize("days", [1, 9], ids=["a day", "a whole copy after a bad week"])
async def test_a_copy_in_many_turns_asks_for_the_same_chapters_once(
    env: RunEnvironment, fca: RegisteredSource, api: "FcaApi", days: int
) -> None:
    names = [f"c{n}" for n in range(14)]
    api.chapters = [chapter(name) for name in names[:7]]
    api.standards = [chapter(name) for name in names[7:]]
    await asked(env, fca, api)
    await days_ago(env, days)
    due = names if days > SLICES else [n for n in names if slice_of(n) == today().toordinal() % 7]
    api.asked = []
    for _ in due:  # a turn of no time gets one document, and the glossary is one more
        outcome = await collect(env, fca, turn=timedelta(0))
        assert outcome.gave_way, outcome.copies["why"]
    assert (await collect(env, fca, turn=timedelta(0))).complete
    of_chapters = [name for name in api.asked_for() if name not in LISTS]
    assert sorted(of_chapters) == sorted(due)


async def test_chapters_that_are_not_there_do_not_fill_every_turn(
    env: RunEnvironment, fca: RegisteredSource, quiet: "FcaApi"
) -> None:
    """A 404 is asked again by a run that goes on, as it can be a fault of the API, and some 23
    chapters always answer so. Not by the next turn of the same copy."""
    gone, there = turn_in(3, 2)
    quiet.answers |= {gone: NOT_THERE}
    quiet.asked = []
    outcome = await collect(env, fca, turn=timedelta(0))
    while outcome.gave_way:
        assert quiet.asked_for().count(gone) <= 1
        outcome = await collect(env, fca, turn=timedelta(0))
    assert outcome.complete
    assert (quiet.asked_for().count(gone), quiet.asked_for().count(there)) == (1, 1)
    async with env.session_factory() as session:
        made = (await session.get_one(Run, outcome.run.run_id)).stats["copies"]
    assert list(made["ask_again"]) == [gone]


async def test_after_a_turn_over_midnight_the_slice_is_that_of_today(
    env: RunEnvironment, fca: RegisteredSource, quiet: "FcaApi"
) -> None:
    yesterdays, todays = turn_in(-1, 2), turn_in(0, 2)
    quiet.chapters = [chapter(name) for name in yesterdays]
    quiet.standards = [chapter(name) for name in todays]
    await asked(env, fca, quiet)
    await days_ago(env, 2)
    gave = await collect(env, fca, turn=timedelta(0))
    assert gave.gave_way
    async with env.session_factory.begin() as session:  # its answers stay of today
        await session.execute(
            text(
                "UPDATE run SET started_at = started_at - interval '1 day', stats = jsonb_set("
                "stats, '{copies,began}', to_jsonb((stats #>> '{copies,began}')::timestamptz - "
                "interval '1 day')) WHERE id = :run"
            ),
            {"run": gave.run.run_id},
        )
    quiet.asked = []
    outcome = await collect(env, fca)
    assert outcome.complete and outcome.copies["goes_on_from"] == [gave.run.run_id]
    assert {name for name in quiet.asked_for() if name not in LISTS} == set(todays)


async def test_a_new_date_a_new_chapter_and_a_date_below_are_asked(
    env: RunEnvironment, fca: RegisteredSource, quiet: "FcaApi"
) -> None:
    changed, above, new = turn_in(2, 3)
    section = chapter("section") | {"type": "section"}
    quiet.chapters += [chapter(changed), chapter(above, OLD, section)]
    await asked(env, fca, quiet)
    await days_ago(env, 1)
    now = str(today())
    quiet.chapters[2]["lastmodifieddate"] = section["lastmodifieddate"] = now
    quiet.standards.append(chapter(new))
    assert await asked(env, fca, quiet) == {changed, above, new}


async def test_a_chapter_that_is_not_there_is_asked_every_day(
    env: RunEnvironment, fca: RegisteredSource, quiet: "FcaApi"
) -> None:
    """Also one that had a text before: the API can be wrong for a day."""
    never, now_and_then = quiet.chapters[0]["entityId"], quiet.chapters[1]["entityId"]
    quiet.answers[never] = NOT_THERE
    await asked(env, fca, quiet)
    await days_ago(env, 1)
    quiet.answers[now_and_then] = NOT_THERE
    assert await asked(env, fca, quiet, since=FROM_THE_START) >= {never, now_and_then}
    await days_ago(env, 1)
    del quiet.answers[now_and_then]
    assert await asked(env, fca, quiet) == {never, now_and_then}


async def test_a_copy_from_the_start_asks_for_everything_and_is_complete(
    env: RunEnvironment, fca: RegisteredSource, quiet: "FcaApi"
) -> None:
    """`lawc run uk_fca_handbook --since 2005-01-01`, by hand."""
    await asked(env, fca, quiet)
    await days_ago(env, 1)
    assert await asked(env, fca, quiet, since=FROM_THE_START) == set(turn_in(3, 4))


async def test_a_turn_in_a_copy_that_was_not_complete_does_not_count(
    env: RunEnvironment,
    fca: RegisteredSource,
    quiet: "FcaApi",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The next day asks again for the chapters of that turn."""
    turn = turn_in(0)[0]
    quiet.chapters.append(chapter(turn))
    await asked(env, fca, quiet)
    await days_ago(env, 7)
    quiet.answers["get_latest_glossary"] = NOT_THERE
    quiet.asked = []
    assert not (await collect(env, fca)).complete
    assert turn in quiet.asked_for()
    await days_ago(env, 1)
    del quiet.answers["get_latest_glossary"]
    monkeypatch.setattr(collector, "slice_of", lambda _: -1)  # nobody's turn
    assert turn in await asked(env, fca, quiet)


async def test_the_run_says_why_each_chapter_was_asked(
    env: RunEnvironment, fca: RegisteredSource, quiet: "FcaApi"
) -> None:
    turn = turn_in(0)[0]
    quiet.chapters.append(chapter(turn))
    first = await collect(env, fca)
    assert await counted(env, first) == {"chapters asked": {NEVER: 5}}
    await days_ago(env, 1)
    quiet.standards[0]["lastmodifieddate"] = str(today())
    second = await collect(env, fca)
    assert await counted(env, second) == {"chapters asked": {DATED: 1, TURN: 1}}


# --- the rule by itself ------------------------------------------------------------------- #

TEXT_ON = datetime(2027, 7, 1, 12, tzinfo=UTC)


def why(
    fca: RegisteredSource,
    dated: date | None = date(2013, 4, 1),
    *,
    began: datetime,
    since: datetime | None = None,
    again: bool = False,
    last: datetime | None = TEXT_ON,
) -> str | None:
    http = SourceHttp.offline()
    http.copy_began = began
    asks = FcaHandbookCollector(fca.config, http)
    before = {"prin1": ""} if again else {}
    return asks._due("prin1", dated, last, since or began - timedelta(days=2), before)


def turn_after(day: date) -> datetime:
    """Noon in London on the next day on which it is the turn of `prin1`."""
    days = (slice_of("prin1") - day.toordinal()) % SLICES or SLICES
    return datetime(day.year, day.month, day.day, 12, tzinfo=LONDON) + timedelta(days=days)


def test_a_date_counts_when_it_is_up_to_a_week_older_than_our_text(fca: RegisteredSource) -> None:
    other = turn_after(TEXT_ON.date()) + timedelta(days=1)
    began = other if other - TEXT_ON < timedelta(days=7) else other - timedelta(days=2)
    assert why(fca, date(2027, 6, 24), began=began) == DATED
    assert why(fca, date(2027, 6, 23), began=began) is None
    assert why(fca, None, began=began) == DATED
    assert why(fca, began=began, again=True) == AGAIN
    assert why(fca, began=began, last=None) == NEVER
    assert why(fca, began=began, since=FROM_THE_START) == DATED


def test_the_turn_goes_by_the_day_in_london_on_which_the_copy_began(fca: RegisteredSource) -> None:
    """In summer that day begins at 23:00 UTC."""
    noon = turn_after(TEXT_ON.date())
    first = noon.replace(hour=0, minute=5)
    assert first.astimezone(UTC).date() != first.date()
    assert why(fca, began=first.astimezone(UTC)) == TURN
    assert why(fca, began=(first - timedelta(minutes=10)).astimezone(UTC)) is None


def test_a_chapter_that_missed_its_turn_is_asked_from_the_eighth_day(
    fca: RegisteredSource,
) -> None:
    text_on = turn_after(TEXT_ON.date()) + timedelta(days=1)
    asked_on = [
        day for day in range(1, 12) if why(fca, began=text_on + timedelta(days=day), last=text_on)
    ]
    assert asked_on == [6, 8, 9, 10, 11]
