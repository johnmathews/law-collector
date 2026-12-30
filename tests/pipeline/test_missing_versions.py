"""What a published run writes down about versions it knows of and could not collect (W75).

The toy source's feed says which version a document is (`language`, `starts`, `name`), as
CELLAR's metadata does, so a document whose file fails still has a date. On a private
Postgres, through the real run and publish.
"""

import json
from collections.abc import Awaitable, Callable
from datetime import date
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import select

from lawc.collectors.registry import RegisteredSource
from lawc.db.models import Run, RunKind, RunStatus, RunVerdict
from lawc.db.models.missing import MissingReason, MissingVersion
from lawc.pipeline import publish_run, release_run, run_pipeline
from lawc.pipeline.staging import StagingSink
from lawc.runs.reparse import reparse_run
from lawc.runs.reuse import rerun_reusing
from lawc.runs.service import RunEnvironment, run_source

if TYPE_CHECKING:
    from tests.pipeline.conftest import FixedVerdict, PipelineHarness
    from tests.runs.conftest import ToyApi

DAY = (date(2026, 1, 1), date(2026, 1, 1))
UNREADABLE = b'{"schema": "toy-1"}'  # a known format, and no text in it


def _add(api: "ToyApi", version: str, starts: str | None, body: bytes | None = None) -> None:
    """Version `version` of the law WET in the feed; the file is `body`, or none (HTTP 404)."""
    said: dict[str, Any] = {"version": version, "language": "nl", "name": f"Name {version}"}
    if starts is not None:
        said["starts"] = starts
    api.add(version, body or b"", work="WET", **said)
    if body is None:
        del api.documents[version]


def _good(version: str, starts: str) -> bytes:
    article = {"number": "1", "heading": None, "text": "Deze wet geldt voor iedereen."}
    body = {
        "schema": "toy-1",
        "id": "WET",
        "version": version,
        "language": "nl",
        "title": "Wet",
        "valid_from": starts,
        "articles": [article],
    }
    return json.dumps(body).encode()


Judge = Callable[[RunVerdict], Awaitable[int]]


@pytest.fixture
def judge(
    run_env: RunEnvironment, toy: RegisteredSource, fixed_verdict: "type[FixedVerdict]"
) -> Judge:
    """Run the toy source and publish the run with a given verdict; the run's id."""

    async def run(verdict: RunVerdict) -> int:
        sessions = run_env.session_factory
        outcome = await run_source(run_env, toy, sink=StagingSink(sessions))
        provider = fixed_verdict(verdict)
        await publish_run(sessions, outcome.run_id, config=toy.config, provider=provider)
        return outcome.run_id

    return run


async def _rows(env: RunEnvironment) -> list[MissingVersion]:
    async with env.session_factory() as session:
        found = await session.scalars(select(MissingVersion).order_by(MissingVersion.native_id))
        return list(found)


async def test_a_published_run_names_the_versions_it_could_not_collect(
    run_env: RunEnvironment, judge: Judge, toy_api: "ToyApi"
) -> None:
    _add(toy_api, "V1", "2020-01-01", _good("V1", "2020-01-01"))
    _add(toy_api, "V2", "2021-01-01", UNREADABLE)
    _add(toy_api, "V3", "2022-01-01")
    _add(toy_api, "V4", None, UNREADABLE)  # the source gives no date: nothing to say

    run_id = await judge(RunVerdict.PUBLISHABLE)

    unread, undelivered = await _rows(run_env)
    assert (unread.native_id, unread.work_native_id, unread.language) == ("V2", "WET", "nl")
    assert (unread.valid_from, unread.name) == (date(2021, 1, 1), "Name V2")
    assert (unread.reason, unread.run_id) == (MissingReason.NOT_READABLE, run_id)
    assert (undelivered.native_id, undelivered.reason) == ("V3", MissingReason.NOT_DELIVERED)


async def test_a_run_that_is_not_published_names_none_until_it_is_released(
    run_env: RunEnvironment, judge: Judge, toy_api: "ToyApi"
) -> None:
    _add(toy_api, "V1", "2020-01-01", _good("V1", "2020-01-01"))
    _add(toy_api, "V2", "2021-01-01", UNREADABLE)

    await judge(RunVerdict.QUARANTINED)
    assert await _rows(run_env) == []
    held = await judge(RunVerdict.HELD)
    assert await _rows(run_env) == []

    await release_run(run_env.session_factory, held)
    assert [row.native_id for row in await _rows(run_env)] == ["V2"]


async def test_storing_the_document_removes_its_row_and_only_its_row(
    run_env: RunEnvironment, judge: Judge, toy_api: "ToyApi"
) -> None:
    _add(toy_api, "V1", "2020-01-01", _good("V1", "2020-01-01"))
    _add(toy_api, "V2", "2021-01-01", UNREADABLE)
    _add(toy_api, "V3", "2022-01-01", UNREADABLE)
    await judge(RunVerdict.PUBLISHABLE)

    toy_api.documents["V2"] = _good("V2", "2021-01-01")
    await judge(RunVerdict.PUBLISHABLE)

    assert [row.native_id for row in await _rows(run_env)] == ["V3"]


