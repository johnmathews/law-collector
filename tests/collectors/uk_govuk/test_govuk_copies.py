"""One day's copy of GOV.UK, through `lawc.runs.collect_only.collect`.

docs/sources/uk-govuk.md §4. The portal is made up (`conftest.py`).
"""

import hashlib
import logging
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta, tzinfo
from functools import partial
from typing import TYPE_CHECKING, Any, Self
from zoneinfo import ZoneInfo

import httpx2
import pytest
from sqlalchemy import func, select, text

from lawc.collectors.base import SourceHttp
from lawc.collectors.registry import RegisteredSource
from lawc.collectors.source_config import LeftOut
from lawc.collectors.uk_govuk import collector
from lawc.db.models import Run, Work
from lawc.db.models.copies import FetchCopy
from lawc.db.models.staging import StagedItem
from lawc.fetch import Fetcher, ManualClock
from lawc.runs.collect_only import CopyOutcome, collect
from lawc.runs.copies import copies_of, last_answers, to_ask_again
from lawc.runs.read_copies import CopiedAnswers, as_copied
from lawc.runs.service import RunEnvironment

if TYPE_CHECKING:
    from tests.collectors.uk_govuk.govuk_portal import (
        FEWEST,
        GUIDANCE,
        LONG_AGO,
        MANUAL,
        NOW,
        OLD,
        PAGE,
        SECTIONS,
        TYPE,
        WHOLE,
        GovUk,
        html,
        not_there,
        pdf,
        redirect,
    )
else:  # pytest puts this folder on the path, not the repository
    from govuk_portal import (
        FEWEST,
        GUIDANCE,
        LONG_AGO,
        MANUAL,
        NOW,
        OLD,
        PAGE,
        SECTIONS,
        TYPE,
        WHOLE,
        GovUk,
        html,
        not_there,
        pdf,
        redirect,
    )

LONDON = ZoneInfo("Europe/London")
CONTENT = "https://www.gov.uk/api/content"


class KilledError(BaseException):
    """Ends a run as a killed process does."""


async def rows(env: RunEnvironment, outcome: CopyOutcome) -> list[FetchCopy]:
    query = select(FetchCopy).where(FetchCopy.run_id == outcome.run.run_id)
    async with env.session_factory() as session:
        return list(await session.scalars(query))


async def stats(env: RunEnvironment, outcome: CopyOutcome) -> dict[str, Any]:
    async with env.session_factory() as session:
        return (await session.get_one(Run, outcome.run.run_id)).stats


async def days_ago(env: RunEnvironment, days: float) -> None:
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


def slice_of(path: str) -> int:
    return int.from_bytes(hashlib.sha256(path.encode()).digest()[:8]) % 30


def todays_slice(at: datetime) -> int:
    return at.astimezone(LONDON).date().toordinal() % 30


def paths_in(slices: set[int], count: int, name: str = "slow") -> list[str]:
    """Made-up addresses whose turn in the slow pass comes on one of these days."""
    found = (f"{MANUAL}/{name}{n}" for n in range(10_000))
    chosen = [path for path in found if slice_of(path) in slices]
    return chosen[:count]


@pytest.fixture
def quiet(api: GovUk) -> GovUk:
    """A portal where only the manual changes, and no turn of the slow pass is today's: the
    documents that the other tests know by name would be asked on some days and not on others."""
    others = set(range(30)) - {(todays_slice(NOW) + n) % 30 for n in range(-5, 2)}
    api.documents = {MANUAL: api.documents[MANUAL]}
    for path in paths_in(others, 4, "quiet"):
        api.add(path)
    api.add(paths_in(others, 1, "old")[0], "statutory_guidance", withdrawn=True)
    return api


# --- a first copy ------------------------------------------------------------------------------ #


async def test_a_first_copy_is_whole_and_publishes_nothing(
    env: RunEnvironment, govuk: RegisteredSource, api: GovUk
) -> None:
    """Without a `--since`: its start lies before GOV.UK."""
    outcome = await collect(env, govuk)
    assert outcome.complete, outcome.copies["why"]
    assert outcome.run.since is not None
    assert outcome.run.since.year < 2012
    assert api.asked == WHOLE
    found = await rows(env, outcome)
    assert len(found) == len(WHOLE) + len(api.lists) == len(WHOLE) + 1
    assert all(row.raw_sha256 is not None for row in found)
    async with env.session_factory() as session:
        for model in (StagedItem, Work):
            assert await session.scalar(select(func.count()).select_from(model)) == 0


async def test_what_the_search_is_asked(
    env: RunEnvironment, govuk: RegisteredSource, api: GovUk
) -> None:
    await collect(env, govuk)
    [url] = api.lists
    assert url.params.multi_items() == [
        ("count", "6"),
        ("start", "0"),
        *[(f"filter_{TYPE}[]", name) for name in FEWEST],
        ("order", "public_timestamp"),
        ("debug", "include_withdrawn"),
        ("fields", f"link,updated_at,{TYPE},is_withdrawn"),
    ]
    assert api.accepts == {"application/json"}


async def test_the_list_is_read_in_pages_that_overlap(
    env: RunEnvironment, govuk: RegisteredSource, api: GovUk
) -> None:
    for n in range(5):
        api.add(f"{MANUAL}/more{n}")
    outcome = await collect(env, govuk)
    assert outcome.complete
    assert [url.params["start"] for url in api.lists] == ["0", "4", "8"]  # of 11
    assert len(api.asked) == len(set(api.asked)) == len(WHOLE) + 5


# --- the days after it ------------------------------------------------------------------------- #


async def test_the_next_day_asks_what_changed_and_a_slice_of_the_rest(
    env: RunEnvironment, govuk: RegisteredSource, quiet: GovUk
) -> None:
    since = NOW - timedelta(days=1, hours=6)
    today = todays_slice(NOW)
    slow, later = paths_in({today}, 2), paths_in({(today + 15) % 30}, 2)
    for path in [*later, *slow]:
        quiet.add(path)
    # A small edit: the date that readers see does not move.
    edited = quiet.add(later[0], updated=NOW - timedelta(hours=2))
    first = await collect(env, govuk)
    assert first.complete
    assert {*later, *slow} <= set(quiet.asked)
    await days_ago(env, 1)
    quiet.asked.clear()

    second = await collect(env, govuk)
    assert second.complete, second.copies["why"]
    assert quiet.asked == [MANUAL, edited.path, *slow]  # what changed comes first
    assert second.run.since is not None
    assert abs(second.run.since - since) < timedelta(hours=1)


async def get_at(get: Any, came: datetime, url: str, **more: Any) -> Any:
    """The answer, as if it came at another moment."""
    answer = await get(url, **more)
    return replace(answer, result=replace(answer.result, fetched_at=came))


@pytest.mark.parametrize("stuck", [False, True])
async def test_thirty_days_ask_everything_once(
    env: RunEnvironment, govuk: RegisteredSource, api: GovUk, *, stuck: bool
) -> None:
    """Also when no copy is complete, as one file fails every day: then the start stands still."""
    api.documents = {f"{MANUAL}/n{n}": api.add(f"{MANUAL}/n{n}") for n in range(40)}
    start = datetime(2027, 3, 1, 10, tzinfo=UTC)
    asked = []

    async def had() -> dict[str, datetime]:
        return dict.fromkeys((CONTENT + path for path in api.documents), start)

    async with Fetcher(
        govuk.config.host_policies(),
        env.blobstore,
        transport=env.transport,
        clock=ManualClock(),
    ) as fetcher:
        for day in range(30):
            made = govuk.create(SourceHttp(fetcher, env.blobstore))
            made.http.last_answers = had
            came = start + timedelta(days=day)
            made.http.get = partial(get_at, made.http.get, came)  # type: ignore[method-assign]
            since = start if stuck else came - timedelta(days=1)
            asked += [ref.native_id async for ref in made.discover(since)]
    assert sorted(asked) == sorted(api.documents)


def test_the_slices_are_the_same_in_every_process_and_go_by_the_london_day() -> None:
    assert collector.slice_of("/hmrc-internal-manuals/capital-gains-manual/cg56466") == SLICE_CG
    assert collector.slice_of("/guidance/vat-guide-notice-700") == SLICE_VAT
    before = collector.due_slice(datetime(2027, 7, 1, 22, 59, tzinfo=UTC))
    after = collector.due_slice(datetime(2027, 7, 1, 23, 1, tzinfo=UTC))  # 2 July in London
    assert before == date(2027, 7, 1).toordinal() % 30
    assert after == (before + 1) % 30


SLICE_CG, SLICE_VAT = 4, 1


async def a_day_later(env: RunEnvironment, source: RegisteredSource, api: GovUk) -> None:
    """A whole copy of yesterday, and one document that changed since."""
    assert (await collect(env, source)).complete
    await days_ago(env, 1)
    api.documents[MANUAL].updated = datetime.now(UTC)
    api.asked.clear()


