"""The files (PDF, Word) of chosen types of GOV.UK documents, copied after each document.

docs/sources/uk-govuk.md §5. The portal and its file server are made up (`govuk_portal.py`).
"""

import logging
from collections.abc import Callable
from dataclasses import replace
from datetime import date, timedelta
from typing import TYPE_CHECKING, Any

import httpx2
import pytest
from sqlalchemy import func, select

from lawc.blobstore import InMemoryBlobStore
from lawc.collectors.base import NormalizedDocument, ParseError, SourceHttp
from lawc.collectors.base import RawSnapshot as RawFile
from lawc.collectors.registry import RegisteredSource
from lawc.collectors.source_config import LeftOut
from lawc.collectors.uk_govuk import collector
from lawc.db.models import Run, Work
from lawc.db.models.staging import StagedItem
from lawc.fetch import Fetcher, ManualClock
from lawc.runs import read_copies
from lawc.runs.collect_only import CopyOutcome, collect
from lawc.runs.copies import OTHER_ROUTE, answers_of, copies_of
from lawc.runs.service import RunEnvironment

if TYPE_CHECKING:
    from tests.collectors.uk_govuk.govuk_portal import (
        FILES,
        GUIDANCE,
        MANUAL,
        NOW,
        OLD,
        PAGE,
        SECTIONS,
        GovUk,
        html,
        pdf,
    )
    from tests.collectors.uk_govuk.test_govuk_copies import (
        KilledError,
        days_ago,
        paths_in,
        read_again,
        reasons,
        rows,
        slice_of,
        stats,
        todays_slice,
    )
else:  # pytest puts this folder on the path, not the repository
    from govuk_portal import (
        FILES,
        GUIDANCE,
        MANUAL,
        NOW,
        OLD,
        PAGE,
        SECTIONS,
        GovUk,
        html,
        pdf,
    )
    from test_govuk_copies import (
        KilledError,
        days_ago,
        paths_in,
        read_again,
        reasons,
        rows,
        slice_of,
        stats,
        todays_slice,
    )

RULE = "/government/publications/rule"
TOWING, OLD_CODE, RULE_1, RULE_2 = (
    f"{FILES}/media/{name}" for name in ("towing.pdf", "old.pdf", "rule.pdf", "annex.docx")
)
WHOLE = [
    *(MANUAL, *SECTIONS),
    *(GUIDANCE, PAGE, TOWING),
    *(OLD, OLD_CODE),
    *(RULE, RULE_1, RULE_2),
]
"""What a first copy asks, in this order."""


@pytest.fixture
def library(api: GovUk) -> GovUk:
    """The made-up portal, with files: also one of a type whose files are not copied. All of it
    changed today, so each day asks all of it."""
    api.documents[GUIDANCE].attachments = [api.file("towing.pdf"), html(PAGE)]
    api.documents[OLD].attachments = [api.file("old.pdf")]
    api.documents[SECTIONS[0]].attachments = [api.file("form.pdf")]
    api.add(RULE, "regulation", attachments=[api.file("rule.pdf"), api.file("annex.docx")])
    for document in api.documents.values():
        document.updated = NOW - timedelta(hours=1)
    return api


def many(api: GovUk, count: int) -> list[str]:
    """A regulation with so many files more. Their addresses."""
    made = [api.file(f"many{n}.pdf") for n in range(count)]
    api.add("/government/publications/many", "regulation", attachments=made)
    return [each["url"] for each in made]


async def counted(env: RunEnvironment, outcome: CopyOutcome) -> dict[str, Any]:
    found: dict[str, Any] = (await stats(env, outcome))["counted"]
    return found


def again(api: GovUk) -> None:
    for asked in (api.order, api.asked, api.files_asked, api.files_sent):
        asked.clear()


# --- a first copy ------------------------------------------------------------------------------ #


async def test_the_files_come_right_after_their_document_and_nothing_is_published(
    env: RunEnvironment, filing: RegisteredSource, library: GovUk
) -> None:
    outcome = await collect(env, filing)
    assert outcome.complete, outcome.copies["why"]
    assert library.order == WHOLE
    found = {row.request_key: row for row in await rows(env, outcome)}
    for address in (TOWING, OLD_CODE, RULE_1, RULE_2):
        row = found[address]
        assert row.raw_sha256 is not None
        assert await env.blobstore.get(row.raw_sha256) == library.files[address]
    async with env.session_factory() as session:
        for model in (StagedItem, Work):
            assert await session.scalar(select(func.count()).select_from(model)) == 0


async def test_a_type_that_is_not_named_gets_no_files(
    env: RunEnvironment, filing: RegisteredSource, library: GovUk
) -> None:
    """One name more in `files_of` is all that it takes."""
    await collect(env, filing)
    form = f"{FILES}/media/form.pdf"
    assert form not in library.files_asked
    again(library)
    named = (*filing.config.files_of, "hmrc_manual_section")
    source = replace(filing, config=filing.config.model_copy(update={"files_of": named}))
    await collect(env, source)
    assert form in library.files_asked


async def test_the_file_server_is_not_asked_for_a_web_page(
    env: RunEnvironment, filing: RegisteredSource, library: GovUk
) -> None:
    """Then the fetch layer knows that a web page is no file."""
    await collect(env, filing)
    [accept] = library.file_accepts
    assert accept is not None
    assert "html" not in accept
    assert "*/*" not in accept