async def test_a_second_failure_updates_the_row(
    run_env: RunEnvironment, judge: Judge, toy_api: "ToyApi"
) -> None:
    _add(toy_api, "V1", "2020-01-01", _good("V1", "2020-01-01"))
    _add(toy_api, "V2", "2021-01-01")
    await judge(RunVerdict.PUBLISHABLE)
    [first] = await _rows(run_env)

    toy_api.documents["V2"] = UNREADABLE
    run_id = await judge(RunVerdict.PUBLISHABLE)

    [row] = await _rows(run_env)
    assert (row.reason, row.run_id) == (MissingReason.NOT_READABLE, run_id)
    assert row.observed_at == first.observed_at  # when we first learned of it


async def test_a_stored_document_that_fails_later_is_not_missing(
    run_env: RunEnvironment, judge: Judge, toy_api: "ToyApi", harness: "PipelineHarness"
) -> None:
    """We have its text, or had it: a withdrawn version stays withdrawn, unannounced."""
    _add(toy_api, "V1", "2020-01-01", _good("V1", "2020-01-01"))
    _add(toy_api, "V2", "2021-01-01", _good("V2", "2021-01-01"))
    await judge(RunVerdict.PUBLISHABLE)
    await harness.publish_items(harness.withdrawal("WET", expression_native_id="V2"))

    toy_api.documents["V1"] = toy_api.documents["V2"] = UNREADABLE
    await judge(RunVerdict.PUBLISHABLE)

    assert await _rows(run_env) == []


async def test_a_version_of_a_law_we_do_not_have_is_kept_too(
    run_env: RunEnvironment, judge: Judge, toy_api: "ToyApi"
) -> None:
    """The law may come later, with an older version: the row must be there then."""
    toy_api.add("OTHER")
    _add(toy_api, "V2", "2021-01-01", UNREADABLE)
    await judge(RunVerdict.PUBLISHABLE)
    assert [row.work_native_id for row in await _rows(run_env)] == ["WET"]


async def test_an_id_too_long_or_empty_is_left_out_and_the_run_is_published(
    run_env: RunEnvironment, judge: Judge, toy_api: "ToyApi"
) -> None:
    toy_api.add("OTHER")
    _add(toy_api, "V2", "2021-01-01", UNREADABLE)
    toy_api.items[-1]["version"] = "é" * 1001  # 2,002 bytes
    _add(toy_api, "V4", "2021-01-01", UNREADABLE)
    toy_api.items[-1]["version"] = ""
    _add(toy_api, "V3", "2021-01-01", UNREADABLE)
    toy_api.items[-1]["name"] = "a\0b"
    await judge(RunVerdict.PUBLISHABLE)
    [row] = await _rows(run_env)
    assert (row.native_id, row.name) == ("V3", "a\ufffdb")