async def test_what_changed_since_the_start_is_asked(
    env: RunEnvironment, govuk: RegisteredSource, quiet: GovUk
) -> None:
    """Whatever zone the search gives a time in, and by London's without one. A person can give
    an earlier start."""
    now = datetime.now(UTC)
    day = timedelta(days=1)
    at = datetime(now.year - 1, 7, 1, tzinfo=LONDON)  # in summer time, 23:00 UTC the day before
    others = {(todays_slice(NOW) + 15) % 30}
    on, before, bare, bare_before = paths_in(others, 4, "edge")
    for path in (on, before, bare, bare_before):
        quiet.add(path, updated=at - day)
    await a_day_later(env, govuk, quiet)
    quiet.documents[on].listed_updated = at.astimezone(ZoneInfo("Asia/Tokyo"))
    quiet.documents[before].listed_updated = at - timedelta(seconds=1)
    quiet.documents[bare].listed_updated = at.replace(tzinfo=None) + timedelta(minutes=5)
    quiet.documents[bare_before].listed_updated = at.replace(tzinfo=None) - timedelta(minutes=5)
    for document in quiet.documents.values():
        if document.path not in (on, before, bare, bare_before, MANUAL):
            document.updated = at - day
    await collect(env, govuk, since=at)
    slow = [path for path in quiet.asked if slice_of(path) == todays_slice(NOW)]
    assert sorted(set(quiet.asked) - set(slow)) == sorted([MANUAL, on, bare])


async def test_a_document_without_a_date_is_asked_every_day(
    env: RunEnvironment, govuk: RegisteredSource, quiet: GovUk, caplog: pytest.LogCaptureFixture
) -> None:
    path = next(path for path in quiet.documents if path != MANUAL)

    def undated(number: int, start: int, page: dict[str, Any]) -> Any:
        for row in page["results"]:
            if row["link"] == path:
                row["updated_at"] = None
        return page

    quiet.pages = undated
    await a_day_later(env, govuk, quiet)
    await collect(env, govuk)
    assert quiet.asked == [MANUAL, path]
    assert "1 document without a date" in caplog.text


# --- what a day's list does not know ------------------------------------------------------------ #


DAY = timedelta(days=1)


@pytest.mark.parametrize("late", [timedelta(minutes=26), timedelta(hours=10), 9 * DAY])
async def test_a_change_that_the_list_names_late_is_asked_when_it_appears(
    env: RunEnvironment, govuk: RegisteredSource, quiet: GovUk, late: timedelta
) -> None:
    """Newer ones were listed before it, so neither the start of a run nor the newest time of a
    list tells. Only the time of our own last answer does."""
    [path] = paths_in({(todays_slice(NOW) + 15) % 30}, 1, "late")
    quiet.add(path)
    assert (await collect(env, govuk)).complete
    await days_ago(env, (late + DAY) / DAY)
    quiet.documents[path].updated = datetime.now(UTC) - late
    quiet.documents[path].listed_updated = LONG_AGO
    quiet.documents[MANUAL].updated = datetime.now(UTC)
    quiet.asked.clear()
    assert (await collect(env, govuk)).complete  # the list is whole, and it has newer ones
    assert path not in quiet.asked

    await days_ago(env, 1)
    quiet.documents[path].updated -= DAY
    quiet.documents[path].listed_updated = None
    quiet.documents[MANUAL].updated = datetime.now(UTC)
    quiet.asked.clear()
    assert (await collect(env, govuk)).complete
    assert quiet.asked == [MANUAL, path]
    await days_ago(env, 1)
    quiet.documents[path].updated -= DAY
    quiet.asked.clear()
    assert (await collect(env, govuk)).complete
    assert path not in quiet.asked  # once


@pytest.mark.parametrize("first", [True, False], ids=["first copy", "days later"])
@pytest.mark.parametrize(
    ("count", "listed", "gap"),
    [(21, 10 / 24, True), (20, 10 / 24, False), (21, 6.9, True), (21, 7.1, False)],
)
async def test_many_answers_from_before_the_change_that_the_list_names_are_a_gap(
    env: RunEnvironment,
    govuk: RegisteredSource,
    quiet: GovUk,
    *,
    first: bool,
    count: int,
    listed: float,
    gap: bool,
) -> None:
    """Our answer came after the change, so no later day would ask for it. Of a change of long ago
    there is no newer text to wait for: the list and the document disagree."""
    old = paths_in({(todays_slice(NOW) + n) % 30 for n in range(10, 20)}, count, "stale")
    for path in old:
        quiet.add(path)
    if not first:
        assert (await collect(env, govuk)).complete
        await days_ago(env, 10)
        quiet.asked.clear()
    quiet.documents[MANUAL].updated = datetime.now(UTC)
    for path in old:
        quiet.documents[path].listed_updated = datetime.now(UTC) - listed * DAY
    outcome = await collect(env, govuk)
    assert set(old) <= set(quiet.asked)
    if not gap:
        assert outcome.complete, outcome.copies["why"]
        return
    why = f"21 answers are older than the change that the list names: {old[0]}, {old[1]}, "
    assert reasons(outcome).startswith(why)

    # The next try of the day asks for these alone, and the day after it for none.
    for path in old:
        quiet.documents[path].updated = datetime.now(UTC) - listed * DAY
        quiet.documents[path].listed_updated = None
    quiet.asked.clear()
    assert (await collect(env, govuk)).complete
    assert sorted(quiet.asked) == sorted(old)


async def test_a_change_between_two_parts_of_a_first_copy_is_asked_in_the_second(
    env: RunEnvironment, govuk: RegisteredSource, quiet: GovUk
) -> None:
    """The first part has the text from before it, and that answer is older than the change."""
    [path] = paths_in({(todays_slice(NOW) + 15) % 30}, 1, "between")
    quiet.add(path)
    last = next(iter(quiet.documents))
    quiet.documents[last].updated = datetime.now(UTC)
    quiet.answers[last] = httpx2.Response(200, json={"error": "later"})
    part = await collect(env, govuk)
    assert not part.complete
    await days_ago(env, 1)
    quiet.answers.clear()
    quiet.asked.clear()
    quiet.documents[path].updated = datetime.now(UTC) - DAY / 2
    assert (await collect(env, govuk, reuse_run=part.run.run_id)).complete
    assert sorted(quiet.asked) == sorted([last, path])


@pytest.mark.parametrize(("before", "asked"), [(50, True), (70, False)])
async def test_an_answer_can_be_an_hour_older_than_the_moment_it_came(
    env: RunEnvironment, govuk: RegisteredSource, quiet: GovUk, before: int, asked: bool
) -> None:
    """A change of shortly before our answer, which a cache of the portal can have hidden."""
    [path] = paths_in({(todays_slice(NOW) + 15) % 30}, 1, "cached")
    quiet.add(path)
    assert (await collect(env, govuk)).complete
    await days_ago(env, 3)
    assert (await collect(env, govuk)).complete
    quiet.documents[path].updated = NOW - 3 * DAY - timedelta(minutes=before)
    quiet.asked.clear()
    assert (await collect(env, govuk)).complete
    assert (path in quiet.asked) is asked


async def test_a_change_during_days_that_the_search_stood_still_is_asked_after_them(
    env: RunEnvironment, govuk: RegisteredSource, quiet: GovUk
) -> None:
    [path] = paths_in({(todays_slice(NOW) + 15) % 30}, 1, "frozen")
    quiet.add(path)
    assert (await collect(env, govuk)).complete
    await days_ago(env, 1)
    stands = datetime.now(UTC) - timedelta(hours=21)
    quiet.documents[MANUAL].updated = stands
    quiet.documents[path].listed_updated = LONG_AGO
    for _ in range(3):
        quiet.documents[path].updated = datetime.now(UTC) - 3 * DAY
        outcome = await collect(env, govuk)
        assert outcome.complete
        assert datetime.fromisoformat(outcome.copies["knows_until"]) == stands.replace(
            microsecond=stands.microsecond // 1000 * 1000
        )
        await days_ago(env, 1)
    assert path not in quiet.asked[len(quiet.documents) :]
    quiet.documents[path].listed_updated = None
    quiet.asked.clear()
    assert (await collect(env, govuk)).complete
    assert path in quiet.asked


async def test_a_day_on_which_all_is_published_again_is_asked_once(
    env: RunEnvironment, govuk: RegisteredSource, quiet: GovUk
) -> None:
    """86,000 documents on a day of the HMRC. Not again for each day that a run looks back."""
    mass = paths_in({(todays_slice(NOW) + 15) % 30}, 12, "mass")
    for path in mass:
        quiet.add(path)
    await a_day_later(env, govuk, quiet)
    for path in mass:
        quiet.documents[path].updated = datetime.now(UTC) - timedelta(hours=8)
    counts = []
    for _ in range(3):
        quiet.asked.clear()
        assert (await collect(env, govuk)).complete
        counts.append(len(set(mass) & set(quiet.asked)))
        await days_ago(env, 1)
        for path in mass:
            quiet.documents[path].updated -= DAY
        quiet.documents[MANUAL].updated = datetime.now(UTC)
    assert counts == [12, 0, 0]