async def test_a_file_is_asked_once_whoever_names_it(
    env: RunEnvironment, filing: RegisteredSource, library: GovUk
) -> None:
    """Twice in one document, and in documents of two types."""
    shared = library.documents[GUIDANCE].attachments[0]
    library.documents[GUIDANCE].attachments.append(shared)
    library.documents[RULE].attachments.append(shared)
    outcome = await collect(env, filing)
    assert outcome.complete
    assert library.order == WHOLE
    said = await counted(env, outcome)
    assert said["statutory_guidance"]["files_copied"] == 2
    assert said["regulation"]["files_copied"] == 2


async def test_the_files_of_an_attached_page_are_counted_and_not_copied(
    env: RunEnvironment, filing: RegisteredSource, library: GovUk
) -> None:
    library.documents[PAGE].attachments = [library.file("inner.pdf")]
    outcome = await collect(env, filing)
    assert library.order == WHOLE
    assert (await counted(env, outcome))["html_publication"]["files"] == 1


# --- the days after it ------------------------------------------------------------------------- #


async def test_the_next_day_stores_no_file_twice(
    env: RunEnvironment, filing: RegisteredSource, library: GovUk
) -> None:
    await collect(env, filing)
    await days_ago(env, 1)
    again(library)
    second = await collect(env, filing)
    assert second.complete, second.copies["why"]
    assert library.order == WHOLE
    assert library.files_sent == []
    assert second.copies["new_files"] == 0
    found = {row.request_key: row for row in await rows(env, second)}
    assert (found[TOWING].status, found[TOWING].raw_sha256 is None) == (304, False)
    said = (await counted(env, second))["regulation"]
    assert said["files_copied"] == 2
    assert said["files_copied_bytes"] == len(library.files[RULE_1]) + len(library.files[RULE_2])


async def test_a_file_that_is_replaced_under_a_new_address_is_a_second_file(
    env: RunEnvironment, filing: RegisteredSource, library: GovUk
) -> None:
    await collect(env, filing)
    await days_ago(env, 1)
    del library.files[TOWING]
    library.documents[GUIDANCE].attachments[0] = library.file("towing-2.pdf")
    library.documents[GUIDANCE].updated = NOW
    again(library)
    second = await collect(env, filing)
    assert second.complete, second.copies["why"]
    assert library.files_sent == [f"{FILES}/media/towing-2.pdf"]
    assert TOWING not in library.files_asked
    async with env.session_factory() as session:
        runs = [copy.runs for copy in await copies_of(session, filing)]
        kept = [{row.request_key for row in await answers_of(session, run)} for run in runs]
    assert [TOWING in keys for keys in kept] == [True, False]  # the old one stays in its copy


async def test_a_file_that_changed_at_its_old_address_is_found(
    env: RunEnvironment, filing: RegisteredSource, library: GovUk
) -> None:
    await collect(env, filing)
    await days_ago(env, 1)
    library.files[RULE_1] = b"%PDF-1.7 rule.pd2"
    second = await collect(env, filing)
    assert second.complete
    [row] = [row for row in await rows(env, second) if row.request_key == RULE_1]
    assert row.raw_sha256 is not None
    assert await env.blobstore.get(row.raw_sha256) == library.files[RULE_1]


# --- going on ---------------------------------------------------------------------------------- #


@pytest.mark.parametrize("asked", [5, 6, 7, 9, 10, 11])
async def test_a_run_that_was_stopped_goes_on_and_asks_no_file_again(
    env: RunEnvironment, filing: RegisteredSource, library: GovUk, asked: int
) -> None:
    """Also between a document and its file: the answer that is taken over names it."""

    async def handle(request: httpx2.Request) -> httpx2.Response:
        if len(library.order) == asked and "search.json" not in request.url.path:
            raise KilledError
        return await library.handle(request)

    with pytest.raises(KilledError):
        await collect(replace(env, transport=httpx2.MockTransport(handle)), filing)
    await days_ago(env, 2)
    outcome = await collect(env, filing)
    assert outcome.complete, outcome.copies["why"]
    assert library.order == WHOLE
    assert outcome.copies["taken_over"] == asked
    said = await counted(env, outcome)
    assert said["statutory_guidance"]["files_copied"] == 2
    assert said["regulation"]["files_copied"] == 2


# --- what is right and what is not ------------------------------------------------------------- #


@pytest.mark.parametrize("status", [404, 410, 406])
async def test_a_file_that_is_not_there_is_an_answer(
    env: RunEnvironment, filing: RegisteredSource, library: GovUk, status: int
) -> None:
    library.file_answers[TOWING] = httpx2.Response(status, json={"status": "not found"})
    outcome = await collect(env, filing)
    assert outcome.complete, outcome.copies["why"]
    assert outcome.copies["without_file"] == 1
    assert library.order == WHOLE
    said = (await counted(env, outcome))["statutory_guidance"]
    assert (said["files_not_there"], said["files_copied"]) == (1, 1)


@pytest.mark.parametrize("status", [404, 406])
async def test_many_files_that_are_not_there_are_a_gap_until_they_are_back(
    env: RunEnvironment, filing: RegisteredSource, library: GovUk, status: int
) -> None:
    gone = many(library, 21)
    library.file_answers = {url: httpx2.Response(status) for url in gone}
    first = await collect(env, filing)
    assert reasons(first) == "21 of 23 files of type regulation are not there"
    again(library)
    library.file_answers = {}
    second = await collect(env, filing)
    assert second.complete, second.copies["why"]
    assert library.order == gone


