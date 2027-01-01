"""One day's copy of GOV.UK, through `lawc.runs.collect_only.collect`.

docs/sources/uk-govuk.md §4. The portal is made up (`conftest.py`).
"""

import hashlib
import logging
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any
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
from lawc.runs.copies import copies_of
from lawc.runs.read_copies import CopiedAnswers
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


def todays_slice(since: datetime) -> int:
    return since.astimezone(LONDON).date().toordinal() % 30


def paths_in(slices: set[int], count: int, name: str = "slow") -> list[str]:
    """Made-up addresses whose turn in the slow pass comes on one of these days."""
    found = (f"{MANUAL}/{name}{n}" for n in range(10_000))
    chosen = [path for path in found if slice_of(path) in slices]
    return chosen[:count]


@pytest.fixture
def quiet(api: GovUk) -> GovUk:
    """A portal where only the manual changes, and no turn of the slow pass is today's: the
    documents that the other tests know by name would be asked on some days and not on others."""
    since = NOW - timedelta(days=3)
    others = set(range(30)) - {(todays_slice(since) + n) % 30 for n in (-1, 0, 1)}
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
    since = NOW - timedelta(days=3)
    today = todays_slice(since)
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


async def test_thirty_days_ask_everything_once(
    env: RunEnvironment, govuk: RegisteredSource, api: GovUk
) -> None:
    api.documents = {f"{MANUAL}/n{n}": api.add(f"{MANUAL}/n{n}") for n in range(40)}
    start = datetime(2027, 3, 1, 10, tzinfo=UTC)
    asked = []
    async with Fetcher(
        govuk.config.host_policies(),
        env.blobstore,
        transport=env.transport,
        clock=ManualClock(),
    ) as fetcher:
        for day in range(30):
            made = govuk.create(SourceHttp(fetcher, env.blobstore))
            asked += [ref.native_id async for ref in made.discover(start + timedelta(days=day))]
    assert sorted(asked) == sorted(api.documents)


def test_the_slices_are_the_same_in_every_process_and_go_by_the_london_day() -> None:
    assert collector.slice_of("/hmrc-internal-manuals/capital-gains-manual/cg56466") == SLICE_CG
    assert collector.slice_of("/guidance/vat-guide-notice-700") == SLICE_VAT
    before = collector.due_slice(datetime(2027, 7, 1, 22, 59, tzinfo=UTC))
    after = collector.due_slice(datetime(2027, 7, 1, 23, 1, tzinfo=UTC))  # 2 July in London
    assert before == date(2027, 7, 1).toordinal() % 30
    assert after == (before + 1) % 30


SLICE_CG, SLICE_VAT = 4, 1


async def test_a_document_counts_as_changed_from_the_start_on(
    env: RunEnvironment, govuk: RegisteredSource, quiet: GovUk
) -> None:
    """The search gives its times in London's own offset."""
    since = NOW - timedelta(days=3)
    others = {(todays_slice(since) + 15) % 30}
    on, before = paths_in(others, 2, "edge")
    at = since.replace(microsecond=0)
    quiet.add(on, updated=at.astimezone(ZoneInfo("Asia/Tokyo")))
    quiet.add(before, updated=at - timedelta(seconds=1))
    await collect(env, govuk, since=at)
    assert quiet.asked == [MANUAL, on]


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
    await collect(env, govuk, since=NOW - timedelta(days=3))
    assert quiet.asked == [MANUAL, path]
    assert "1 document without a date" in caplog.text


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


async def test_a_list_that_stands_still_is_a_gap(
    env: RunEnvironment, govuk: RegisteredSource, quiet: GovUk
) -> None:
    """Something changes every day. A search that is days behind is whole, and names nothing."""
    assert (await collect(env, govuk)).complete
    await days_ago(env, 1)
    quiet.documents[MANUAL].listed_updated = NOW - timedelta(days=5)
    said = reasons(await collect(env, govuk))
    assert said.startswith("the list names no change since ")


async def test_an_address_that_cannot_be_asked_is_a_gap_and_is_named(
    env: RunEnvironment,
    govuk: RegisteredSource,
    api: GovUk,
    caplog: pytest.LogCaptureFixture,
) -> None:
    wrong = ["https://www.example.org/else", "", "/two words", "//www.example.org/x", "no-slash"]

    def links(number: int, start: int, page: dict[str, Any]) -> Any:
        for row in page["results"]:
            if row["link"].startswith("/wrong/"):
                row["link"] = wrong[int(row["link"][-1])]
        return page

    for n in range(len(wrong)):
        api.add(f"/wrong/{n}")
    api.pages = links
    outcome = await collect(env, govuk)
    said = reasons(outcome)
    assert said.startswith("5 documents cannot be asked, as their address is missing or wrong: ")
    assert said.count("; ") == 0
    assert len(said) < 400
    assert api.asked == WHOLE
    assert {url.params["count"] for url in api.lists} == {"6"}
    for each in wrong:
        assert repr(each) in caplog.text
    assert (await stats(env, outcome))["skipped"] == {"no address that can be asked": 5}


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


async def test_an_attachment_without_an_address_is_a_gap(
    env: RunEnvironment, govuk: RegisteredSource, api: GovUk
) -> None:
    elsewhere = html("https://example.org/page")
    api.documents[GUIDANCE].attachments += [{"attachment_type": "html", "title": "x"}, elsewhere]
    outcome = await collect(env, govuk)
    assert reasons(outcome).startswith("2 documents cannot be asked")
    assert GUIDANCE in reasons(outcome)
    assert api.asked == WHOLE


async def test_the_attachments_of_a_document_in_the_slice_come_with_it(
    env: RunEnvironment, govuk: RegisteredSource, quiet: GovUk
) -> None:
    since = NOW - timedelta(days=3)
    [parent] = paths_in({todays_slice(since)}, 1)
    [page] = paths_in({(todays_slice(since) + 15) % 30}, 1, "page")
    quiet.add(parent, "statutory_guidance", attachments=[html(page)])
    quiet.add(page, "html_publication", listed=False)
    await collect(env, govuk, since=since)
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
    """Every document that the collector gets from the last copy alone."""

    async def read() -> AsyncIterator[str]:
        async with env.session_factory() as session:
            [*_, copy] = await copies_of(session, source)
        assert copy.since is not None
        answers = CopiedAnswers(env.session_factory, env.blobstore, source, copy)
        policies = source.config.host_policies()
        async with Fetcher(
            policies, env.blobstore, transport=answers, clock=ManualClock()
        ) as fetcher:
            made = source.create(SourceHttp(fetcher, env.blobstore))
            async for ref in made.discover(copy.since):
                yield (await made.fetch(ref)).ref.native_id

    return [path async for path in read()]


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