async def test_what_an_incomplete_copy_was_answered_does_not_count_as_had(
    env: RunEnvironment, govuk: RegisteredSource, quiet: GovUk
) -> None:
    """Its answer can be the broken one that made it incomplete. The list named the change only
    after a complete copy that is newer than it, so the start of a run does not tell either."""
    [path] = paths_in({(todays_slice(NOW) + 15) % 30}, 1, "late")
    quiet.add(path)
    assert (await collect(env, govuk)).complete
    await days_ago(env, 9)
    quiet.documents[path].updated = datetime.now(UTC) - 2 * DAY
    quiet.documents[path].listed_updated = LONG_AGO
    quiet.documents[MANUAL].updated = datetime.now(UTC)
    quiet.asked.clear()
    assert (await collect(env, govuk)).complete
    assert path not in quiet.asked

    await days_ago(env, 1)
    quiet.documents[path].updated -= DAY
    quiet.documents[path].listed_updated = None
    quiet.answers[path] = httpx2.Response(200, json={"error": "later"})
    assert reasons(await collect(env, govuk)) == "1 document failed (fetch 1)"
    await days_ago(env, 1)
    quiet.documents[path].updated -= DAY
    quiet.answers.clear()
    quiet.asked.clear()
    assert (await collect(env, govuk)).complete
    assert path in quiet.asked


async def test_a_document_that_was_not_there_is_asked_while_the_list_names_it(
    env: RunEnvironment, govuk: RegisteredSource, quiet: GovUk
) -> None:
    [path] = paths_in({(todays_slice(NOW) + 15) % 30}, 1, "gone")
    quiet.add(path)
    quiet.answers[path] = not_there()
    await a_day_later(env, govuk, quiet)
    quiet.answers.clear()
    assert (await collect(env, govuk)).complete
    assert quiet.asked == [MANUAL, path]


async def next_day(env: RunEnvironment, api: GovUk) -> None:
    """The manual changes each day, so the list does not stand still."""
    await days_ago(env, 1)
    for document in api.documents.values():
        document.updated -= DAY
        if document.listed_updated is not None:
            document.listed_updated -= DAY
    api.documents[MANUAL].updated = datetime.now(UTC)
    api.asked.clear()


@pytest.mark.parametrize("how", ["404", "redirect", "old"])
async def test_a_document_without_a_good_answer_is_asked_again_by_the_next_copy(
    env: RunEnvironment, govuk: RegisteredSource, quiet: GovUk, how: str
) -> None:
    """A fault of one day. The list names no newer change, so nothing else would ask for them
    before their turn of the slow pass."""
    bad = paths_in({(todays_slice(NOW) + n) % 30 for n in range(10, 20)}, 15, "bad")
    for path in bad:
        quiet.add(path)
        if how == "old":
            quiet.documents[path].listed_updated = datetime.now(UTC) - DAY / 2
        else:
            quiet.answers[path] = not_there() if how == "404" else redirect(path)
    first = await collect(env, govuk)
    assert first.complete, first.copies["why"]
    assert first.copies["ask_again"] == dict.fromkeys(bad, "hmrc_manual_section")

    await next_day(env, quiet)
    quiet.answers.clear()
    for path in bad:
        quiet.documents[path].updated = quiet.documents[path].listed_updated or LONG_AGO
    second = await collect(env, govuk)
    assert second.complete, second.copies["why"]
    assert sorted(quiet.asked) == sorted([*bad, MANUAL])
    assert "ask_again" not in second.copies
    asked = list(quiet.asked)
    assert await read_again(env, govuk) == asked  # a reading of that day asks the same

    await next_day(env, quiet)
    assert (await collect(env, govuk)).complete
    assert quiet.asked == [MANUAL]


async def test_an_answer_that_stays_old_is_asked_again_each_day_for_a_week(
    env: RunEnvironment, govuk: RegisteredSource, quiet: GovUk
) -> None:
    """After that the list and the document disagree, and asking brings nothing."""
    [path] = paths_in({(todays_slice(NOW) + 15) % 30}, 1, "stale")
    quiet.add(path, listed_updated=datetime.now(UTC) - 4.5 * DAY)
    assert (await collect(env, govuk)).copies["ask_again"] == {path: "hmrc_manual_section"}
    for asked in (True, True, True, False):
        await next_day(env, quiet)
        assert (await collect(env, govuk)).complete
        assert (path in quiet.asked) is asked


def with_pages(api: GovUk, count: int) -> tuple[list[str], list[str]]:
    """Guidance with an attachment each that is a page, and those pages."""
    parents = paths_in({(todays_slice(NOW) + n) % 30 for n in range(10, 20)}, count, "parent")
    for path in parents:
        api.add(path, "statutory_guidance", attachments=[html(f"{path}/page")])
        api.add(f"{path}/page", "html_publication", listed=False)
    return parents, [f"{path}/page" for path in parents]


async def test_a_page_that_is_really_gone_is_asked_each_day_and_is_no_gap(
    env: RunEnvironment, govuk: RegisteredSource, quiet: GovUk
) -> None:
    """The search never names a page, so a copy asks for the document that does. On such a day
    nothing else of its type may be asked: that none is there says nothing then."""
    parents, pages = with_pages(quiet, 9)
    gone = pages[:6]
    quiet.answers = {path: not_there() for path in gone}
    assert (await collect(env, govuk)).complete
    for _ in range(2):
        await next_day(env, quiet)
        outcome = await collect(env, govuk)
        assert outcome.complete, outcome.copies["why"]
        assert sorted(quiet.asked) == sorted([MANUAL, *parents[:6], *gone])
        assert outcome.copies["ask_again"] == {
            page: f"html_publication {parent}" for page, parent in zip(gone, parents, strict=False)
        }
        counted = (await stats(env, outcome))["counted"]
        assert counted["html_publication"] == {"still_not_there": 6}
    quiet.answers.clear()
    await next_day(env, quiet)
    assert "ask_again" not in (await collect(env, govuk)).copies
    assert sorted(quiet.asked) == sorted([MANUAL, *parents[:6], *gone])