FAULTS: dict[str, Any] = {
    "are not there": lambda each: (each, httpx2.Response(404)),
    "have another size than stated": lambda each: (each, httpx2.Response(200, content=b"%PDF-1")),
    "are not on the file server": lambda each: (each | {"url": "https://example.org/x"}, None),
}


@pytest.mark.parametrize("fault", FAULTS)
@pytest.mark.parametrize("count", [4, 5])
async def test_a_day_on_which_no_file_of_a_type_is_right_is_a_gap(
    env: RunEnvironment, filing: RegisteredSource, library: GovUk, fault: str, count: int
) -> None:
    """A day asks few regulations, so a server that lost them all would never reach 20."""
    files = [library.file(f"only{n}.pdf") for n in range(count)]
    made = [FAULTS[fault](each) for each in files]
    library.documents[RULE].attachments = [each for each, _ in made]
    library.file_answers = {each["url"]: answer for each, answer in made if answer is not None}
    outcome = await collect(env, filing)
    expected = [] if count == 4 else [f"all 5 files of type regulation {fault}"]
    assert outcome.copies["why"] == expected


@pytest.mark.parametrize("fault", FAULTS)
async def test_one_good_file_is_enough(
    env: RunEnvironment, filing: RegisteredSource, library: GovUk, fault: str
) -> None:
    made = [FAULTS[fault](library.file(f"most{n}.pdf")) for n in range(6)]
    library.documents[RULE].attachments += [each for each, _ in made]
    library.file_answers = {each["url"]: answer for each, answer in made if answer is not None}
    outcome = await collect(env, filing)
    assert outcome.complete, outcome.copies["why"]


async def test_a_file_that_was_not_there_is_asked_again_by_the_next_copy(
    env: RunEnvironment, filing: RegisteredSource, later: GovUk
) -> None:
    """It can be named a moment before the server has it, and its document does not change then."""
    guidance, _, rule = list(later.documents)[2:5]
    a, _, c, d, _ = later.files
    later.file_answers = {a: httpx2.Response(404), c: httpx2.Response(404)}
    first = await collect(env, filing)
    assert first.complete, first.copies["why"]
    assert first.copies["ask_again"] == {
        a: f"statutory_guidance {guidance}",
        c: f"regulation {rule}",
    }
    await days_ago(env, 1)
    again(later)
    del later.file_answers[a]
    second = await collect(env, filing)
    assert second.complete, second.copies["why"]
    # The guidance brings its page too. A document is asked once, whatever it lacks.
    assert sorted(later.order) == sorted([MANUAL, guidance, PAGE, a, rule, c, d])
    assert second.copies["ask_again"] == {c: f"regulation {rule}"}
    assert (await counted(env, second))["regulation"]["files_still_not_there"] == 1

    await days_ago(env, 1)
    again(later)
    later.file_answers = {}
    third = await collect(env, filing)
    assert third.complete, third.copies["why"]
    assert sorted(later.order) == sorted([MANUAL, rule, c, d])
    assert "ask_again" not in third.copies
    asked = list(later.order)
    assert await read_again(env, filing) == asked


async def test_a_file_of_a_page_is_asked_through_the_document_of_the_list(
    env: RunEnvironment, filing: RegisteredSource, later: GovUk
) -> None:
    """Once the files of pages are copied too: the list does not name the page."""
    config = filing.config.model_copy(update={"files_of": ("html_publication",)})
    guidance = list(later.documents)[2]
    lost = later.file("lost.pdf")
    later.documents[PAGE].attachments = [lost]
    later.file_answers = {lost["url"]: httpx2.Response(404)}
    outcome = await collect(env, replace(filing, config=config))
    assert outcome.copies["ask_again"] == {lost["url"]: f"html_publication {guidance}"}


async def test_files_that_are_really_gone_are_no_gap_on_a_quiet_day(
    env: RunEnvironment, filing: RegisteredSource, later: GovUk
) -> None:
    """Nothing else of the type is asked then, so all files of the day are missing."""
    rule = list(later.documents)[4]
    dead = [later.file(f"dead{n}.pdf") for n in range(6)]
    [good] = paths_in({slice_of(rule)}, 1, "good")
    later.add(good, "regulation", attachments=later.documents[rule].attachments)
    later.documents[rule].attachments = dead
    later.file_answers = {each["url"]: httpx2.Response(404) for each in dead}
    assert (await collect(env, filing)).complete
    for _ in range(2):
        await days_ago(env, 1)
        again(later)
        outcome = await collect(env, filing)
        assert outcome.complete, outcome.copies["why"]
        assert later.order == [rule, *(each["url"] for each in dead), MANUAL]
        said = (await counted(env, outcome))["regulation"]
        assert said["files_still_not_there"] == 6
        assert "files_not_there" not in said


async def test_files_that_are_still_gone_do_not_count_among_those_of_the_day(
    env: RunEnvironment, filing: RegisteredSource, later: GovUk
) -> None:
    rule = list(later.documents)[4]
    _, _, c, _, _ = later.files
    later.file_answers = {c: httpx2.Response(404)}
    assert (await collect(env, filing)).complete
    await days_ago(env, 1)
    later.file_answers |= {url: httpx2.Response(404) for url in many(later, 21)}
    later.documents["/government/publications/many"].updated = NOW
    later.documents[rule].attachments = [pdf("c.pdf"), pdf("d.pdf", size=len(b"%PDF-1.7 d.pdf"))]
    later.documents[rule].updated = NOW
    # 21 new ones and d. The one that was not there before is no part of it.
    outcome = await collect(env, filing)
    assert reasons(outcome) == "21 of 22 files of type regulation are not there"