async def test_the_whole_pipeline_writes_them(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    for number in range(30):
        toy_api.add(f"D{number}")
    _add(toy_api, "V2", "2021-01-01", UNREADABLE)
    result = await run_pipeline(run_env, toy)
    assert result.publish is not None and result.publish.published, result.publish
    assert [row.native_id for row in await _rows(run_env)] == ["V2"]


async def test_a_row_stays_until_the_document_is_stored(
    run_env: RunEnvironment, judge: Judge, toy_api: "ToyApi"
) -> None:
    """A source may leave a document out for a while (W71). A notice that stays too long does
    less harm than an old text that says nothing."""
    _add(toy_api, "V1", "2020-01-01", _good("V1", "2020-01-01"))
    _add(toy_api, "V2", "2021-01-01", UNREADABLE)
    await judge(RunVerdict.PUBLISHABLE)
    toy_api.items.pop()
    await judge(RunVerdict.PUBLISHABLE)
    assert [row.native_id for row in await _rows(run_env)] == ["V2"]


async def test_an_older_run_released_later_changes_no_row_of_a_newer_one(
    run_env: RunEnvironment, judge: Judge, toy_api: "ToyApi"
) -> None:
    _add(toy_api, "V1", "2020-01-01", _good("V1", "2020-01-01"))
    _add(toy_api, "V2", "2021-01-01")
    _add(toy_api, "V3", "2022-01-01")
    held = await judge(RunVerdict.HELD)
    toy_api.documents["V2"] = UNREADABLE
    toy_api.documents["V3"] = _good("V3", "2022-01-01")
    newer = await judge(RunVerdict.PUBLISHABLE)

    await release_run(run_env.session_factory, held)

    [row] = await _rows(run_env)  # V3 is stored, so the older failure says nothing
    assert (row.native_id, row.reason, row.run_id) == ("V2", MissingReason.NOT_READABLE, newer)


async def test_a_document_stored_under_another_law_is_not_missing(
    run_env: RunEnvironment, judge: Judge, toy_api: "ToyApi"
) -> None:
    _add(toy_api, "V1", "2020-01-01", _good("V1", "2020-01-01"))
    _add(toy_api, "V2", "2021-01-01", UNREADABLE)
    await judge(RunVerdict.PUBLISHABLE)
    toy_api.items[-1]["work"] = "WET-B"
    toy_api.documents["V2"] = _good("V2", "2021-01-01").replace(b'"WET"', b'"WET-B"')
    await judge(RunVerdict.PUBLISHABLE)
    assert await _rows(run_env) == []


async def test_a_backfill_that_reuses_files_names_them_too(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    fixed_verdict: "type[FixedVerdict]",
) -> None:
    _add(toy_api, "V1", "2020-01-01", _good("V1", "2020-01-01"))
    _add(toy_api, "V2", "2021-01-01", UNREADABLE)
    sessions = run_env.session_factory
    dead = await run_source(
        run_env, toy, kind=RunKind.BACKFILL, window=DAY, route="all", sink=StagingSink(sessions)
    )
    async with sessions.begin() as session:  # as a run that died leaves its row
        run = await session.get_one(Run, dead.run_id)
        run.status, run.finished_at, run.stats = RunStatus.RUNNING, None, {}
    ok = fixed_verdict(RunVerdict.PUBLISHABLE)
    await rerun_reusing(run_env, toy, dead.run_id, window=DAY, route="all", verdicts=ok)
    assert [row.native_id for row in await _rows(run_env)] == ["V2"]


async def test_a_reparse_names_them_too_with_those_its_run_could_not_download(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    fixed_verdict: "type[FixedVerdict]",
) -> None:
    _add(toy_api, "V1", "2020-01-01", _good("V1", "2020-01-01"))
    _add(toy_api, "V2", "2021-01-01", UNREADABLE)
    _add(toy_api, "V3", "2022-01-01")
    quarantined = fixed_verdict(RunVerdict.QUARANTINED)
    first = await run_pipeline(
        run_env, toy, kind=RunKind.BACKFILL, window=DAY, route="all", verdicts=quarantined
    )
    assert await _rows(run_env) == []
    ok = fixed_verdict(RunVerdict.PUBLISHABLE)
    await reparse_run(run_env, toy, first.run.run_id, all_documents=True, verdicts=ok)
    rows = [(row.native_id, row.reason) for row in await _rows(run_env)]
    assert rows == [("V2", MissingReason.NOT_READABLE), ("V3", MissingReason.NOT_DELIVERED)]


async def test_a_reparse_of_an_older_run_changes_no_row_of_a_newer_one(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    judge: Judge,
    fixed_verdict: "type[FixedVerdict]",
) -> None:
    """A re-parse has a new id and knows only what the run it reads again knew."""
    _add(toy_api, "V1", "2020-01-01", _good("V1", "2020-01-01"))
    _add(toy_api, "V2", "2021-01-01", UNREADABLE)
    _add(toy_api, "V3", "2022-01-01")
    _add(toy_api, "V4", "2023-01-01", UNREADABLE)
    quarantined = fixed_verdict(RunVerdict.QUARANTINED)
    old = await run_pipeline(
        run_env, toy, kind=RunKind.BACKFILL, window=DAY, route="all", verdicts=quarantined
    )
    del toy_api.documents["V2"]
    toy_api.documents["V3"] = UNREADABLE
    toy_api.items.pop()
    newer = await judge(RunVerdict.PUBLISHABLE)
    after = [
        ("V2", MissingReason.NOT_DELIVERED, newer),
        ("V3", MissingReason.NOT_READABLE, newer),
    ]
    assert [(row.native_id, row.reason, row.run_id) for row in await _rows(run_env)] == after

    ok = fixed_verdict(RunVerdict.PUBLISHABLE)
    outcome = await reparse_run(run_env, toy, old.run.run_id, all_documents=True, verdicts=ok)

    after.append(("V4", MissingReason.NOT_READABLE, old.run.run_id))
    assert [(row.native_id, row.reason, row.run_id) for row in await _rows(run_env)] == after
    assert outcome.summary()["reparse"]["failed_versions"] == 3  # not the list, for a terminal


async def test_what_a_look_back_could_not_collect_is_named_too(
    run_env: RunEnvironment, judge: Judge, toy_api: "ToyApi"
) -> None:
    """The record of a look-back is apart in the run's row (`stats.look_back`)."""
    toy_api.add("OTHER")
    run_id = await judge(RunVerdict.HELD)
    late = ["V2", "WET", "nl", "2021-01-01", None, "not_readable"]
    async with run_env.session_factory.begin() as session:
        run = await session.get_one(Run, run_id)
        run.stats = {**run.stats, "look_back": {"failed_versions": [late]}}
    await release_run(run_env.session_factory, run_id)
    assert [row.native_id for row in await _rows(run_env)] == ["V2"]