async def test_what_was_removed_is_not_asked_for_ever(
    env: RunEnvironment,
    govuk: RegisteredSource,
    quiet: GovUk,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A document that the list has no more, the page of such a one, and a page that its document
    names no more. Together they would make every later copy incomplete."""
    monkeypatch.setattr(collector, "MOST_NOT_THERE_IN_ALL", 3)
    parents, pages = with_pages(quiet, 3)
    quiet.answers = {path: not_there() for path in (parents[0], pages[1], pages[2])}
    first = await collect(env, govuk)
    assert first.complete and len(first.copies["ask_again"]) == 3

    await next_day(env, quiet)
    del quiet.documents[parents[0]], quiet.documents[parents[1]]
    quiet.documents[parents[2]].attachments = []
    second = await collect(env, govuk)
    assert second.complete, second.copies["why"]
    assert sorted(quiet.asked) == sorted([MANUAL, parents[2]])
    assert "ask_again" not in second.copies


async def test_a_page_named_by_a_page_is_asked_through_the_document_of_the_list(
    env: RunEnvironment, govuk: RegisteredSource, quiet: GovUk
) -> None:
    [parent], [page] = with_pages(quiet, 1)
    quiet.documents[page].attachments = [html(f"{page}/inner")]
    quiet.answers[f"{page}/inner"] = not_there()
    first = await collect(env, govuk)
    assert first.copies["ask_again"] == {f"{page}/inner": f"html_publication {parent}"}
    await next_day(env, quiet)
    assert (await collect(env, govuk)).complete
    assert sorted(quiet.asked) == sorted([MANUAL, parent, page, f"{page}/inner"])


async def test_documents_that_stay_away_add_up_to_a_gap(
    env: RunEnvironment,
    govuk: RegisteredSource,
    quiet: GovUk,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A few more each day would otherwise never be too many."""
    monkeypatch.setattr(collector, "MOST_NOT_THERE_IN_ALL", 6)
    parents, pages = with_pages(quiet, 9)
    quiet.answers = {path: not_there() for path in pages[:4]}
    assert (await collect(env, govuk)).complete
    await next_day(env, quiet)
    quiet.answers |= {path: not_there() for path in parents[4:7]}
    for path in parents[4:7]:
        quiet.documents[path].updated = datetime.now(UTC)
    outcome = await collect(env, govuk)
    assert reasons(outcome) == "7 documents in all are not there"
    assert "ask_again" not in outcome.copies  # of a copy that is not complete it can be all

    # The next one goes by the last complete copy, and asks for the others by the list.
    await next_day(env, quiet)
    quiet.answers.clear()
    assert (await collect(env, govuk)).complete
    assert set(quiet.asked) == {MANUAL, *parents[:7], *pages[:7]}


async def test_what_had_no_good_answer_is_not_asked_when_its_type_is_no_longer_copied(
    env: RunEnvironment, govuk: RegisteredSource, quiet: GovUk
) -> None:
    path = quiet.add("/government/publications/rule", "regulation").path
    quiet.answers[path] = redirect(path)
    assert (await collect(env, govuk)).copies["ask_again"] == {path: "regulation"}
    await next_day(env, quiet)
    types = {name: n for name, n in FEWEST.items() if name != "regulation"}
    config = govuk.config.model_copy(update={"document_types": types, "files_of": ()})
    assert (await collect(env, replace(govuk, config=config))).complete
    assert quiet.asked == [MANUAL]


async def test_a_type_that_is_added_is_asked_whole_on_its_first_day(
    env: RunEnvironment, govuk: RegisteredSource, quiet: GovUk
) -> None:
    """So that copy may call itself complete. Only what was never answered is asked."""
    added = [quiet.add(f"/government/publications/rule{n}", "regulation").path for n in range(12)]
    types = {name: n for name, n in FEWEST.items() if name != "regulation"}
    config = govuk.config.model_copy(update={"document_types": types})
    await a_day_later(env, replace(govuk, config=config), quiet)
    assert (await stats_of_last(env))["copies"]["document_types"] == list(types)

    outcome = await collect(env, govuk)
    assert outcome.complete, outcome.copies["why"]
    assert quiet.asked[:1] == [MANUAL]
    assert sorted(quiet.asked[1:]) == sorted(added)
    assert outcome.copies["document_types"] == list(FEWEST)
    await days_ago(env, 1)
    quiet.asked.clear()
    assert (await collect(env, govuk)).complete
    assert len(set(quiet.asked) & set(added)) < 5  # their turns of the slow pass


async def stats_of_last(env: RunEnvironment) -> dict[str, Any]:
    async with env.session_factory() as session:
        found = await session.scalars(select(Run).order_by(Run.id.desc()).limit(1))
        return found.one().stats


async def test_two_days_ask_in_the_same_form(
    env: RunEnvironment, govuk: RegisteredSource, api: GovUk
) -> None:
    """A later reading finds an answer by what was asked, and an unchanged document is a 304."""
    for document in api.documents.values():
        document.updated = NOW - timedelta(hours=1)
    first = await collect(env, govuk)
    await days_ago(env, 1)
    second = await collect(env, govuk)
    assert second.complete
    keys = [{row.request_key for row in await rows(env, outcome)} for outcome in (first, second)]
    assert keys[0] == keys[1]
    assert api.unchanged == len(WHOLE)
    assert second.copies["new_files"] == 0


# --- a list that is not whole ------------------------------------------------------------------ #


def more(api: GovUk, count: int = 9) -> list[str]:
    return [api.add(f"{MANUAL}/more{n}").path for n in range(count)]


def to_the_end(api: GovUk, path: str) -> None:
    """As a document moves in the list when it is published anew."""
    api.documents[path] = api.documents.pop(path)


async def test_a_document_that_moves_while_the_list_is_read_costs_no_other(
    env: RunEnvironment, govuk: RegisteredSource, api: GovUk
) -> None:
    """Each one behind it moves up, over the edge of a page: the overlap catches that."""
    added = more(api)

    def move(number: int) -> None:
        if number in (2, 3):
            to_the_end(api, SECTIONS[number - 2])
            to_the_end(api, added[number - 2])

    api.before_page = move
    outcome = await collect(env, govuk)
    assert outcome.complete, outcome.copies["why"]
    assert {url.params["count"] for url in api.lists} == {"6"}
    assert sorted(api.asked) == sorted([*WHOLE, *added])


async def test_a_list_that_moved_too_much_is_read_again(
    env: RunEnvironment, govuk: RegisteredSource, api: GovUk
) -> None:
    """In other pages, so that the answers of both are kept and a later reading finds all."""
    added = more(api)

    def move(number: int) -> None:
        if number == 2:
            for path in [*SECTIONS, MANUAL]:
                to_the_end(api, path)

    api.before_page = move
    outcome = await collect(env, govuk)
    assert outcome.complete, outcome.copies["why"]
    assert sorted(api.asked) == sorted([*WHOLE, *added])
    assert {url.params["count"] for url in api.lists} == {"6", "5"}
    keys = [row.request_key for row in await rows(env, outcome) if "search.json" in row.request_key]
    assert len(keys) == len(api.lists)


async def test_a_list_that_never_names_all_that_it_counts_is_a_gap(
    env: RunEnvironment, govuk: RegisteredSource, api: GovUk
) -> None:
    api.not_counted = 2
    outcome = await collect(env, govuk)
    assert (outcome.complete, outcome.run.status) == (False, "succeeded")
    assert outcome.copies["why"] == ["the list names 6 of the 8 documents that it counts"]
    assert api.asked == WHOLE
    assert {url.params["count"] for url in api.lists} == {"6", "5", "4"}


async def test_a_total_that_falls_at_the_end_does_not_cut_the_list(
    env: RunEnvironment, govuk: RegisteredSource, api: GovUk
) -> None:
    """The newest documents stand there."""
    added = more(api, 20)

    def pages(number: int, start: int, page: dict[str, Any]) -> Any:
        if start == 16 and len(page["results"]) == 6:
            page["total"] = 22
        return page

    api.pages = pages
    outcome = await collect(env, govuk)
    assert outcome.complete, outcome.copies["why"]
    assert sorted(api.asked) == sorted([*WHOLE, *added])
    assert {url.params["count"] for url in api.lists} == {"6", "5"}


@pytest.mark.parametrize(("fall", "complete"), [(5, True), (6, False)])
async def test_a_total_that_falls_by_many_is_a_gap(
    env: RunEnvironment,
    govuk: RegisteredSource,
    api: GovUk,
    monkeypatch: pytest.MonkeyPatch,
    fall: int,
    complete: bool,
) -> None:
    """The search lost documents, and it counts only the others. By 50, with fewer here."""
    monkeypatch.setattr(collector, "MOST_FALLEN", 5)
    added = more(api, 20)
    lost = added[10 : 10 + fall]

    def lose(number: int) -> None:
        if number == 2:
            for path in lost:
                api.documents[path].listed = False

    api.before_page = lose
    outcome = await collect(env, govuk)
    assert outcome.complete is complete
    if not complete:
        assert reasons(outcome) == (
            "the number of documents that the search counts fell from 26 to 20"
        )
        assert {url.params["count"] for url in api.lists} == {"6", "5", "4"}


async def test_a_total_that_grows_is_read_to_its_end(
    env: RunEnvironment, govuk: RegisteredSource, api: GovUk
) -> None:
    added: list[str] = more(api, 3)

    def grow(number: int) -> None:
        if number == 2:
            added.extend(api.add(f"{MANUAL}/new{n}").path for n in range(9))

    api.before_page = grow
    outcome = await collect(env, govuk)
    assert outcome.complete, outcome.copies["why"]
    assert sorted(api.asked) == sorted([*WHOLE, *added])


Page = dict[str, Any]


def _other_type(page: Page) -> Page:
    page["results"][0][TYPE] = "news_story"
    return page


BROKEN: dict[str, Callable[[Page], Any]] = {
    "empty": lambda page: page | {"results": []},
    "no list": lambda page: {"total": page["total"]},
    "no total": lambda page: {"results": page["results"]},
    "a total that is none": lambda page: page | {"total": "11"},
    "another shape": lambda page: [page],
    "rows that are none": lambda page: page | {"results": ["x"]},
    "cut off": lambda page: httpx2.Response(200, text='{"results":[{"link":"/gui'),
    "the filter does not work": _other_type,
    "a web page": lambda page: httpx2.Response(
        200, text="<html><title>GOV.UK</title></html>", headers={"Content-Type": "text/html"}
    ),
}


@pytest.mark.parametrize("case", [case for case in BROKEN if case != "a web page"])
async def test_a_page_that_is_broken_once_is_made_good_by_the_next_reading(
    env: RunEnvironment, govuk: RegisteredSource, api: GovUk, case: str
) -> None:
    added = more(api)
    api.pages = lambda number, start, page: BROKEN[case](page) if number == 2 else page
    outcome = await collect(env, govuk)
    assert outcome.complete, outcome.copies["why"]
    assert sorted(api.asked) == sorted([*WHOLE, *added])


@pytest.mark.parametrize("case", BROKEN)
async def test_a_page_that_stays_broken_is_a_gap_and_costs_no_other_document(
    env: RunEnvironment, govuk: RegisteredSource, api: GovUk, case: str
) -> None:
    """One document breaks each page that it is on. The pages of each reading start elsewhere."""
    added = more(api)

    def pages(number: int, start: int, page: dict[str, Any]) -> Any:
        rows = [row["link"] for row in page["results"]]
        return BROKEN[case](page) if added[2] in rows else page

    api.pages = pages
    outcome = await collect(env, govuk)
    assert "the list names 14 of the 15 documents that it counts" in reasons(outcome)
    assert sorted(api.asked) == sorted({*WHOLE, *added} - {added[2]})


@pytest.mark.parametrize("case", BROKEN)
async def test_without_any_good_page_the_run_fails(
    env: RunEnvironment, govuk: RegisteredSource, api: GovUk, case: str
) -> None:
    api.pages = lambda number, start, page: BROKEN[case](page)
    outcome = await collect(env, govuk)
    assert (outcome.complete, outcome.run.status) == (False, "failed")
    assert "the search" in (outcome.run.error or "")
    assert api.asked == []
    assert len(api.lists) == 3


async def test_a_search_that_fails_halfway_is_not_asked_for_every_page(
    env: RunEnvironment, govuk: RegisteredSource, api: GovUk
) -> None:
    """Deep pages are the first to fail on a search that is overloaded."""
    more(api, 60)
    api.pages = lambda number, start, page: page if start < 4 else httpx2.Response(503)
    outcome = await collect(env, govuk)
    assert not outcome.complete
    assert len(api.lists) == 1 + 3 * 3  # three pages, each in three tries
    assert api.asked == WHOLE  # all that the one good page names


async def test_a_page_without_an_answer_is_asked_again_by_the_next_try(
    env: RunEnvironment, govuk: RegisteredSource, api: GovUk
) -> None:
    more(api)
    api.pages = lambda number, start, page: httpx2.Response(500) if number in (2, 3, 4) else page
    first = await collect(env, govuk)
    assert not first.complete
    asked, api.asked = api.asked, []
    second = await collect(env, govuk)
    assert second.complete, second.copies["why"]
    assert not set(asked) & set(api.asked)
    assert second.copies["taken_over"] == len(asked)


# --- a list that is whole and still wrong ------------------------------------------------------ #


def reasons(outcome: CopyOutcome) -> str:
    assert not outcome.complete
    assert outcome.run.status == "succeeded"
    return "; ".join(outcome.copies["why"])


async def test_a_type_that_vanished_is_a_gap(
    env: RunEnvironment, govuk: RegisteredSource, api: GovUk
) -> None:
    """The search counts what it has, so its own total says nothing."""
    del api.documents[MANUAL]
    api.documents[SECTIONS[0]].updated = NOW
    said = reasons(await collect(env, govuk))
    assert said == "the list names 0 documents of type hmrc_manual, and at least 1 are expected"


async def test_far_fewer_documents_of_a_type_are_a_gap(
    env: RunEnvironment, govuk: RegisteredSource, api: GovUk
) -> None:
    for path in SECTIONS[1:]:
        del api.documents[path]
    said = reasons(await collect(env, govuk))
    assert "1 documents of type hmrc_manual_section, and at least 2 are expected" in said


async def test_a_list_without_any_withdrawn_document_is_a_gap(
    env: RunEnvironment, govuk: RegisteredSource, api: GovUk
) -> None:
    """They come only by a switch of an API that GOV.UK does not support."""
    api.pages = lambda number, start, page: (
        page
        | {
            "results": [row for row in page["results"] if not row["is_withdrawn"]],
            "total": page["total"] - 1,
        }
    )
    said = reasons(await collect(env, govuk))
    assert said == "the list names no withdrawn document, and it was asked for them"


@pytest.mark.parametrize(("withdrawn", "complete"), [(15, True), (16, False)])
async def test_a_type_that_is_mostly_withdrawn_is_a_gap(
    env: RunEnvironment, govuk: RegisteredSource, api: GovUk, withdrawn: int, complete: bool
) -> None:
    for n in range(30):
        api.add(f"/government/publications/rule{n}", "regulation", withdrawn=n < withdrawn)
    outcome = await collect(env, govuk)
    assert outcome.complete is complete
    if not complete:
        assert reasons(outcome) == "16 of the 30 documents of type regulation are withdrawn"


async def test_a_list_that_stands_still_for_a_week_is_a_gap(
    env: RunEnvironment, govuk: RegisteredSource, quiet: GovUk
) -> None:
    """Not sooner: on most weekends nothing changes. The run judges it, by its own start."""
    assert (await collect(env, govuk)).complete
    for days, complete in ((6.9, True), (7.1, False)):
        await days_ago(env, 1)
        newest = datetime.now(UTC) - timedelta(days=days)
        quiet.documents[MANUAL].listed_updated = newest
        outcome = await collect(env, govuk)
        assert outcome.complete is complete
        until = datetime.fromisoformat(outcome.copies["knows_until"])
        assert abs(until - newest) < timedelta(seconds=1)
    assert reasons(outcome).startswith("its list knows of no change after ")


async def test_a_date_in_the_future_does_not_hide_a_list_that_stands_still(
    env: RunEnvironment, govuk: RegisteredSource, quiet: GovUk, caplog: pytest.LogCaptureFixture
) -> None:
    """Nor does it hide the time of the newest change: one wrong date would do so for years."""
    [path] = paths_in({(todays_slice(NOW) + 15) % 30}, 1, "future")
    quiet.add(path, updated=NOW + timedelta(days=3650))
    assert (await collect(env, govuk)).complete
    await days_ago(env, 1)
    newest = datetime.now(UTC) - timedelta(days=8)
    quiet.documents[MANUAL].updated = newest
    quiet.asked.clear()
    outcome = await collect(env, govuk)
    assert reasons(outcome).startswith("its list knows of no change after ")
    assert abs(datetime.fromisoformat(outcome.copies["knows_until"]) - newest) < DAY / 24
    assert path in quiet.asked
    assert "1 document with a date in the future" in caplog.text


async def test_a_list_without_any_date_is_a_gap(
    env: RunEnvironment, govuk: RegisteredSource, api: GovUk
) -> None:
    def undated(number: int, start: int, page: dict[str, Any]) -> Any:
        return page | {"results": [row | {"updated_at": None} for row in page["results"]]}

    api.pages = undated
    outcome = await collect(env, govuk)
    assert reasons(outcome) == "the list gives no document a date that has passed"
    assert api.asked == WHOLE


@pytest.mark.parametrize("count", [20, 21])
async def test_addresses_that_cannot_be_asked_are_named_and_many_are_a_gap(
    env: RunEnvironment,
    govuk: RegisteredSource,
    api: GovUk,
    caplog: pytest.LogCaptureFixture,
    count: int,
) -> None:
    """One of them, for good, would otherwise keep every copy incomplete, and each day would ask
    for everything again."""
    wrong = ["https://www.example.org/else", "", "/two words", "//www.example.org/x", "no-slash"]
    wrong += [f"wrong{n}" for n in range(count - len(wrong))]

    def links(number: int, start: int, page: dict[str, Any]) -> Any:
        for row in page["results"]:
            if row["link"].startswith("/wrong/"):
                row["link"] = wrong[int(row["link"].removeprefix("/wrong/"))]
        return page

    for n in range(count):
        api.add(f"/wrong/{n}")
    api.pages = links
    outcome = await collect(env, govuk)
    assert outcome.complete is (count == 20)
    if not outcome.complete:
        said = reasons(outcome)
        assert said.startswith("21 documents or attachments cannot be asked: ")
        assert said.count("; ") == 0
        assert len(said) < 400
    assert api.asked == WHOLE
    assert {url.params["count"] for url in api.lists} == {"6"}
    for each in wrong:
        assert repr(each) in caplog.text
    assert (await stats(env, outcome))["skipped"] == {"no address that can be asked": count}


# --- answers ----------------------------------------------------------------------------------- #


async def test_gone_moved_and_withdrawn_documents_are_answers(
    env: RunEnvironment, govuk: RegisteredSource, api: GovUk
) -> None:
    api.answers |= {
        SECTIONS[0]: not_there(),
        SECTIONS[1]: not_there(410),
        SECTIONS[2]: redirect(SECTIONS[2]),
    }
    outcome = await collect(env, govuk)
    assert outcome.complete, outcome.copies["why"]
    assert outcome.copies["without_file"] == 2
    assert api.asked == WHOLE
    found = {row.request_key.removeprefix(CONTENT): row for row in await rows(env, outcome)}
    assert found[SECTIONS[2]].raw_sha256 is not None
    assert found[OLD].raw_sha256 is not None


GONE: dict[str, Callable[[str], httpx2.Response]] = {
    "404": lambda path: not_there(),
    "410": lambda path: not_there(410),
    "redirect": redirect,
}


@pytest.mark.parametrize("case", GONE)
@pytest.mark.parametrize("missing", [20, 21])
async def test_many_documents_that_are_not_there_are_a_gap_until_they_are_back(
    env: RunEnvironment, govuk: RegisteredSource, api: GovUk, case: str, missing: int
) -> None:
    """A fault of the portal can look like it, so the next try of the day asks them again."""
    gone = more(api, missing)
    api.answers = {path: GONE[case](path) for path in gone}
    first = await collect(env, govuk)
    assert first.complete is (missing == 20)
    if first.complete:
        return
    assert reasons(first) == "21 of 24 documents of type hmrc_manual_section are not there"
    api.answers, api.asked = {}, []
    second = await collect(env, govuk)
    assert second.complete, second.copies["why"]
    assert api.asked == gone


@pytest.mark.parametrize(("missing", "complete"), [(22, True), (23, False)])
async def test_a_few_in_a_large_type_are_no_gap(
    env: RunEnvironment,
    govuk: RegisteredSource,
    api: GovUk,
    monkeypatch: pytest.MonkeyPatch,
    missing: int,
    complete: bool,
) -> None:
    """More than 20, and more than one in 50. In two here, which needs fewer documents."""
    monkeypatch.setattr(collector, "ONE_IN", 2)
    sections = more(api, 44 - len(SECTIONS))
    api.answers = {path: not_there() for path in sections[:missing]}
    outcome = await collect(env, govuk)
    assert outcome.complete is complete
    if not complete:
        said = "23 of 44 documents of type hmrc_manual_section are not there"
        assert reasons(outcome) == said


@pytest.mark.parametrize(("missing", "complete"), [(4, True), (5, False)])
async def test_a_type_of_which_nothing_is_there_is_a_gap(
    env: RunEnvironment, govuk: RegisteredSource, api: GovUk, missing: int, complete: bool
) -> None:
    """From five on: a day asks for very few of a small type."""
    for n in range(missing):
        path = api.add(f"/government/publications/rule{n}", "regulation").path
        api.answers[path] = not_there()
    outcome = await collect(env, govuk)
    assert outcome.complete is complete
    if not complete:
        assert reasons(outcome) == "none of the 5 documents of type regulation is there"


async def test_many_that_are_not_there_are_a_gap_however_large_the_set(
    env: RunEnvironment, govuk: RegisteredSource, api: GovUk, monkeypatch: pytest.MonkeyPatch
) -> None:
    """2% of the HMRC sections are 1,724 documents. Over all types, and with a smaller number."""
    monkeypatch.setattr(collector, "MOST_NOT_THERE_IN_ALL", 5)
    sections = more(api, 20)
    rules = [api.add(f"/government/publications/rule{n}", "regulation").path for n in range(20)]
    api.answers = {path: not_there() for path in (*sections[:3], *rules[:2])}
    assert (await collect(env, govuk)).complete
    await days_ago(env, 1)
    api.answers[rules[2]] = redirect(rules[2])
    outcome = await collect(env, govuk, since=datetime(1990, 1, 1, tzinfo=UTC))
    assert reasons(outcome) == "6 documents in all are not there"


@pytest.mark.parametrize(
    ("without", "of", "complete"), [(20, 30, True), (21, 42, True), (21, 41, False)]
)
async def test_many_documents_without_text_are_a_gap(
    env: RunEnvironment,
    govuk: RegisteredSource,
    api: GovUk,
    without: int,
    of: int,
    complete: bool,
) -> None:
    """A type that has text, more than 20 and more than half."""
    for n in range(of):
        api.add(f"/government/publications/rule{n}", "regulation", body=" " if n < without else "x")
    api.documents[MANUAL].details = {"body": None, "change_notes": ["x"]}
    outcome = await collect(env, govuk)
    assert outcome.complete is complete
    counted = (await stats(env, outcome))["counted"]
    assert counted["regulation"]["without_text"] == without
    assert counted["hmrc_manual"]["without_text"] == 1
    if not complete:
        assert reasons(outcome) == "21 of 41 documents of type regulation have no text"


async def test_manuals_have_no_text_of_their_own(
    env: RunEnvironment, govuk: RegisteredSource, api: GovUk
) -> None:
    for n in range(25):
        api.add(f"/hmrc-internal-manuals/m{n}", "hmrc_manual", details={"body": None})
    assert (await collect(env, govuk)).complete


@pytest.mark.parametrize(
    "bad",
    [
        httpx2.Response(200, text='{"base_path": "/hm'),
        httpx2.Response(200, json=[1]),
        httpx2.Response(200, json={"error": "try later"}),
        httpx2.Response(200, json={"base_path": MANUAL, "document_type": "x", "details": {"a": 1}}),
        httpx2.Response(200, json={"base_path": SECTIONS[1], "document_type": "x", "details": {}}),
        httpx2.Response(200, json={"base_path": SECTIONS[1], "details": {"body": "x"}}),
    ],
)
async def test_an_answer_that_is_not_the_document_is_an_error_and_asked_again(
    env: RunEnvironment, govuk: RegisteredSource, api: GovUk, bad: httpx2.Response
) -> None:
    api.answers[SECTIONS[1]] = bad
    first = await collect(env, govuk)
    assert reasons(first) == "1 document failed (fetch 1)"
    assert api.asked == WHOLE
    api.asked, api.answers = [], {}
    second = await collect(env, govuk)
    assert second.complete, second.copies["why"]
    assert api.asked == [SECTIONS[1]]


@pytest.mark.parametrize("kind", ["redirect", "gone", "placeholder"])
async def test_an_answer_that_says_there_is_no_document_is_counted_and_asked_again(
    env: RunEnvironment, govuk: RegisteredSource, api: GovUk, kind: str
) -> None:
    item = {"base_path": SECTIONS[0], "details": {}, "document_type": kind}
    api.answers = {SECTIONS[0]: httpx2.Response(200, json=item), OLD: httpx2.Response(500)}
    first = await collect(env, govuk)
    assert reasons(first) == "1 request got no answer; 1 document failed (fetch 1)"
    assert (await stats(env, first))["counted"]["hmrc_manual_section"]["not_there"] == 1
    api.answers, api.asked = {}, []
    assert (await collect(env, govuk)).complete
    assert api.asked == [SECTIONS[0], OLD]


async def test_a_bad_answer_is_downloaded_whole_when_the_portal_says_it_did_not_change(
    env: RunEnvironment, govuk: RegisteredSource, api: GovUk
) -> None:
    """The next try of the day has the answer of the first one and the file behind the 304: both
    are the bad one."""
    seen: list[str | None] = []

    async def handle(request: httpx2.Request) -> httpx2.Response:
        if not request.url.path.endswith(SECTIONS[0]):
            return await api.handle(request)
        seen.append(request.headers.get("If-None-Match"))
        if seen[-1] is not None:
            return httpx2.Response(304, headers={"ETag": '"1"'})
        item = api.documents[SECTIONS[0]].item() if len(seen) > 1 else {"error": "later"}
        return httpx2.Response(200, json=item, headers={"ETag": '"1"'})

    env = replace(env, transport=httpx2.MockTransport(handle))
    assert not (await collect(env, govuk)).complete
    second = await collect(env, govuk)
    assert second.complete, second.copies["why"]
    assert seen == [None, '"1"', None]


# --- attachments ------------------------------------------------------------------------------- #


async def test_an_attachment_is_asked_once_whoever_names_it(
    env: RunEnvironment, govuk: RegisteredSource, api: GovUk
) -> None:
    api.documents[OLD].attachments = [html(PAGE), html(SECTIONS[0]), html(OLD), html(PAGE)]
    outcome = await collect(env, govuk)
    assert outcome.complete
    assert api.asked == WHOLE


async def test_an_attachment_that_is_listed_later_is_not_asked_twice(
    env: RunEnvironment, govuk: RegisteredSource, api: GovUk
) -> None:
    api.documents[MANUAL].attachments = [html(OLD)]
    await collect(env, govuk)
    assert api.asked == [MANUAL, OLD, *SECTIONS, GUIDANCE, PAGE]


async def test_an_attachment_of_an_attachment_and_one_with_a_whole_address(
    env: RunEnvironment, govuk: RegisteredSource, api: GovUk
) -> None:
    inner, whole = f"{PAGE}/annex", f"{GUIDANCE}/whole"
    api.documents[PAGE].attachments = [html(f"{inner}#part-2")]
    api.documents[GUIDANCE].attachments.append(html(f"https://www.gov.uk{whole}"))
    for path in (inner, whole):
        api.add(path, "html_publication", listed=False)
    outcome = await collect(env, govuk)
    assert outcome.complete
    assert api.asked == [*WHOLE[:6], whole, inner, OLD]


@pytest.mark.parametrize("parents", [20, 21])
@pytest.mark.parametrize(
    "odd",
    [
        {"attachment_type": "html", "title": "x"},
        html("https://example.org/page"),
        html(PAGE) | {"attachment_type": "HtmlAttachment"},
        html(PAGE) | {"attachment_type": None},
        html(PAGE) | {"attachment_type": None, "content_type": "text/html"},
        html(PAGE) | {"attachment_type": None, "content_type": 7},
        {"title": "x"},
        "x",
    ],
)
async def test_many_attachments_that_cannot_be_asked_are_a_gap(
    env: RunEnvironment,
    govuk: RegisteredSource,
    api: GovUk,
    caplog: pytest.LogCaptureFixture,
    odd: Any,
    parents: int,
) -> None:
    """Without a usable address, or of a kind that nobody knows: it can be a page."""
    for n in range(parents):
        api.add(f"/government/publications/odd{n}", "regulation", attachments=[odd])
    outcome = await collect(env, govuk)
    assert outcome.complete is (parents == 20)
    assert "/government/publications/odd7" in caplog.text
    assert (await stats(env, outcome))["skipped"] == {"no address that can be asked": parents}
    if not outcome.complete:
        assert reasons(outcome).startswith("21 documents or attachments cannot be asked: ")


async def test_an_old_file_that_is_not_called_one_is_a_file(
    env: RunEnvironment, govuk: RegisteredSource, api: GovUk, caplog: pytest.LogCaptureFixture
) -> None:
    """CMA cases of 2015 name their files without an `attachment_type`. Three of them had 26, which
    called the first copy incomplete while no page was missing."""
    old = {
        "content_id": "89574604-47f2-43ee-9284-779510f5057e",
        "content_type": "application/pdf",
        "created_at": "2015-03-23T15:12:50Z",
        "title": "Notice of appeal",
        "updated_at": "2015-12-15T16:59:04Z",
        "url": "https://assets.digital.cabinet-office.gov.uk/media/55102d72ed915d1424000016/"
        "British_Gas_Trading_Ltd_notice_of_appeal.pdf",
    }
    api.add("/cma-cases/old", "cma_case", attachments=[old] * 26)
    outcome = await collect(env, with_types(govuk, cma_case=1))
    assert outcome.complete, outcome.copies["why"]
    assert "cannot be asked" not in caplog.text
    counted = (await stats(env, outcome))["counted"]["cma_case"]
    assert (counted["files"], counted["only_files"]) == (26, 1)
    assert counted["formats"] == {"application/pdf": 26}


LEAVES = [
    "/../../search/all",
    "/a/../../../search/all",
    "/a/..",
    "/./a",
    "/a/.",
    "/%2e%2e/%2e%2e/search/all",
    "/%2E%2e/%2e./search/all",
    "/.%2e/a",
    "/%2e/a",
    "/a%2f..%2f..%2f..%2fsearch/all",
    "/a%2F%2E%2E%2Fb",
    "/a%5c..%5cb",
    "/a\\..\\..\\search",
    "/%252e%252e/%252e%252e/search/all",
    "//www.gov.uk/search/all",
    "/a/../../search.json?count=1",
    "https://www.gov.uk/../search/all",
    "https://www.gov.uk@example.org/a",
    "https://www.gov.uk.example.org/a",
    "http://www.gov.uk/a",
    "/a\x00b",
    "/a\x7fb",
    "/a\n/../b",
]


@pytest.mark.parametrize("address", LEAVES)
@pytest.mark.parametrize("where", ["list", "attachment"])
async def test_no_address_in_an_answer_leads_out_of_the_content_api(
    env: RunEnvironment, govuk: RegisteredSource, api: GovUk, address: str, where: str
) -> None:
    """`robots.txt` forbids /search/all. Nothing but the two routes is ever asked."""
    sent: list[bytes] = []

    async def handle(request: httpx2.Request) -> httpx2.Response:
        sent.append(request.url.raw_path.partition(b"?")[0])
        return await api.handle(request)

    if where == "attachment":
        api.documents[GUIDANCE].attachments.append(html(address))
    else:
        api.add(address)
    outcome = await collect(replace(env, transport=httpx2.MockTransport(handle)), govuk)
    assert outcome.complete, outcome.copies["why"]
    assert set(sent) == {b"/api/search.json", *(f"/api/content{path}".encode() for path in WHOLE)}
    assert (await stats(env, outcome))["skipped"] == {"no address that can be asked": 1}


@pytest.mark.parametrize(
    "path", ["/../../search/all", "/../content", "/a/%2e%2e/../../../b", "/\x00"]
)
def test_the_finished_address_is_looked_at_once_more(govuk: RegisteredSource, path: str) -> None:
    """Should the first look miss one that httpx2 makes another address of."""
    made = collector.GovUkCollector(govuk.config, SourceHttp.offline())
    assert made._address(path) is None
    assert made._address("/a") == f"{CONTENT}/a"


@pytest.mark.parametrize("to", ["/search/all", "/api/content/%2e%2e/%2e%2e/search/all"])
async def test_a_redirect_out_of_the_content_api_is_not_followed(
    env: RunEnvironment, govuk: RegisteredSource, api: GovUk, to: str
) -> None:
    sent = []

    async def handle(request: httpx2.Request) -> httpx2.Response:
        sent.append(request.url.path)
        if request.url.path.endswith(GUIDANCE):
            return httpx2.Response(302, headers={"Location": to})
        return await api.handle(request)

    outcome = await collect(replace(env, transport=httpx2.MockTransport(handle)), govuk)
    assert not outcome.complete
    assert GUIDANCE in " ".join(sent)
    assert all(path.startswith(("/api/content/", "/api/search.json")) for path in sent)
    assert not any("search/all" in path for path in sent)


@pytest.mark.parametrize("path", ["/a..b/c...d", "/caf\u00e9/100%", "/a/.well-known", "/..."])
async def test_an_address_with_dots_or_letters_that_stays_inside_is_asked(
    env: RunEnvironment, govuk: RegisteredSource, api: GovUk, path: str
) -> None:
    api.add(path)
    outcome = await collect(env, govuk)
    assert outcome.complete, outcome.copies["why"]
    assert path in api.asked


async def test_an_attachment_on_another_site_is_no_page_of_govuk(
    env: RunEnvironment, govuk: RegisteredSource, api: GovUk
) -> None:
    outside = {"attachment_type": "external", "title": "x", "url": "https://example.org/x"}
    api.documents[GUIDANCE].attachments.append(outside)
    outcome = await collect(env, govuk)
    assert outcome.complete
    assert api.asked == WHOLE
    assert (await stats(env, outcome))["skipped"] == {}


@pytest.mark.parametrize("parents", [20, 21])
async def test_many_documents_without_a_list_of_attachments_are_a_gap(
    env: RunEnvironment,
    govuk: RegisteredSource,
    api: GovUk,
    caplog: pytest.LogCaptureFixture,
    parents: int,
) -> None:
    """The saved documents of these types all have one, an empty one too. But few were saved, so a
    single one without it must not spoil each copy."""
    for n in range(parents):
        path = f"/government/publications/bare{n}"
        item = api.add(path, "regulation").item()
        del item["details"]["attachments"]
        api.answers[path] = httpx2.Response(200, json=item)
    outcome = await collect(env, govuk)
    assert outcome.complete is (parents == 20)
    assert "the attachments of /government/publications/bare7, which names none" in caplog.text
    if not outcome.complete:
        assert reasons(outcome).startswith("21 documents or attachments cannot be asked: ")


@pytest.mark.parametrize("listed", [{"items": []}, None, "x"])
async def test_attachments_that_are_no_list_are_an_error(
    env: RunEnvironment, govuk: RegisteredSource, api: GovUk, listed: Any
) -> None:
    item = api.documents[GUIDANCE].item()
    item["details"]["attachments"] = listed
    api.answers[GUIDANCE] = httpx2.Response(200, json=item)
    assert reasons(await collect(env, govuk)) == "1 document failed (fetch 1)"
    assert PAGE not in api.asked
    api.answers, api.asked = {}, []
    second = await collect(env, govuk)
    assert second.complete, second.copies["why"]
    assert api.asked == [GUIDANCE, PAGE]


async def test_sections_of_a_manual_and_cases_need_no_list(
    env: RunEnvironment, govuk: RegisteredSource, api: GovUk
) -> None:
    """No saved section has one, and no saved case was without attachments."""
    source = with_types(govuk, cma_case=1)
    api.add("/cma-cases/towing", "cma_case")
    assert "attachments" not in api.documents["/cma-cases/towing"].item()["details"]
    assert (await collect(env, source)).complete


def with_types(source: RegisteredSource, **fewest: int) -> RegisteredSource:
    """The source with other numbers in `[document_types]`, and with more types."""
    types = {**source.config.document_types, **fewest}
    return replace(source, config=source.config.model_copy(update={"document_types": types}))


async def test_a_whole_copy_has_a_fewest_number_of_attachments_that_are_pages(
    env: RunEnvironment, govuk: RegisteredSource, api: GovUk
) -> None:
    """The search does not count them. They could all vanish, and each parent would look well."""
    source = with_types(govuk, html_publication=2)
    first = await collect(env, source)
    assert "html_publication" not in str(api.lists[0])
    assert reasons(first) == (
        "the copy has 1 documents of type html_publication, and at least 2 are expected"
    )
    api.documents[OLD].attachments = [html(f"{OLD}/page")]
    api.documents[OLD].updated = NOW
    api.add(f"{OLD}/page", "html_publication", listed=False)
    await days_ago(env, 1)
    assert (await collect(env, source)).complete
    await days_ago(env, 1)  # a day asks for few, and that is no gap
    api.documents[MANUAL].updated = datetime.now(UTC)
    api.asked.clear()
    assert (await collect(env, source)).complete
    assert len(api.asked) < len(WHOLE)


async def test_the_attachments_of_a_document_in_the_slice_come_with_it(
    env: RunEnvironment, govuk: RegisteredSource, quiet: GovUk
) -> None:
    today = todays_slice(NOW)
    [parent] = paths_in({today}, 1)
    [page] = paths_in({(today + 15) % 30}, 1, "page")
    quiet.add(parent, "statutory_guidance", attachments=[html(page)])
    quiet.add(page, "html_publication", listed=False)
    await a_day_later(env, govuk, quiet)
    await collect(env, govuk)
    assert quiet.asked == [MANUAL, parent, page]


# --- going on ---------------------------------------------------------------------------------- #


@pytest.mark.parametrize("asked", range(len(WHOLE)))
async def test_a_run_that_was_stopped_goes_on_and_asks_nothing_again(
    env: RunEnvironment, govuk: RegisteredSource, api: GovUk, asked: int
) -> None:
    """Also on another day, and when it stopped between a document and its attachment: that one
    is found again in the answer that is taken over."""

    async def handle(request: httpx2.Request) -> httpx2.Response:
        if len(api.asked) == asked and "/api/content" in request.url.path:
            raise KilledError
        return await api.handle(request)

    with pytest.raises(KilledError):
        await collect(replace(env, transport=httpx2.MockTransport(handle)), govuk)
    await days_ago(env, 2)
    assert api.asked == WHOLE[:asked]
    outcome = await collect(env, govuk)
    assert outcome.complete, outcome.copies["why"]
    assert api.asked == WHOLE
    assert outcome.copies["taken_over"] == asked
    assert len(api.lists) == 2


async def test_a_first_run_with_a_later_start_is_no_first_copy(
    env: RunEnvironment, govuk: RegisteredSource, quiet: GovUk
) -> None:
    """Somebody tries the source with `--since`. The usual command afterwards gets all."""
    trial = await collect(env, govuk, since=NOW - DAY)
    assert reasons(trial) == "its --since is later than the start that was due"
    quiet.asked.clear()
    outcome = await collect(env, govuk)
    assert outcome.complete, outcome.copies["why"]
    assert outcome.run.since is not None
    assert outcome.run.since.year < 2012
    assert outcome.copies["goes_on_from"] == []
    assert sorted(quiet.asked) == sorted(quiet.documents)


# --- documents that a person left out ---------------------------------------------------------- #


def leaving_out(source: RegisteredSource, *paths: str) -> RegisteredSource:
    listed = tuple(
        LeftOut(address=CONTENT + path, reason=f"fails: {n}", since=date(2027, 1, 3))
        for n, path in enumerate(paths)
    )
    return replace(source, config=source.config.model_copy(update={"leave_out": listed}))


async def test_a_document_that_always_fails_can_be_left_out_and_is_named_each_day(
    env: RunEnvironment, govuk: RegisteredSource, api: GovUk, caplog: pytest.LogCaptureFixture
) -> None:
    api.answers[SECTIONS[1]] = httpx2.Response(500)
    assert not (await collect(env, govuk)).complete
    source = leaving_out(govuk, SECTIONS[1], PAGE)
    await days_ago(env, 1)
    for _ in range(2):
        api.asked.clear()
        caplog.clear()
        with caplog.at_level(logging.WARNING, "lawc.collectors.uk_govuk"):
            outcome = await collect(env, source, since=datetime(1990, 1, 1, tzinfo=UTC))
        assert not {SECTIONS[1], PAGE} & set(api.asked)
        assert (await stats(env, outcome))["skipped"] == {"left out by a person": 2}
        for path, reason in ((SECTIONS[1], "fails: 0"), (PAGE, "fails: 1")):
            [line] = [line for line in caplog.messages if CONTENT + path in line]
            assert reason in line
            assert "2027-01-03" in line
    async with env.session_factory() as session:
        [_, *after] = await copies_of(session, source)
    assert all(copy.complete for copy in after)


async def test_an_address_that_is_left_out_and_matches_nothing_is_named(
    env: RunEnvironment, govuk: RegisteredSource, api: GovUk, caplog: pytest.LogCaptureFixture
) -> None:
    """A slip of the pen would leave the document in. Only a copy of everything can tell."""
    source = leaving_out(govuk, SECTIONS[1], PAGE, "/misspelt")
    said = f"nothing was left out for {CONTENT}"
    await collect(env, source)
    assert [line.split()[-1] for line in caplog.messages if line.startswith(said)] == [
        f"{CONTENT}/misspelt"
    ]
    await days_ago(env, 1)
    caplog.clear()
    api.documents[MANUAL].updated = datetime.now(UTC)
    assert (await collect(env, source)).complete
    assert said not in caplog.text


# --- what the documents hold ------------------------------------------------------------------- #


async def test_the_run_counts_the_documents_whose_attachments_are_only_files(
    env: RunEnvironment, govuk: RegisteredSource, api: GovUk
) -> None:
    word = "application/msword"
    a, b, c, d = (f"/government/publications/rule-{name}" for name in "abcd")
    api.add(a, "regulation", body="<p>1</p>", attachments=[pdf("1", 500), pdf("2", 70, word)])
    api.add(b, "regulation", body="<p>22</p>", attachments=[pdf("3", None)], translations=2)
    api.add(c, "regulation")
    api.add(d, "regulation", withdrawn=True, attachments=[html(PAGE), pdf("4", 9)])
    api.answers[SECTIONS[0]] = redirect(SECTIONS[0])
    outcome = await collect(env, govuk)
    assert outcome.complete, outcome.copies["why"]
    counted = (await stats(env, outcome))["counted"]
    assert counted["regulation"] == {
        "documents": 4,
        "withdrawn": 1,
        "translations": 2,
        "with_pages": 1,
        "files": 4,
        "files_without_size": 1,
        "file_bytes": 579,
        "only_files": 2,
        "only_files_files": 3,
        "only_files_without_size": 1,
        "only_files_bytes": 570,
        "only_files_text": len("<p>1</p><p>22</p>"),
        "formats": {"application/pdf": 3, word: 1},
    }
    assert counted["hmrc_manual_section"] == {"documents": 2, "not_there": 1}
    assert counted["html_publication"] == {"documents": 1}


async def test_a_copy_in_parts_counts_what_it_took_over(
    env: RunEnvironment, govuk: RegisteredSource, api: GovUk
) -> None:
    api.answers[OLD] = httpx2.Response(500)
    await collect(env, govuk)
    api.answers.clear()
    outcome = await collect(env, govuk)
    counted = (await stats(env, outcome))["counted"]
    assert sum(each["documents"] for each in counted.values()) == len(WHOLE)


async def test_the_run_counts_documents_that_changed_and_the_list_did_not_say_so(
    env: RunEnvironment, govuk: RegisteredSource, api: GovUk
) -> None:
    """It tells whether a day's list can be trusted. One that changed after the list is none."""
    api.documents[SECTIONS[0]].listed_updated = LONG_AGO - timedelta(days=30)
    api.documents[SECTIONS[1]].listed_updated = LONG_AGO + timedelta(minutes=26)
    api.documents[SECTIONS[2]].updated = datetime.now(UTC)
    api.documents[SECTIONS[2]].listed_updated = LONG_AGO
    outcome = await collect(env, govuk)
    assert outcome.complete
    counted = (await stats(env, outcome))["counted"]
    assert counted["hmrc_manual_section"] == {"documents": 3, "listed_with_another_date": 1}


# --- the later reading ------------------------------------------------------------------------- #


async def read_again(env: RunEnvironment, source: RegisteredSource) -> list[str]:
    """Every document that the collector gets from the last copy alone, as a reading has it."""
    async with env.session_factory() as session:
        [*_, copy] = await copies_of(session, source)
    assert copy.since is not None
    source = as_copied(source, copy)
    answers = CopiedAnswers(env.session_factory, env.blobstore, source, copy)
    policies = source.config.host_policies()
    async with Fetcher(policies, env.blobstore, transport=answers, clock=ManualClock()) as fetcher:
        made = source.create(SourceHttp(fetcher, env.blobstore))
        made.http.last_answers = partial(last_answers, env.session_factory, source, copy.runs)
        made.http.to_ask_again = partial(to_ask_again, env.session_factory, source, copy.runs)
        made.http.copy_began = copy.began
        refs = made.discover(copy.since)
        return [(await made.fetch(ref)).ref.native_id async for ref in refs]


async def test_a_later_reading_finds_every_document_of_a_copy(
    env: RunEnvironment, govuk: RegisteredSource, api: GovUk
) -> None:
    """Also of a list that had to be read twice."""
    added = more(api)

    def move(number: int) -> None:
        if number == 2:
            for path in SECTIONS:
                to_the_end(api, path)

    api.before_page = move
    assert (await collect(env, govuk)).complete
    assert len({url.params["count"] for url in api.lists}) == 2
    asked = list(api.asked)
    assert await read_again(env, govuk) == asked
    assert sorted(asked) == sorted([*WHOLE, *added])


@pytest.mark.parametrize("days", [0, 1, 5, 14])
async def test_a_copy_that_is_read_days_later_asks_for_the_same(
    env: RunEnvironment,
    govuk: RegisteredSource,
    quiet: GovUk,
    monkeypatch: pytest.MonkeyPatch,
    days: int,
) -> None:
    """The reading gets each answer with the time of now, so the slow pass cannot go by that."""
    slow = [*paths_in({todays_slice(NOW)}, 3), *paths_in({(todays_slice(NOW) + days) % 30}, 5)]
    for path in slow:
        quiet.add(path)
    await a_day_later(env, govuk, quiet)
    assert (await collect(env, govuk)).complete
    asked = list(quiet.asked)
    assert set(slow[:3]) < set(asked)

    class Later(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> Self:
            return super().now(tz) + timedelta(days=days)

    monkeypatch.setattr("lawc.fetch.fetcher.datetime", Later)
    assert await read_again(env, govuk) == asked


async def test_a_later_reading_asks_what_that_day_asked(
    env: RunEnvironment, govuk: RegisteredSource, quiet: GovUk
) -> None:
    """Though later copies have answers for the same documents, and the types were changed."""
    [path] = paths_in({(todays_slice(NOW) + 15) % 30}, 1, "late")
    quiet.add(path, "regulation")
    await a_day_later(env, govuk, quiet)
    quiet.documents[path].updated = datetime.now(UTC) - timedelta(hours=20)
    assert (await collect(env, govuk)).complete
    asked = list(quiet.asked)
    assert path in asked
    fewer = {"statutory_guidance": 1, "hmrc_manual": 1, "detailed_guide": 3}
    other = replace(govuk, config=govuk.config.model_copy(update={"document_types": fewer}))
    assert await read_again(env, other) == asked