async def test_files_that_stay_away_add_up_to_a_gap(
    env: RunEnvironment,
    filing: RegisteredSource,
    later: GovUk,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(collector, "MOST_NOT_THERE_IN_ALL", 2)
    guidance, _, rule = list(later.documents)[2:5]
    a, _, c, d, _ = later.files
    later.file_answers = {a: httpx2.Response(404), c: httpx2.Response(404)}
    assert (await collect(env, filing)).complete
    await days_ago(env, 1)
    later.file_answers[d] = httpx2.Response(404)
    outcome = await collect(env, filing)
    assert reasons(outcome) == "3 files in all are not there"
    assert guidance and rule


async def test_the_address_of_a_file_is_looked_at_as_it_is_sent(
    env: RunEnvironment, filing: RegisteredSource, library: GovUk
) -> None:
    """A letter such as "é" goes over the line in another form. In that form the file is asked
    once, and a person can leave it out by either."""
    plain, sent = f"{FILES}/media/caf\u00e9.pdf", f"{FILES}/media/caf%C3%A9.pdf"
    library.files[sent] = b"%PDF-1.7 menu"
    both = [pdf("menu", size=13) | {"url": url} for url in (plain, sent)]
    library.documents[RULE].attachments = both
    outcome = await collect(env, filing)
    assert outcome.complete, outcome.copies["why"]
    assert library.files_asked.count(sent) == 1
    assert (await counted(env, outcome))["regulation"]["files_copied"] == 1
    for address in (plain, sent):
        again(library)
        left_out = (LeftOut(address=address, since=date(2027, 1, 1), reason="It is a menu."),)
        update = {"leave_out": left_out}
        without = replace(filing, config=filing.config.model_copy(update=update))
        await collect(env, without)
        assert sent not in library.files_asked


HTML = {"Content-Type": "text/html; charset=utf-8"}
NO_FILES: dict[str, httpx2.Response] = {
    "a web page": httpx2.Response(200, text="<!DOCTYPE html><title>Sorry</title>", headers=HTML),
    "a web page that says it is a PDF": httpx2.Response(
        200, text="<!DOCTYPE html><title>Sorry</title>", headers={"Content-Type": "application/pdf"}
    ),
    "JSON": httpx2.Response(200, json={"_response_info": {"status": "ok"}}),
    "an empty file": httpx2.Response(200, content=b""),
    "a server error": httpx2.Response(500),
    "sent to another host": httpx2.Response(302, headers={"Location": "https://example.org/x.pdf"}),
    "no content": httpx2.Response(204),
}


@pytest.mark.parametrize("case", NO_FILES)
async def test_an_answer_that_is_no_file_is_an_error_and_asked_again(
    env: RunEnvironment, filing: RegisteredSource, library: GovUk, case: str
) -> None:
    """Also when it has the validators of a file: they would bring back the bad one."""
    bad = NO_FILES[case]
    bad.headers["ETag"] = '"bad"'
    library.file_answers[RULE_1] = bad
    first = await collect(env, filing)
    assert reasons(first).endswith("1 document failed (web_page 1)") or reasons(first).endswith(
        "1 document failed (fetch 1)"
    )
    assert set(WHOLE) == set(library.order)  # the file after it came too
    [failed] = (await stats(env, first))["failed_documents"]
    assert failed["url"] == RULE_1
    again(library)
    library.file_answers = {}
    second = await collect(env, filing)
    assert second.complete, second.copies["why"]
    assert library.order == [RULE_1]
    assert (await counted(env, second))["regulation"]["files_copied"] == 2


async def test_a_bad_file_does_not_stay_because_the_server_says_not_changed(
    env: RunEnvironment, filing: RegisteredSource, library: GovUk
) -> None:
    asked: list[str | None] = []

    async def handle(request: httpx2.Request) -> httpx2.Response:
        if str(request.url) != RULE_1:
            return await library.handle(request)
        asked.append(request.headers.get("If-None-Match"))
        if len(asked) == 1:
            return httpx2.Response(200, json={"error": "later"}, headers={"ETag": '"same"'})
        if asked[-1] is not None:
            return httpx2.Response(304, headers={"ETag": '"same"'})
        return httpx2.Response(200, content=library.files[RULE_1], headers={"ETag": '"same"'})

    other = replace(env, transport=httpx2.MockTransport(handle))
    assert not (await collect(other, filing)).complete
    second = await collect(other, filing)
    assert second.complete, second.copies["why"]
    assert asked == [None, '"same"', None]


async def test_a_file_of_json_is_a_file_when_its_document_says_so(
    env: RunEnvironment, filing: RegisteredSource, library: GovUk
) -> None:
    made = library.file("rates.json", b'{"rate": 20}', kind="application/json")
    library.documents[RULE].attachments.append(made)
    outcome = await collect(env, filing)
    assert outcome.complete, outcome.copies["why"]
    assert (await counted(env, outcome))["regulation"]["files_copied"] == 3


async def test_a_file_of_another_size_than_its_document_says_is_kept_and_counted(
    env: RunEnvironment,
    filing: RegisteredSource,
    library: GovUk,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """One document with an old number must not keep every copy incomplete."""
    library.files[RULE_1] += b" and more"
    outcome = await collect(env, filing)
    assert outcome.complete, outcome.copies["why"]
    said = (await counted(env, outcome))["regulation"]
    assert (said["files_of_another_size"], said["files_copied"]) == (1, 2)
    assert said["files_copied_bytes"] == sum(len(library.files[url]) for url in (RULE_1, RULE_2))
    assert RULE_1 in caplog.text
    [row] = [row for row in await rows(env, outcome) if row.request_key == RULE_1]
    assert row.raw_sha256 is not None
    assert await env.blobstore.get(row.raw_sha256) == library.files[RULE_1]


async def test_many_files_of_another_size_are_a_gap_and_asked_again(
    env: RunEnvironment, filing: RegisteredSource, library: GovUk
) -> None:
    """A server that sends the same wrong file for all of them looks like this."""
    wrong = many(library, 21)
    library.file_answers = {url: httpx2.Response(200, content=b"%PDF-1.7 busy") for url in wrong}
    first = await collect(env, filing)
    assert reasons(first) == "21 of 23 files of type regulation have another size than stated"
    again(library)
    library.file_answers = {}
    second = await collect(env, filing)
    assert second.complete, second.copies["why"]
    assert library.order == wrong


async def test_a_file_without_a_stated_size_is_taken_as_it_is(
    env: RunEnvironment, filing: RegisteredSource, library: GovUk
) -> None:
    library.documents[RULE].attachments = [
        library.file("a.pdf", size=None),
        library.file("b.pdf") | {"file_size": "12 kB"},
        library.file("c.pdf") | {"file_size": -1},
    ]
    outcome = await collect(env, filing)
    assert outcome.complete, outcome.copies["why"]
    said = (await counted(env, outcome))["regulation"]
    assert said["files_copied"] == 3
    assert "files_of_another_size" not in said


ELSEWHERE = [
    "https://example.org/x.pdf",
    "http://www.gov.uk/media/x.pdf",
    f"{FILES}.example.org/media/x.pdf",
    f"{FILES}/media/two words.pdf",
    "/media/x.pdf",
    None,
]


async def test_a_file_on_another_host_is_not_asked_and_is_named(
    env: RunEnvironment,
    filing: RegisteredSource,
    library: GovUk,
    caplog: pytest.LogCaptureFixture,
) -> None:
    for address in ELSEWHERE:
        library.documents[RULE].attachments.append(pdf("x") | {"url": address})
    outcome = await collect(env, filing)
    assert outcome.complete, outcome.copies["why"]
    assert library.order == WHOLE
    assert (await counted(env, outcome))["regulation"]["files_elsewhere"] == len(ELSEWHERE)
    for address in ELSEWHERE:
        assert repr(address) in caplog.text
    assert RULE in caplog.text


async def test_many_files_on_another_host_are_a_gap(
    env: RunEnvironment, filing: RegisteredSource, library: GovUk
) -> None:
    """Then the file server has moved."""
    for n in range(21):
        moved = pdf("x") | {"url": f"https://files.example.org/{n}.pdf"}
        library.documents[RULE].attachments.append(moved)
    outcome = await collect(env, filing)
    assert reasons(outcome) == "21 of 23 files of type regulation are not on the file server"


@pytest.mark.parametrize(("missing", "complete"), [(20, True), (21, False)])
async def test_a_few_dead_files_among_many_are_no_gap(
    env: RunEnvironment,
    filing: RegisteredSource,
    library: GovUk,
    monkeypatch: pytest.MonkeyPatch,
    missing: int,
    complete: bool,
) -> None:
    """More than 20, and more than one in 50. In two here, which needs fewer files."""
    gone = many(library, 38)  # and two that are there
    library.file_answers = {url: httpx2.Response(404) for url in gone[:missing]}
    monkeypatch.setattr(collector, "ONE_IN", 2)
    assert (await collect(env, filing)).complete is complete


# --- a file that is too large, and one that a person left out ------------------------------- #


def limited(source: RegisteredSource, limit: int) -> RegisteredSource:
    host = "assets.publishing.service.gov.uk"
    policy = source.config.hosts[host].model_copy(update={"max_body_bytes": limit})
    hosts = {**source.config.hosts, host: policy}
    return replace(source, config=source.config.model_copy(update={"hosts": hosts}))


async def test_a_file_that_is_too_large_fails_by_name_until_a_person_leaves_it_out(
    env: RunEnvironment,
    filing: RegisteredSource,
    library: GovUk,
    caplog: pytest.LogCaptureFixture,
) -> None:
    library.documents[RULE].attachments.append(library.file("large.pdf", b"%PDF" + b"x" * 97))
    source = limited(filing, 100)
    first = await collect(env, source)
    assert reasons(first) == "1 request got no answer; 1 document failed (fetch 1)"
    [failed] = (await stats(env, first))["failed_documents"]
    large = f"{FILES}/media/large.pdf"
    assert failed["url"] == large
    assert "exceeds the 100 bytes limit" in failed["reason"]
    left_out = (LeftOut(address=large, reason="101 bytes", since=date(2027, 1, 3)),)
    without = replace(source, config=source.config.model_copy(update={"leave_out": left_out}))
    again(library)
    with caplog.at_level(logging.WARNING, "lawc.collectors.uk_govuk"):
        second = await collect(env, without)
    assert second.complete, second.copies["why"]
    assert library.files_asked == []
    assert f"{large} (101 bytes)" in caplog.text
    assert "nothing was left out for" not in caplog.text  # it matched a file
    assert (await stats(env, second))["skipped"] == {"left out by a person": 1}


# --- the file server is shut, or down ----------------------------------------------------------- #

REFUSED: dict[str, httpx2.Response] = {
    "403": httpx2.Response(403),
    "a login page": httpx2.Response(
        200, text='<html><form><input type="password"></form></html>', headers=HTML
    ),
    "a long pause": httpx2.Response(429, headers={"Retry-After": "86400"}),
}


@pytest.mark.parametrize("case", REFUSED)
async def test_a_file_server_that_refuses_costs_no_document(
    env: RunEnvironment, filing: RegisteredSource, library: GovUk, case: str
) -> None:
    """A missed day of a document is lost for good, and its text is on the other host. The file
    server itself is not asked again."""
    library.file_answers[TOWING] = REFUSED[case]
    outcome = await collect(env, filing)
    assert outcome.run.status == "succeeded"
    assert library.asked == [path for path in WHOLE if path.startswith("/")]
    assert library.files_asked == [TOWING]
    why = "asked for a pause" if case == "a long pause" else "refused one"
    assert f"3 files were not asked for, as the file server {why}" in reasons(outcome)
    said = await stats(env, outcome)
    assert ("closed_host" in said) is (case != "a long pause")


@pytest.mark.parametrize("case", ["403", "a long pause"])
async def test_while_the_file_server_is_shut_each_day_has_its_documents(
    env: RunEnvironment, filing: RegisteredSource, library: GovUk, case: str
) -> None:
    """With the pace that all processes share: only the owner opens the file server again."""
    shared = replace(env, clock=None)
    library.file_answers[TOWING] = REFUSED[case]
    await collect(shared, filing)
    await days_ago(env, 1)
    again(library)
    outcome = await collect(shared, filing)
    assert library.order == [path for path in WHOLE if path.startswith("/")]
    why = "asked for a pause" if case == "a long pause" else "refused one"
    assert reasons(outcome) == (
        f"1 document failed (fetch 1); 3 files were not asked for, as the file server {why}"
    )


async def test_a_file_server_that_is_down_is_not_asked_for_every_file(
    env: RunEnvironment, filing: RegisteredSource, library: GovUk
) -> None:
    """Each file without an answer takes three tries: a day's files would take hours."""
    down = many(library, 15)
    library.file_answers = {url: httpx2.Response(503) for url in down}
    library.add("/government/publications/next", "regulation")
    outcome = await collect(env, filing)
    assert set(library.files_asked) - {TOWING, OLD_CODE, RULE_1, RULE_2} == set(down[:10])
    assert "/government/publications/next" in library.asked
    assert "5 files were not asked for, as the file server failed 10 times" in reasons(outcome)
    library.file_answers = {}
    again(library)
    second = await collect(env, filing)
    assert second.complete, second.copies["why"]
    assert library.order == down


async def test_a_file_server_that_never_answers_costs_no_document(
    env: RunEnvironment, filing: RegisteredSource, library: GovUk
) -> None:
    """The fetch layer gives up a silent host, and that ends a run. The documents are on the other
    host, which answers."""
    silent = many(library, 15)
    library.add("/government/publications/next", "regulation", attachments=[library.file("z.pdf")])
    clock, tried = ManualClock(), []

    async def handle(request: httpx2.Request) -> httpx2.Response:
        if request.url.host == "www.gov.uk":
            return await library.handle(request)
        tried.append(str(request.url))
        clock.now += 120
        msg = "no answer"
        raise httpx2.ReadTimeout(msg)

    dead = replace(env, clock=clock, transport=httpx2.MockTransport(handle))
    outcome = await collect(dead, filing)
    assert outcome.run.status == "succeeded"
    assert not outcome.complete
    assert "stopped" not in await stats(env, outcome)
    assert library.asked[-1] == "/government/publications/next"
    assert "files were not asked for, as the file server gave no answer" in reasons(outcome)
    assert len(set(tried)) < collector.MOST_FAILED_FILES
    again(library)
    second = await collect(env, filing)
    assert second.complete, second.copies["why"]
    assert set(silent) <= set(library.order)


async def test_ten_bad_files_that_do_not_follow_each_other_stop_nothing(
    env: RunEnvironment, filing: RegisteredSource, library: GovUk
) -> None:
    some = many(library, 24)
    library.file_answers = {url: httpx2.Response(200) for url in some[::2]}
    outcome = await collect(env, filing)
    assert set(some) <= set(library.files_asked)
    assert reasons(outcome) == "12 documents failed (fetch 12)"


@pytest.mark.parametrize("answers", ["bbbbbbbbb-bbbbbbbbb", "---------bb"])
async def test_a_file_that_is_not_there_is_no_failure_in_a_row(
    env: RunEnvironment, filing: RegisteredSource, library: GovUk, answers: str
) -> None:
    """The server answered. `b` is a bad file, and `-` one that is not there."""
    some = many(library, len(answers))
    bad = {"b": httpx2.Response(200), "-": httpx2.Response(404)}
    library.file_answers = {url: bad[one] for url, one in zip(some, answers, strict=True)}
    outcome = await collect(env, filing)
    assert set(some) <= set(library.files_asked)
    failed = answers.count("b")
    assert reasons(outcome) == f"{failed} documents failed (fetch {failed})"


# --- what the run counts ------------------------------------------------------------------------ #


async def test_the_run_counts_what_is_copied_and_what_is_not(
    env: RunEnvironment, filing: RegisteredSource, library: GovUk
) -> None:
    library.documents[SECTIONS[1]].attachments = [pdf("sheet.pdf", 70)]
    outcome = await collect(env, filing)
    said = await counted(env, outcome)
    assert said["regulation"] == {
        "documents": 1,
        "files": 2,
        "files_copied": 2,
        "files_copied_bytes": len(library.files[RULE_1]) + len(library.files[RULE_2]),
    }
    assert said["hmrc_manual_section"] == {
        "documents": 3,
        "files": 2,
        "file_bytes": len(library.files[f"{FILES}/media/form.pdf"]) + 70,
        "only_files": 2,
        "only_files_files": 2,
        "only_files_bytes": len(library.files[f"{FILES}/media/form.pdf"]) + 70,
        "only_files_text": 2 * len("<p>Made up.</p>"),
        "formats": {"application/pdf": 2},
    }


# --- all files in one go ------------------------------------------------------------------------ #


@pytest.fixture
def later(api: GovUk) -> GovUk:
    """A portal of which the first copy has no files. Only the manual changes each day, and no
    other document has its turn in the slow pass of today."""
    others = set(range(30)) - {(todays_slice(NOW) + n) % 30 for n in (-1, 0, 1)}
    api.documents = {MANUAL: api.documents[MANUAL], PAGE: api.documents[PAGE]}
    guidance, old, rule, section, other = paths_in(others, 5, "later")
    api.add(guidance, "statutory_guidance", attachments=[html(PAGE), api.file("a.pdf")])
    api.add(old, "statutory_guidance", withdrawn=True, attachments=[api.file("b.pdf")])
    api.add(rule, "regulation", attachments=[api.file("c.pdf"), api.file("d.pdf")])
    api.add(section, attachments=[api.file("e.pdf")])
    api.add(other)
    return api


async def test_all_files_come_in_one_go_after_a_first_copy_without_them(
    env: RunEnvironment, govuk: RegisteredSource, filing: RegisteredSource, later: GovUk
) -> None:
    first = await collect(env, govuk)
    assert first.complete
    assert later.files_asked == []
    await days_ago(env, 1)
    guidance, old, rule = list(later.documents)[2:5]
    again(later)
    later.lists.clear()

    go = await collect(env, filing, route="files")
    a, b, c, d, _ = later.files
    assert later.order == [guidance, PAGE, a, old, b, rule, c, d]
    assert go.copies["why"] == [OTHER_ROUTE]  # and nothing else is missing
    [asked] = later.lists
    types = [value for name, value in asked.params.multi_items() if name.startswith("filter_")]
    assert types == ["statutory_guidance", "regulation"]
    assert go.copies["new_files"] == 1 + 4  # the list and the files: the documents are the same

    # The daily copy goes on as if that run had not been: its start, and what it asks.
    again(later)
    day = await collect(env, filing)
    assert day.complete, day.copies["why"]
    assert day.run.since is not None
    start = NOW - timedelta(days=1, hours=6)  # the first copy's, less `overlap_hours`
    assert abs(day.run.since - start) < timedelta(hours=1)
    assert day.copies["goes_on_from"] == []
    assert later.order == [MANUAL]


async def test_a_first_copy_that_goes_on_with_files_asks_only_for_what_it_lacks(
    env: RunEnvironment, govuk: RegisteredSource, filing: RegisteredSource, library: GovUk
) -> None:
    """The first copy began before files were copied, and ended incomplete. Going on from it gets
    the files of the documents that it has, so the route `files` has nothing left to do."""
    library.answers[SECTIONS[1]] = httpx2.Response(500)
    first = await collect(env, govuk)
    assert not first.complete
    assert library.files_asked == []
    library.answers.clear()
    again(library)

    on = await collect(env, filing, reuse_run=first.run.run_id)
    assert on.complete, on.copies["why"]
    assert library.order == [SECTIONS[1], TOWING, OLD_CODE, RULE_1, RULE_2]


async def test_the_attached_pages_are_judged_in_a_copy_of_everything_and_not_in_the_one_go_copy(
    env: RunEnvironment, filing: RegisteredSource, library: GovUk
) -> None:
    """The one-go copy asks the documents of some types, so it has only some of the pages. And the
    search knows no pages, also when their own files are wanted."""
    types = {**filing.config.document_types, "html_publication": 5}
    update = {"document_types": types, "files_of": (*filing.config.files_of, "html_publication")}
    source = replace(filing, config=filing.config.model_copy(update=update))
    whole = await collect(env, source)
    assert reasons(whole) == (
        "the copy has 1 documents of type html_publication, and at least 5 are expected"
    )
    go = await collect(env, source, route="files")
    assert go.copies["why"] == [OTHER_ROUTE]
    asked = [value for url in library.lists for value in url.params.multi_items()]
    assert ("filter_content_store_document_type[]", "regulation") in asked
    assert "html_publication" not in {value for _, value in asked}


async def test_the_one_go_copy_goes_on_after_a_stop_and_ends_with_what_was_missing(
    env: RunEnvironment, govuk: RegisteredSource, filing: RegisteredSource, later: GovUk
) -> None:
    await collect(env, govuk)
    c = f"{FILES}/media/c.pdf"
    later.file_answers[c] = httpx2.Response(500)
    first = await collect(env, filing, route="files")
    assert "1 document failed (fetch 1)" in first.copies["why"]
    again(later)
    later.file_answers.clear()
    second = await collect(env, filing, route="files")
    assert second.copies["why"] == [OTHER_ROUTE]
    assert later.order == [c]


async def test_a_type_that_is_added_later_gets_its_files_in_one_go(
    env: RunEnvironment, filing: RegisteredSource, later: GovUk
) -> None:
    await collect(env, filing)
    await days_ago(env, 1)
    again(later)
    named = (*filing.config.files_of, "hmrc_manual_section")
    source = replace(filing, config=filing.config.model_copy(update={"files_of": named}))
    go = await collect(env, source, route="files")
    assert go.copies["why"] == [OTHER_ROUTE]
    assert sorted(later.files_asked) == sorted(later.files)
    assert later.files_sent == [f"{FILES}/media/e.pdf"]


async def test_a_list_of_few_types_in_which_nothing_changed_is_no_gap_of_the_one_go_copy(
    env: RunEnvironment, filing: RegisteredSource, later: GovUk
) -> None:
    """It asks every document, so no date of the list decides anything. A list that is too
    short is a gap all the same."""
    await collect(env, filing)
    assert (await collect(env, filing, route="files")).copies["why"] == [OTHER_ROUTE]
    source = filing.config.model_copy(
        update={"document_types": filing.config.document_types | {"regulation": 2}}
    )
    short = await collect(env, replace(filing, config=source), route="files")
    assert (
        "the list names 1 documents of type regulation, and at least 2 are expected"
        in (short.copies["why"])
    )


async def test_each_reference_names_the_route_that_it_came_by(
    env: RunEnvironment, filing: RegisteredSource, library: GovUk
) -> None:
    policies = filing.config.host_policies()
    async with Fetcher(
        policies, env.blobstore, transport=env.transport, clock=ManualClock()
    ) as fetcher:
        for route in ("api", "files"):
            made = filing.create(SourceHttp(fetcher, env.blobstore))
            found = set()
            async for ref in made.discover(NOW - timedelta(days=3), route=route):
                found.add((ref.route, ref.hints["type"] == "file"))
                await made.fetch(ref)
            assert found == {(route, False), (route, True)}


def test_without_a_type_there_is_no_route_for_files(
    govuk: RegisteredSource, filing: RegisteredSource
) -> None:
    assert [route.name for route in govuk.create().routes()] == ["api"]
    routes = filing.create().routes()
    assert [route.name for route in routes] == ["api", "files"]
    hosts = {"www.gov.uk", "assets.publishing.service.gov.uk"}
    assert all(set(route.hosts) == hosts for route in routes)


# --- the later reading ------------------------------------------------------------------------- #


async def test_a_later_reading_finds_every_file_of_a_copy(
    env: RunEnvironment, filing: RegisteredSource, library: GovUk
) -> None:
    await collect(env, filing)
    assert await read_again(env, filing) == WHOLE


@pytest.fixture
def reading(monkeypatch: pytest.MonkeyPatch) -> Callable[[RegisteredSource], RegisteredSource]:
    """Gives a source a reader, which refuses each document: what is asked for is the question."""

    class NoCollector: ...

    def parse(self: object, raw: RawFile) -> NormalizedDocument:
        raise ParseError(raw.ref.native_id)

    monkeypatch.setattr(read_copies, "CollectorWithoutReader", NoCollector)
    monkeypatch.setattr(collector.GovUkCollector, "parse", parse)

    def read(source: RegisteredSource) -> RegisteredSource:
        config = source.config.model_copy(update={"read_copies": True})
        return replace(source, config=config)

    return read


async def failures(env: RunEnvironment, run_id: int) -> tuple[dict[str, int], list[str]]:
    async with env.session_factory() as session:
        run = await session.get_one(Run, run_id)
    return run.stats["failures"], [one["native_id"] for one in run.stats["failed_documents"]]


async def test_each_copy_is_read_with_the_types_whose_files_it_has(
    env: RunEnvironment,
    govuk: RegisteredSource,
    filing: RegisteredSource,
    later: GovUk,
    reading: Callable[[RegisteredSource], RegisteredSource],
) -> None:
    """The first copy has no files, the second has those of every document of two types, and the
    setting names a third type by the time they are read."""
    await collect(env, govuk)
    first = list(later.order)
    await days_ago(env, 1)
    again(later)
    await collect(env, filing, route="files")
    go = list(later.order)
    named = {"files_of": (*filing.config.files_of, "hmrc_manual_section")}
    now = reading(replace(filing, config=filing.config.model_copy(update=named)))
    for expected in (first, go):
        again(later)
        read = await read_copies.read_copy(env, now)
        assert later.order == []
        assert await failures(env, read.outcome.run.run_id) == ({"parse": len(expected)}, expected)
        async with env.session_factory.begin() as session:  # give it up, for the next one
            run = await session.get_one(Run, read.outcome.run.run_id)
            run.stats = {**run.stats, "closed": {"at": NOW.isoformat(), "reason": "test"}}


async def test_the_row_of_a_copy_names_the_types_whose_files_it_has(
    env: RunEnvironment, govuk: RegisteredSource, filing: RegisteredSource, library: GovUk
) -> None:
    with_files = await collect(env, filing)
    assert with_files.copies["files_of"] == ["statutory_guidance", "regulation"]
    assert "files_of" not in (await collect(env, govuk)).copies
    async with env.session_factory() as session:
        found = [copy.files_of for copy in await copies_of(session, filing)]
    assert found == [("statutory_guidance", "regulation"), ()]


async def test_a_web_page_in_place_of_a_file_is_not_stored(
    env: RunEnvironment, filing: RegisteredSource, library: GovUk
) -> None:
    library.file_answers[RULE_1] = NO_FILES["a web page"]
    found = {row.request_key: row for row in await rows(env, await collect(env, filing))}
    assert found[RULE_1].raw_sha256 is None
    assert isinstance(env.blobstore, InMemoryBlobStore)
    assert len(env.blobstore) == len(found) - 1
