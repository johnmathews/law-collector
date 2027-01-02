"""W88: every text that a run reads is compared with its file a second time."""

import asyncio
import json
import threading
from collections.abc import Callable, Collection, Coroutine, Iterable
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from functools import partial
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, ClassVar
from zoneinfo import ZoneInfo

import pytest
from prometheus_client import CollectorRegistry
from sqlalchemy import func, literal, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from lawc import cli
from lawc.collectors.base import BaseCollector, NormalizedDocument, RawSnapshot
from lawc.collectors.registry import RegisteredSource, Registry
from lawc.db.models import (
    Expression,
    ProvisionVersion,
    Run,
    RunKind,
    RunStatus,
    RunVerdict,
    Tombstone,
    TombstoneReason,
)
from lawc.db.models.text_check import CheckState, SettledHow, TextCheck
from lawc.db.text_check import (
    Finding,
    count_open,
    count_unread,
    name_as_published,
    note_checked,
    open_rows,
    open_texts,
    record_findings,
    settle,
    settle_unread,
    word_for,
    write_unsaved,
)
from lawc.pipeline import service
from lawc.pipeline.publish import release_run
from lawc.pipeline.service import PipelineOutcome, run_pipeline
from lawc.pipeline.verdicts import RunReview, Verdict
from lawc.runs import check_texts, source_metrics, text_check
from lawc.runs.service import RunEnvironment
from lawc.runs.source_metrics import SourceFigures, show_sources
from lawc.runs.text_check import Live, ShownText, TextChecks, check_open, write_down, wrong_in

if TYPE_CHECKING:
    from tests.runs.conftest import ToyApi

WINDOW = (date(2026, 1, 1), date(2026, 1, 1))


@dataclass
class Found:
    kinds: dict[str, int] = field(default_factory=dict)
    sample: dict[str, str] = field(default_factory=dict)
    unknown: dict[str, int] = field(default_factory=dict)
    contradicts: int = 0
    other_number: int = 0
    by_name: int = 0


@pytest.fixture
def unchecked(toy: RegisteredSource, monkeypatch: pytest.MonkeyPatch) -> RegisteredSource:
    """A source of milestone 1 that has no second reading yet."""
    monkeypatch.setattr(toy.collector_class, "checks", None)
    return toy


@pytest.fixture
def checked(toy: RegisteredSource) -> RegisteredSource:
    """The toy source with a second reading: the words `WRONG`, `BROKEN` and so on in a file
    make it say so, unless `right` has them."""

    class Checked(toy.collector_class):  # type: ignore[name-defined,misc]
        checks: ClassVar[None] = None
        right: ClassVar[set[str]] = set()
        days: ClassVar[list[date]] = []

        @staticmethod
        def second_reading(
            body: bytes, shown: Iterable[ShownText], deleted: Collection[str], *, on: date
        ) -> Found | None:
            Checked.days.append(on)
            data = json.loads(body)
            words = {word for a in data["articles"] for word in a["text"].split()} - Checked.right
            if "BROKEN" in words:
                msg = "the check has a fault \x00"
                raise RecursionError(msg)
            if "PAPER" in words:
                return None
            assert [unit.text for unit in shown] == [a["text"] for a in data["articles"]]
            unknown = {"change NEW": 2} if "NEW" in words else {}
            wrong = {"extra": 5} if "WRONG" in words else {}
            if "TYPO" in words and not wrong:
                return Found({}, {"number": "art_3 has the title 2"}, contradicts=1)
            if "PLACE" in words and not wrong:
                both = {"number": "art_3 has the title 2"} if "BOTH" in words else {}
                says = both | {"other_number": "anx_2 has the title 4"}
                return Found({}, says, contradicts=len(both), other_number=3)
            sample = {"extra": "WRONG \x00"} if wrong else {}
            return Found(wrong, sample, unknown, by_name=2 * ("[IE]" in words))

        @staticmethod
        def unknown_names(body: bytes) -> dict[str, int]:
            return {"element NEW": 1} if b"NEW" in body else {}

        @staticmethod
        def is_known(name: str) -> bool:
            return name in Checked.right

    return replace(toy, collector_class=Checked)


async def collect(
    env: RunEnvironment, source: RegisteredSource, *, daily: bool = False, **more: Any
) -> PipelineOutcome:
    if daily:
        return await run_pipeline(env, source, kind=RunKind.MANUAL, **more)
    return await run_pipeline(
        env, source, kind=RunKind.BACKFILL, window=WINDOW, route="all", **more
    )


async def rows(env: RunEnvironment) -> list[TextCheck]:
    async with env.session_factory() as session:
        return list(await session.scalars(select(TextCheck).order_by(TextCheck.id)))


async def stats(env: RunEnvironment, run_id: int) -> dict[str, Any]:
    async with env.session_factory() as session:
        found = (await session.get_one(Run, run_id)).stats
    second = found["second_reading"]
    assert isinstance(second, dict)
    return second


async def released(env: RunEnvironment, outcome: PipelineOutcome) -> None:
    """Publish a run, also one that is held for a person."""
    if outcome.publish.verdict is not RunVerdict.PUBLISHABLE:
        await release_run(env.session_factory, outcome.run.run_id)


async def alerts(env: RunEnvironment, source: RegisteredSource) -> dict[str, float | None]:
    """The figures that the three alerts read."""
    registry = CollectorRegistry()
    scheduled = source.config.model_copy(update={"enabled": True})
    daily = replace(source, config=scheduled)
    await show_sources(env.session_factory, [daily], [], SourceFigures(registry))
    names = {
        "differing": "lawc_source_differing_texts",
        "uncompared": "lawc_source_uncompared_texts",
        "unknown": "lawc_source_unknown_names",
    }
    labels = {"source": source.key}
    return {what: registry.get_sample_value(metric, labels) for what, metric in names.items()}


async def still_open(env: RunEnvironment) -> list[str]:
    async with env.session_factory() as session:
        source_id = await session.scalar(select(Run.source_id).limit(1))
        assert source_id is not None
        return [text.native_id for text in await open_texts(session, source_id)]


def name(document: str) -> str:
    return f"{document}@2026-01-01"


async def test_a_run_writes_down_each_text_that_differs_and_publishes_it(
    run_env: RunEnvironment, checked: RegisteredSource, toy_api: "ToyApi"
) -> None:
    for document, text in {
        "A": "Good.",
        "B": "Is WRONG",
        "C": "Is BROKEN",
        "D": "On PAPER",
        "E": "Something NEW",
    }.items():
        toy_api.add(document, toy_api.document(document, text=text))
    outcome = await collect(run_env, checked)

    assert outcome.publish.verdict is RunVerdict.PUBLISHABLE
    assert outcome.run.parsed == 5
    assert await stats(run_env, outcome.run.run_id) == {
        "checked": 3,
        "differs": 1,
        "failed": 1,
        "not_checked": 1,
        "contradicts": 0,
        "other_number": 0,
        "signs_by_name": 0,
        "settled_before": 0,
        "unknown_left_out": 0,
        "unsaved": {},
        "kinds": {"extra": 1},
        "unknown": {"change NEW": [1, name("E")]},
    }
    found = await rows(run_env)
    assert [(row.native_id, row.state) for row in found] == [
        (name("B"), CheckState.DIFFERS),
        (name("C"), CheckState.FAILED),
        (name("D"), CheckState.NOT_CHECKED),
    ]
    assert found[0].kinds == {"extra": 5}
    assert found[0].detail.startswith("extra: WRONG ")
    assert "RecursionError: the check has a fault" in found[1].detail
    assert await still_open(run_env) == [name("B"), name("C")]
    async with run_env.session_factory() as session:
        assert await count_open(session, checked.key) == {
            CheckState.DIFFERS: 1,
            CheckState.FAILED: 1,
        }


async def test_a_file_at_odds_with_itself_is_shown_without_an_alarm(
    run_env: RunEnvironment, checked: RegisteredSource, toy_api: "ToyApi", command: "Command"
) -> None:
    toy_api.add("A", toy_api.document("A", text="Has a TYPO"))
    outcome = await collect(run_env, checked)
    counts = await stats(run_env, outcome.run.run_id)
    assert (counts["checked"], counts["differs"], counts["contradicts"]) == (1, 0, 1)
    [row] = await rows(run_env)
    assert (row.state, row.kinds) == (CheckState.CONTRADICTS, {"number": 1})
    assert await still_open(run_env) == []
    async with run_env.session_factory() as session:
        assert await count_open(session, checked.key) == {}
    code, printed, _ = await command(name("A"))
    assert (code, printed[0]["state"]) == (0, "contradicts")
    assert printed[0]["detail"] == "art_3 has the title 2"


async def test_a_number_that_is_not_that_of_the_title_is_counted_apart(
    run_env: RunEnvironment, checked: RegisteredSource, toy_api: "ToyApi", command: "Command"
) -> None:
    for document, text in {"A": "Has a TYPO", "B": "Has its PLACE", "C": "BOTH PLACE"}.items():
        toy_api.add(document, toy_api.document(document, text=text))
    outcome = await collect(run_env, checked)
    counts = await stats(run_env, outcome.run.run_id)
    assert (counts["checked"], counts["differs"]) == (3, 0)
    assert (counts["contradicts"], counts["other_number"]) == (2, 2)
    by_name = {row.native_id: row for row in await rows(run_env)}
    assert by_name[name("B")].kinds == {"other_number": 3}
    assert by_name[name("B")].detail == "anx_2 has the title 4"
    assert by_name[name("C")].kinds == {"number": 1, "other_number": 3}
    assert by_name[name("C")].detail == "art_3 has the title 2; anx_2 has the title 4"
    assert await still_open(run_env) == []

    async def listed(flag: str) -> tuple[int, list[str]]:
        code, printed, _ = await command(flag)
        return code, [line["document"] for line in printed]

    assert await listed("--contradicts") == (0, [name("A"), name("C")])
    assert await listed("--other-number") == (0, [name("B"), name("C")])


async def test_a_sign_shown_by_its_name_is_counted_without_an_alarm(
    run_env: RunEnvironment, checked: RegisteredSource, toy_api: "ToyApi", command: "Command"
) -> None:
    toy_api.add("A", toy_api.document("A", text="Is 5 [IE] 3"))
    toy_api.add("B", toy_api.document("B", text="Is 5"))
    outcome = await collect(run_env, checked)
    counts = await stats(run_env, outcome.run.run_id)
    assert (counts["checked"], counts["differs"], counts["signs_by_name"]) == (2, 0, 1)
    assert await rows(run_env) == []
    _, printed, _ = await command(name("A"), name("B"))
    assert [line.get("signs_by_name") for line in printed] == [2, None]
    assert {line["state"] for line in printed} == {"right"}


async def test_an_unknown_name_in_a_file_that_the_reader_refuses(
    run_env: RunEnvironment, checked: RegisteredSource, toy_api: "ToyApi"
) -> None:
    toy_api.add("A", b'{"schema": "NEW"}')
    outcome = await collect(run_env, checked)
    counts = await stats(run_env, outcome.run.run_id)
    assert counts["unknown"] == {"element NEW": [1, "A"]}
    assert counts["checked"] == 0, "a file that nobody read is not counted as compared"
    async with run_env.session_factory() as session:
        run = await session.get_one(Run, outcome.run.run_id)
    assert run.stats["failed_documents"], "the run names it as failed"


async def test_a_source_without_a_second_reading_says_nothing(
    run_env: RunEnvironment, unchecked: RegisteredSource, toy_api: "ToyApi"
) -> None:
    toy_api.add("A")
    outcome = await collect(run_env, unchecked, daily=True)
    async with run_env.session_factory() as session:
        assert "second_reading" not in (await session.get_one(Run, outcome.run.run_id)).stats


async def test_rows_that_cannot_be_written_do_not_stop_the_run(
    run_env: RunEnvironment,
    checked: RegisteredSource,
    toy_api: "ToyApi",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def broken(*_: object) -> int:
        msg = "no"
        raise OSError(msg)

    monkeypatch.setattr(text_check, "record_findings", broken)
    toy_api.add("A", toy_api.document("A", text="Is WRONG"))
    outcome = await collect(run_env, checked)
    assert outcome.run.status == RunStatus.SUCCEEDED
    assert outcome.publish.verdict is RunVerdict.PUBLISHABLE
    assert list((await stats(run_env, outcome.run.run_id))["unsaved"]) == [name("A")]
    assert await rows(run_env) == []
    assert (await alerts(run_env, checked))["uncompared"] == 1

    monkeypatch.undo()
    toy_api.items.clear()
    await collect(run_env, checked, daily=True)  # writes the row, and compares the live text
    [row] = await rows(run_env)
    assert (row.run_id, row.state) == (outcome.run.run_id, CheckState.DIFFERS)
    assert await alerts(run_env, checked) == {"differing": 1, "uncompared": 0, "unknown": 0}
    checked.collector_class.right.add("WRONG")  # type: ignore[attr-defined]
    await collect(run_env, checked, daily=True)
    assert (await alerts(run_env, checked))["differing"] == 0


async def test_the_command_finds_a_row_that_could_not_be_written(
    run_env: RunEnvironment,
    checked: RegisteredSource,
    toy_api: "ToyApi",
    command: "Command",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def broken(*_: object) -> int:
        msg = "no"
        raise OSError(msg)

    with monkeypatch.context() as patched:
        patched.setattr(text_check, "record_findings", broken)
        toy_api.add("A", toy_api.document("A", text="Is WRONG"))
        await collect(run_env, checked)
    code, printed, _ = await command("--open")
    assert (code, [line["state"] for line in printed]) == (1, ["differs"])


async def test_more_rows_than_are_kept_in_memory(
    run_env: RunEnvironment,
    checked: RegisteredSource,
    toy_api: "ToyApi",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(text_check, "_FLUSH", 2)
    for document in "ABCDE":
        toy_api.add(document, toy_api.document(document, text="Is WRONG"))
    await collect(run_env, checked)
    assert await still_open(run_env) == [name(document) for document in "ABCDE"]


async def test_of_two_files_of_one_document_the_worst_finding_counts(
    run_env: RunEnvironment, checked: RegisteredSource, toy_api: "ToyApi"
) -> None:
    toy_api.add("A", toy_api.document("A", text="Good."))
    run = (await collect(run_env, checked)).run.run_id
    states = [CheckState.CONTRADICTS, CheckState.DIFFERS, CheckState.FAILED, CheckState.NOT_CHECKED]
    found = [Finding(name("A"), state.value, state, state.value, {}) for state in states]
    for findings in ([found[0], found[2]], [found[3]], found[:2], [found[2]]):
        async with run_env.session_factory.begin() as session:
            source_id = (await session.get_one(Run, run)).source_id
            await record_findings(session, source_id, run, findings)
        [row] = await rows(run_env)
        worst = CheckState.DIFFERS if found[1] in findings or row.state == "differs" else "failed"
        assert (row.state, row.detail, row.raw_sha256) == (worst, worst, worst)


async def test_a_stop_during_the_comparison_leaves_the_run_published(
    run_env: RunEnvironment,
    checked: RegisteredSource,
    toy_api: "ToyApi",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    toy_api.add("A", toy_api.document("A", text="Is WRONG"))
    busy = asyncio.Event()

    async def long(*_: object) -> None:
        busy.set()
        await asyncio.sleep(60)

    monkeypatch.setattr(service, "check_open", long)
    going = asyncio.create_task(collect(run_env, checked, daily=True))
    await busy.wait()
    going.cancel()  # as a deploy does
    outcome = await going
    assert outcome.publish.verdict is RunVerdict.PUBLISHABLE
    assert not going.cancelled()
    assert going.cancelling() == 0, "the job ends as done, not as stopped"


async def test_the_next_daily_run_settles_what_is_right_now(
    run_env: RunEnvironment, checked: RegisteredSource, toy_api: "ToyApi"
) -> None:
    toy_api.add("A", toy_api.document("A", text="Is WRONG"))
    toy_api.add("B", toy_api.document("B", text="Is WRONG"))
    await collect(run_env, checked)

    toy_api.items.clear()
    toy_api.add("A", toy_api.document("A", text="Good."))  # a newer file, read and compared
    await collect(run_env, checked, daily=True)

    first, second = await rows(run_env)
    assert (first.settled_how, first.settled_by) == (SettledHow.SAME, None)
    assert second.settled_at is None
    assert second.checked_at > second.found_at
    assert await still_open(run_env) == [name("B")]


async def test_a_newer_file_that_was_not_compared_settles_nothing(
    run_env: RunEnvironment, checked: RegisteredSource, toy_api: "ToyApi"
) -> None:
    for document in "AB":
        toy_api.add(document, toy_api.document(document, text="Is WRONG"))
    await collect(run_env, checked)
    toy_api.items.clear()
    toy_api.add("A", toy_api.document("A", text="Is BROKEN"))
    toy_api.add("B", toy_api.document("B", text="On PAPER"))
    newer = await collect(run_env, checked)
    await released(run_env, newer)
    async with run_env.session_factory() as session:
        live = set(await session.scalars(select(Expression.raw_sha256)))
    assert live == {row.raw_sha256 for row in (await rows(run_env))[2:]}, "the newer files"

    await check_open(run_env.session_factory, run_env.blobstore, checked)
    assert sorted(await still_open(run_env)) == [name("A"), name("B")]
    assert [row.settled_at for row in await rows(run_env)] == [None] * 4


async def test_the_worst_finding_is_kept_when_no_row_can_be_written(
    checked: RegisteredSource, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken() -> None:
        msg = "no"
        raise OSError(msg)

    monkeypatch.setattr(text_check, "_FLUSH", 1)
    sessions = SimpleNamespace(begin=broken)
    checks = TextChecks(sessions, checked.collector_class, "UTC", 1, 1)  # type: ignore[arg-type]
    for text in ("Is WRONG", "On PAPER", "Is BROKEN"):  # each row is written, or not, by itself
        body = json.dumps({"articles": [{"text": text}]}).encode()
        unit = SimpleNamespace(path="art_1", number="1", heading=None, text=text)
        expression = SimpleNamespace(
            native_id="A",
            metadata={},
            valid_from=date(2026, 1, 1),
            retrieved_at=None,
            source_declared=True,
        )
        document = SimpleNamespace(expression=expression, provisions=[unit])
        raw = SimpleNamespace(sha256=text, body=body)
        await checks.document(raw, document)  # type: ignore[arg-type]
    assert checks.stats()["unsaved"] == {"A": ["Is WRONG", "differs"]}


def test_a_difference_comes_before_a_text_that_could_not_be_compared() -> None:
    failed, differs, odd = (
        Finding("A", state.value, state, "")
        for state in (CheckState.FAILED, CheckState.DIFFERS, CheckState.CONTRADICTS)
    )
    live = [Live(1, finding, "") for finding in (None, failed, odd, differs)]
    assert wrong_in(live) == [differs, failed]


def test_a_text_that_moved_to_another_path_is_another_text() -> None:
    def text_hash(path: str, text: str = "Oil.") -> str:
        unit = SimpleNamespace(path=path, number="1", heading=None, text=text)
        return text_check._text_hash([unit])

    assert text_hash("art_1") == text_hash("art_1")
    assert len({text_hash("art_1"), text_hash("art_1@2"), text_hash("art_1", "Gas.")}) == 3


async def test_a_held_run_opens_and_settles_nothing(
    run_env: RunEnvironment, checked: RegisteredSource, toy_api: "ToyApi"
) -> None:
    toy_api.add("A", toy_api.document("A", text="Is WRONG"))
    first = await collect(run_env, checked)
    async with run_env.session_factory.begin() as session:
        await session.execute(
            update(Run).where(Run.id == first.run.run_id).values(verdict=RunVerdict.HELD)
        )
    assert await still_open(run_env) == []


async def test_a_text_that_was_taken_out_has_no_open_row(
    run_env: RunEnvironment, checked: RegisteredSource, toy_api: "ToyApi"
) -> None:
    toy_api.add("A", toy_api.document("A", text="Is WRONG"))
    await collect(run_env, checked)
    async with run_env.session_factory.begin() as session:
        expression = (await session.scalars(select(Expression))).one()
        session.add(Tombstone(expression_id=expression.id, reason=TombstoneReason.TAKEDOWN))
    assert await still_open(run_env) == []
    assert (await check_open(run_env.session_factory, run_env.blobstore, checked))["open"] == 0


async def test_what_a_person_found_right_stays_settled_for_that_file(
    run_env: RunEnvironment, checked: RegisteredSource, toy_api: "ToyApi"
) -> None:
    toy_api.add("A", toy_api.document("A", text="Is WRONG"))
    toy_api.add("B")
    first = await collect(run_env, checked)
    async with run_env.session_factory.begin() as session:
        source_id = await session.scalar(select(Run.source_id).limit(1))
        assert source_id is not None
        [row] = await open_rows(session, source_id, name("A"))
        right = partial(settle, session, [row.id], SettledHow.RIGHT)
        assert await right(by="a tester", why="the page says so") == 1
        assert await right(by="another", why="the page says so") == 0

    again = await collect(run_env, checked)  # the same file with the same difference
    assert again.run.run_id != first.run.run_id
    assert (await stats(run_env, again.run.run_id))["settled_before"] == 1
    assert [row.settled_by for row in await rows(run_env)] == ["a tester"] * 2
    assert await still_open(run_env) == []

    toy_api.items.clear()
    toy_api.add("A", toy_api.document("A", text="Is WRONG again"))
    last = await collect(run_env, checked, daily=True)
    assert last.publish.verdict is RunVerdict.PUBLISHABLE
    assert await still_open(run_env) == [name("A")]


async def read_page(
    env: RunEnvironment,
    source: RegisteredSource,
    api: "ToyApi",
    version: str,
    text: str,
    **more: Any,
) -> PipelineOutcome:
    """A source that publishes only its current text shows a page, and a run reads it."""
    body = json.loads(api.document("P", text=text)) | {"version": version, "first_seen": True}
    del body["valid_from"]
    api.items.clear()
    api.add("P", json.dumps(body).encode(), version=version)
    return await collect(env, source, **more)


async def source_of(session: AsyncSession) -> int:
    source_id = await session.scalar(select(Run.source_id).limit(1))
    assert source_id is not None
    return source_id


class Held:
    async def judge(self, review: RunReview) -> Verdict:
        return Verdict(RunVerdict.HELD, "held for the test")


async def test_a_text_that_came_back_has_its_own_row(
    run_env: RunEnvironment, checked: RegisteredSource, toy_api: "ToyApi"
) -> None:
    """The source gives it the id of the earlier version, which is right. The second look must
    not take that one for it."""
    for version, text in (("v1", "Good."), ("v2", "Better.")):
        await released(run_env, await read_page(run_env, checked, toy_api, version, text))
    outcome = await read_page(run_env, checked, toy_api, "v1", "Is WRONG")
    await released(run_env, outcome)
    found = [(row.native_id, row.run_id) for row in await rows(run_env)]
    assert found == [("v1~2", outcome.run.run_id)]
    look = partial(check_open, run_env.session_factory, run_env.blobstore, checked)
    assert await look() == {"open": 1, "compared": 1, "settled": 0}
    assert await still_open(run_env) == ["v1~2"]
    assert (await alerts(run_env, checked))["differing"] == 1

    # What a person says of it counts for the next run that reads the same page.
    async with run_env.session_factory.begin() as session:
        [row] = await open_rows(session, await source_of(session), "v1~2")
        await settle(session, [row.id], SettledHow.RIGHT, by="a tester", why="the page says so")
    await released(run_env, await read_page(run_env, checked, toy_api, "v1", "Is WRONG"))
    both = [(row.native_id, row.settled_by) for row in await rows(run_env)]
    assert both == [("v1~2", "a tester")] * 2
    assert await still_open(run_env) == []


async def test_only_the_row_of_this_run_and_this_file_gets_the_published_id(
    run_env: RunEnvironment, checked: RegisteredSource, toy_api: "ToyApi"
) -> None:
    runs = []
    for version, text in (("v1", "Is WRONG"), ("v2", "Better."), ("v1", "Is WRONG")):
        outcome = await read_page(run_env, checked, toy_api, version, text)
        await released(run_env, outcome)
        runs.append(outcome.run.run_id)
    found = [(row.native_id, row.run_id) for row in await rows(run_env)]
    assert found == [("v1", runs[0]), ("v1~2", runs[2])]

    # One run can read two files of a document. Its row is about one of them.
    async with run_env.session_factory.begin() as session:
        names = {("v1", "another file"): "v1~3"}
        await name_as_published(session, await source_of(session), runs[0], names)
    assert (await rows(run_env))[0].native_id == "v1"


async def test_a_run_can_name_more_texts_than_a_query_has_room_for(
    run_env: RunEnvironment, checked: RegisteredSource, toy_api: "ToyApi"
) -> None:
    outcome = await read_page(run_env, checked, toy_api, "v1", "Is WRONG")
    [row] = await rows(run_env)
    names = {(f"v{n}", row.raw_sha256): f"v{n}~2" for n in range(70_000)}
    async with run_env.session_factory.begin() as session:
        await name_as_published(session, row.source_id, outcome.run.run_id, names)
    assert [found.native_id for found in await rows(run_env)] == ["v1~2"]


async def test_a_row_of_a_held_run_gets_its_id_when_the_run_is_released(
    run_env: RunEnvironment,
    checked: RegisteredSource,
    toy_api: "ToyApi",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only publishing knows which version a text is. Also when the row could not be written."""

    async def broken(*_: object) -> int:
        msg = "no"
        raise OSError(msg)

    for version, text in (("v1", "Good."), ("v2", "Better.")):
        await released(run_env, await read_page(run_env, checked, toy_api, version, text))
    with monkeypatch.context() as patched:
        patched.setattr(text_check, "record_findings", broken)
        page = run_env, checked, toy_api, "v1", "Is WRONG"
        lost = await read_page(*page, verdicts=Held())
    assert list((await stats(run_env, lost.run.run_id))["unsaved"]) == ["v1"]
    await release_run(run_env.session_factory, lost.run.run_id)
    assert list((await stats(run_env, lost.run.run_id))["unsaved"]) == ["v1~2"]
    async with run_env.session_factory.begin() as session:
        await write_unsaved(session, checked.key, await source_of(session))
    assert [row.native_id for row in await rows(run_env)] == ["v1~2"]


async def test_a_daily_run_compares_open_texts_for_a_limited_time(
    run_env: RunEnvironment, checked: RegisteredSource, toy_api: "ToyApi"
) -> None:
    for document in "ABC":
        toy_api.add(document, toy_api.document(document, text="Is WRONG"))
    await collect(run_env, checked)
    sessions, blobs = run_env.session_factory, run_env.blobstore
    assert await check_open(sessions, blobs, checked, seconds=-1) == {
        "open": 3,
        "compared": 0,
        "settled": 0,
    }
    checked.collector_class.right.add("WRONG")  # type: ignore[attr-defined]
    assert await check_open(sessions, blobs, checked) == {"open": 3, "compared": 3, "settled": 3}
    assert await still_open(run_env) == []


async def test_a_file_that_is_away_leaves_its_row_open(
    run_env: RunEnvironment, checked: RegisteredSource, toy_api: "ToyApi"
) -> None:
    toy_api.add("A", toy_api.document("A", text="Is WRONG"))
    await collect(run_env, checked)
    empty = type(run_env.blobstore)()
    found = await check_open(run_env.session_factory, empty, checked)
    assert found == {"open": 1, "compared": 0, "settled": 0}
    assert await still_open(run_env) == [name("A")]


async def test_a_text_that_cannot_be_compared_does_not_keep_the_others_waiting(
    run_env: RunEnvironment,
    checked: RegisteredSource,
    toy_api: "ToyApi",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for document in "AB":
        toy_api.add(document, toy_api.document(document, text=f"{document} is WRONG"))
    await collect(run_env, checked)
    [first, _] = await rows(run_env)
    get, asked = run_env.blobstore.get, list[str]()

    async def one_hangs(sha256: str) -> bytes:
        asked.append("A" if sha256 == first.raw_sha256 else "B")
        if sha256 == first.raw_sha256:
            await asyncio.sleep(0.3)
            msg = "the store does not answer"
            raise TimeoutError(msg)
        return await get(sha256)

    monkeypatch.setattr(run_env.blobstore, "get", one_hangs)
    sessions, blobs = run_env.session_factory, run_env.blobstore
    found = await check_open(sessions, blobs, checked)
    assert (asked, found["compared"]) == (["A", "B"], 1), "one that fails does not end the look"
    async with sessions.begin() as session:  # B waits longer than A, which was tried
        await session.execute(
            update(TextCheck)
            .where(TextCheck.id != first.id)
            .values(checked_at=func.now() - timedelta(days=1))
        )
        await session.execute(
            update(TextCheck)
            .where(TextCheck.id == first.id)
            .values(checked_at=func.now() - timedelta(days=2))
        )
    asked.clear()
    await check_open(sessions, blobs, checked, seconds=0.2)  # A takes all the time
    assert asked == ["A"]
    await check_open(sessions, blobs, checked, seconds=0.2)
    assert asked[:2] == ["A", "B"], "the next day the other one goes first"


async def test_a_fault_in_the_second_look_leaves_the_run_published(
    run_env: RunEnvironment,
    checked: RegisteredSource,
    toy_api: "ToyApi",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def broken(*_: object) -> None:
        msg = "the database is away"
        raise OSError(msg)

    monkeypatch.setattr(text_check, "open_texts", broken)
    toy_api.add("A")
    outcome = await collect(run_env, checked, daily=True)
    assert outcome.publish.verdict is RunVerdict.PUBLISHABLE


# --- `lawc check-texts` -------------------------------------------------------------- #


@pytest.fixture
def command(
    run_env: RunEnvironment,
    checked: RegisteredSource,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> "Command":
    monkeypatch.setattr(cli, "load_registry", lambda: Registry([checked]))
    monkeypatch.setattr(cli, "open_environment", lambda _: run_env)

    async def run(*words: str) -> tuple[int, list[dict[str, Any]], str]:
        capsys.readouterr()
        code = await cli.main_async(["check-texts", "toy_source", *words])
        printed = capsys.readouterr()
        return code, [json.loads(line) for line in printed.out.splitlines()], printed.err

    return run


Command = Callable[..., Coroutine[Any, Any, tuple[int, list[dict[str, Any]], str]]]


async def test_the_command_opens_and_settles_a_row(
    run_env: RunEnvironment, checked: RegisteredSource, toy_api: "ToyApi", command: Command
) -> None:
    toy_api.add("A", toy_api.document("A", text="Is WRONG"))
    toy_api.add("B")
    right = checked.collector_class.right  # type: ignore[attr-defined]
    right.add("WRONG")  # the check of that day saw nothing
    await collect(run_env, checked)
    right.clear()

    code, printed, _ = await command(name("A"), name("B"), "Z")
    assert code == 1
    assert [line["state"] for line in printed] == ["differs", "right", "not_live"]
    assert printed[0]["kinds"] == {"extra": 5}
    assert await still_open(run_env) == [name("A")]

    code, printed, _ = await command("--open")
    assert (code, [line["document"] for line in printed]) == (1, [name("A")])
    right.add("WRONG")
    code, printed, _ = await command("--open")
    assert (code, len(printed)) == (0, 1)
    assert (printed[0]["document"], printed[0]["state"]) == (name("A"), "right")
    assert printed[0]["settled"] == 1
    assert await still_open(run_env) == []
    assert await command("--open") == (0, [], "")

    right.clear()  # it differs after all: the settled row is open again
    await command(name("A"))
    assert await still_open(run_env) == [name("A")]


async def test_a_file_that_is_away_does_not_end_the_command(
    run_env: RunEnvironment,
    checked: RegisteredSource,
    toy_api: "ToyApi",
    command: Command,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for document in ("A", "B"):
        toy_api.add(document, toy_api.document(document, text=f"{document} is WRONG"))
    await collect(run_env, checked)
    [first, _] = await rows(run_env)
    get = run_env.blobstore.get

    async def one_is_away(sha256: str) -> bytes:
        if sha256 == first.raw_sha256:
            msg = "the store is away"
            raise ConnectionError(msg)
        return await get(sha256)

    monkeypatch.setattr(run_env.blobstore, "get", one_is_away)
    code, printed, _ = await command("--open")
    assert code == 1
    assert [line["state"] for line in printed] == ["no_answer", "differs"]
    assert printed[0]["detail"] == "ConnectionError: the store is away"
    code, _, error = await command(name("A"), "--right", "--by", "x", "--why", "y")
    assert code == 2 and "cannot be had" in error
    assert await still_open(run_env) == [name("A"), name("B")]


async def test_a_file_that_is_too_large_is_never_loaded(
    run_env: RunEnvironment,
    checked: RegisteredSource,
    toy_api: "ToyApi",
    command: Command,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The size is known before the file is read: 329 MB would fill the worker's memory."""
    toy_api.add("A", toy_api.document("A", text="Is WRONG"))
    await collect(run_env, checked)
    [row] = await rows(run_env)
    size = len(await run_env.blobstore.get(row.raw_sha256))

    async def loaded(sha256: str) -> bytes:
        raise AssertionError(sha256)

    monkeypatch.setattr(run_env.blobstore, "get", loaded)
    monkeypatch.setattr(text_check, "MAX_FILE", size - 1)
    code, printed, _ = await command(name("A"))
    assert (code, printed[0]["state"]) == (1, "not_checked")
    assert printed[0]["detail"] == f"the file has {size:,} bytes, more than {size - 1:,}"
    await check_open(run_env.session_factory, run_env.blobstore, checked)
    assert await still_open(run_env) == [name("A")], "a file that is not read settles nothing"


async def test_a_run_does_not_compare_a_file_that_is_too_large(
    run_env: RunEnvironment,
    checked: RegisteredSource,
    toy_api: "ToyApi",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(text_check, "MAX_FILE", 10)
    toy_api.add("A", toy_api.document("A", text="Is WRONG"))
    outcome = await collect(run_env, checked)
    counts = await stats(run_env, outcome.run.run_id)
    assert (counts["checked"], counts["not_checked"], counts["differs"]) == (0, 1, 0)
    [row] = await rows(run_env)
    assert (row.state, row.settled_at) == (CheckState.NOT_CHECKED, None)
    assert row.detail.endswith("bytes, more than 10")
    await released(run_env, outcome)
    assert await alerts(run_env, checked) == {"differing": 0, "uncompared": 0, "unknown": 0}
    async with run_env.session_factory() as session:
        assert await count_unread(session, checked.key) == 1, "seen in a figure without an alert"


async def test_a_person_says_that_our_text_is_right(
    run_env: RunEnvironment, checked: RegisteredSource, toy_api: "ToyApi", command: Command
) -> None:
    toy_api.add("A", toy_api.document("A", text="Is WRONG"))
    await collect(run_env, checked)
    said = ("--right", "--by", "a tester", "--why", "the page says so")

    code, printed, _ = await command(name("A"), *said)
    assert code == 0
    assert (printed[0]["settled"], printed[0]["said"]["by"]) == (1, "a tester")
    assert printed[0]["said"]["why"] == "the page says so"
    [row] = await rows(run_env)
    assert (row.settled_how, row.settled_by, row.settled_why) == (
        SettledHow.RIGHT,
        "a tester",
        "the page says so",
    )

    code, _, error = await command(name("A"), *said)
    assert code == 2 and "nothing is open" in error
    code, printed, _ = await command(name("A"))  # still differs, and stays settled
    assert (code, printed[0]["state"]) == (0, "differs")
    assert printed[0]["said"]["how"] == "our text is right"
    assert await still_open(run_env) == []


async def test_a_text_that_is_right_by_now_needs_no_word(
    run_env: RunEnvironment, checked: RegisteredSource, toy_api: "ToyApi", command: Command
) -> None:
    toy_api.add("A", toy_api.document("A", text="Is WRONG"))
    await collect(run_env, checked)
    checked.collector_class.right.add("WRONG")  # type: ignore[attr-defined]
    code, _, error = await command(name("A"), "--right", "--by", "x", "--why", "y")
    assert code == 2 and "does not differ any more" in error


async def test_a_word_counts_only_for_the_difference_that_was_written_down(
    run_env: RunEnvironment,
    checked: RegisteredSource,
    toy_api: "ToyApi",
    command: Command,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    toy_api.add("A", toy_api.document("A", text="Is WRONG"))
    await collect(run_env, checked)
    said = (name("A"), "--right", "--by", "a tester", "--why", "seen")

    def another(kinds: dict[str, int]) -> None:
        found = staticmethod(lambda *_, **__: Found(kinds, dict.fromkeys(kinds, "Else")))
        monkeypatch.setattr(checked.collector_class, "second_reading", found)

    another({"missing": 9})
    code, _, error = await command(*said)
    assert code == 2 and "in another way" in error
    assert await still_open(run_env) == [name("A")]
    await command(name("A"))  # shows it, and writes it down
    code, _, _ = await command(*said)
    assert code == 0


async def test_a_person_compared_by_hand_what_always_fails(
    run_env: RunEnvironment, checked: RegisteredSource, toy_api: "ToyApi", command: Command
) -> None:
    toy_api.add("A", toy_api.document("A", text="Is BROKEN"))
    await collect(run_env, checked)
    assert await alerts(run_env, checked) == {"differing": 0, "uncompared": 1, "unknown": 0}
    code, printed, _ = await command(name("A"), "--right", "--by", "a tester", "--why", "read it")
    assert code == 0
    assert (printed[0]["state"], printed[0]["settled"]) == ("failed", 1)
    said = printed[0]["said"]
    assert (said["how"], said["by"], said["why"]) == ("compared by hand", "a tester", "read it")
    [row] = await rows(run_env)
    assert (row.settled_how, row.settled_by) == (SettledHow.BY_HAND, "a tester")
    assert (await alerts(run_env, checked))["uncompared"] == 0

    code, printed, _ = await command(name("A"))  # shown each time that somebody asks
    assert (code, printed[0]["state"], printed[0]["said"]) == (0, "failed", said)

    await collect(run_env, checked)  # the same file fails again: that person's word holds
    assert await still_open(run_env) == []
    toy_api.items.clear()
    toy_api.add("A", toy_api.document("A", text="Is BROKEN too"))
    await released(run_env, await collect(run_env, checked))
    assert await still_open(run_env) == [name("A")], "another file"


async def test_a_word_by_hand_says_nothing_of_a_difference_found_later(
    run_env: RunEnvironment,
    checked: RegisteredSource,
    toy_api: "ToyApi",
    command: Command,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    toy_api.add("A", toy_api.document("A", text="Is BROKEN"))
    await collect(run_env, checked)
    said = (name("A"), "--right", "--by", "a tester", "--why", "read it")
    assert (await command(*said))[0] == 0
    found = staticmethod(lambda *_, **__: Found({"missing": 9}, {"missing": "Else"}))
    monkeypatch.setattr(checked.collector_class, "second_reading", found)
    code, printed, _ = await command(name("A"))
    assert (code, "said" in printed[0]) == (1, False)
    assert await still_open(run_env) == [name("A")]


async def test_each_comparison_is_told_which_day_counts(
    run_env: RunEnvironment, checked: RegisteredSource, toy_api: "ToyApi", command: Command
) -> None:
    """A file can have two wordings side by side. The run, the look at the open texts after a daily
    run and `lawc check-texts` all ask for that of the first day on which the version holds, when
    the source states that day."""
    body = toy_api.document("A", text="Is WRONG")
    toy_api.add("A", body.replace(b'"valid_from": "2026-01-01"', b'"valid_from": "2024-02-29"'))
    days: list[date] = checked.collector_class.days  # type: ignore[attr-defined]

    await collect(run_env, checked, daily=True)
    assert days == [date(2024, 2, 29)] * 2, "in the run, and again after it"
    await command(name("A"))
    await command("--open")
    assert days == [date(2024, 2, 29)] * 4


async def test_without_a_stated_first_day_the_day_of_retrieval_counts_everywhere(
    run_env: RunEnvironment,
    checked: RegisteredSource,
    toy_api: "ToyApi",
    command: Command,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`valid_from` is ours then, and can be years before the wording that holds now. The day is
    that of the source: the test takes a zone in which it is another day than in UTC."""
    now = datetime.now(UTC)
    zones = ("Pacific/Kiritimati", "Pacific/Niue")  # 14 hours ahead, 11 behind
    zone = next(z for z in zones if now.astimezone(ZoneInfo(z)).date() != now.date())
    schedule = checked.config.schedule.model_copy(update={"timezone": zone})
    config = checked.config.model_copy(update={"schedule": schedule})
    source = replace(checked, config=config)
    monkeypatch.setattr(cli, "load_registry", lambda: Registry([source]))
    parse = checked.collector_class.parse

    def undeclared(self: BaseCollector, raw: RawSnapshot) -> NormalizedDocument:
        document = parse(self, raw)
        ours = document.expression.model_copy(update={"source_declared": False})
        return document.model_copy(update={"expression": ours})

    monkeypatch.setattr(checked.collector_class, "parse", undeclared)
    toy_api.add("A", toy_api.document("A", text="Is WRONG"))
    days: list[date] = checked.collector_class.days  # type: ignore[attr-defined]

    await collect(run_env, source, daily=True)
    await command(name("A"))
    await command("--open")
    async with run_env.session_factory() as session:
        came = await session.scalar(select(Expression.retrieved_at))
    assert came is not None
    assert days == [came.astimezone(ZoneInfo(zone)).date()] * 4
    assert days[0] != came.astimezone(UTC).date() or came.date() != now.date()


async def test_a_known_difference_is_not_settled_while_the_comparison_fails(
    run_env: RunEnvironment,
    checked: RegisteredSource,
    toy_api: "ToyApi",
    command: Command,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    toy_api.add("A", toy_api.document("A", text="Is WRONG"))
    await collect(run_env, checked)

    def fails(*_: object, **__: object) -> None:
        raise RecursionError

    monkeypatch.setattr(checked.collector_class, "second_reading", staticmethod(fails))
    code, _, error = await command(name("A"), "--right", "--by", "x", "--why", "y")
    assert code == 2 and "difference that was written down" in error
    assert await still_open(run_env) == [name("A")]


async def test_a_kind_of_file_that_nothing_compares_needs_no_word(
    run_env: RunEnvironment, checked: RegisteredSource, toy_api: "ToyApi", command: Command
) -> None:
    toy_api.add("A", toy_api.document("A", text="On PAPER"))
    await collect(run_env, checked)
    code, _, error = await command(name("A"), "--right", "--by", "x", "--why", "y")
    assert code == 2 and "nothing is open" in error


async def test_an_open_text_whose_newer_file_nothing_compares(
    run_env: RunEnvironment, checked: RegisteredSource, toy_api: "ToyApi", command: Command
) -> None:
    """Only a person can end it."""
    toy_api.add("A", toy_api.document("A", text="Is WRONG"))
    await collect(run_env, checked)
    toy_api.items.clear()
    toy_api.add("A", toy_api.document("A", text="On PAPER"))
    await released(run_env, await collect(run_env, checked))
    assert await still_open(run_env) == [name("A")]
    code, printed, _ = await command(name("A"), "--right", "--by", "x", "--why", "y")
    assert (code, printed[0]["said"]["how"]) == (0, "compared by hand")
    assert await still_open(run_env) == []


async def test_the_command_says_where_to_look(
    run_env: RunEnvironment, checked: RegisteredSource, toy_api: "ToyApi", command: Command
) -> None:
    toy_api.add("A", toy_api.document("A", text="Is WRONG"))
    await collect(run_env, checked)
    async with run_env.session_factory.begin() as session:
        document = (await session.scalars(select(Expression))).one()
        document.title = "Oil Act"
        document.authentic_url = "https://example.org/act"
        document.source_metadata = {"eli": "https://example.org/act/2026-01-01", "celex": "02026R1"}
    [line] = (await command("--open"))[1]
    assert (line["title"], line["page"]) == ("Oil Act", "https://example.org/act/2026-01-01")

    async def without(**values: Any) -> dict[str, Any]:
        async with run_env.session_factory.begin() as session:
            await session.execute(update(Expression).values(**values))
        [line] = (await command(name("A")))[1]
        return line

    line = await without(source_metadata={"celex": "02026R1"})
    assert line["page"] == "https://example.org/act"
    line = await without(authentic_url=None, gazette_ref="L, 2026/1")
    assert (line["page"], line["number"]) == (None, "02026R1")
    line = await without(source_metadata={})
    assert (line["page"], line["number"]) == (None, "L, 2026/1")


async def test_the_command_prints_no_character_that_steers_a_terminal(
    run_env: RunEnvironment, checked: RegisteredSource, toy_api: "ToyApi", command: Command
) -> None:
    toy_api.add("A", toy_api.document("A", text="Is WRONG"))
    await collect(run_env, checked)
    odd = "\x1b[2J \x9b2J \u202e \u2028 \x7f é"
    async with run_env.session_factory.begin() as session:
        await session.execute(update(Expression).values(title=odd))
    [line] = (await command("--open"))[1]
    assert line["title"] == odd, "a program reads what it is"
    assert check_texts.plain(f"{odd} \ud800") == (
        r"\u001b[2J \u009b2J \u202e \u2028 \u007f é \ud800"
    )


# --- how long a person's word counts ---------------------------------------------------- #

SAID = ("--right", "--by", "a tester", "--why", "the page says so")


async def test_a_comparison_that_fails_once_leaves_a_persons_word(
    run_env: RunEnvironment,
    checked: RegisteredSource,
    toy_api: "ToyApi",
    command: Command,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    toy_api.add("A", toy_api.document("A", text="Is WRONG"))
    await collect(run_env, checked)
    assert (await command(name("A"), *SAID))[0] == 0

    def slow(*_: object, **__: object) -> None:
        msg = "it takes more than 30 seconds"
        raise RuntimeError(msg)

    with monkeypatch.context() as patched:
        patched.setattr(checked.collector_class, "second_reading", staticmethod(slow))
        code, [line], _ = await command(name("A"))
        assert (code, line["state"], line["said"]["by"]) == (0, "failed", "a tester")
        await collect(run_env, checked)  # and in a run
    code, [line], _ = await command(name("A"))
    assert (code, line["state"], line["said"]["by"]) == (0, "differs", "a tester")
    first, _ = await rows(run_env)
    assert (first.state, first.settled_by) == (CheckState.DIFFERS, "a tester")
    assert await still_open(run_env) == []


@pytest.mark.parametrize("text", ["Is WRONG", "Is BROKEN"])
async def test_a_word_does_not_count_for_another_text_of_ours(
    run_env: RunEnvironment,
    checked: RegisteredSource,
    toy_api: "ToyApi",
    command: Command,
    monkeypatch: pytest.MonkeyPatch,
    text: str,
) -> None:
    """The same file, read again after a change of the reader."""
    toy_api.add("A", toy_api.document("A", text=text))
    await collect(run_env, checked)
    assert (await command(name("A"), *SAID))[0] == 0
    [settled] = await rows(run_env)

    second = checked.collector_class.second_reading  # type: ignore[attr-defined]

    def of_the_file(body: bytes, *_: object, on: date) -> Found | None:
        shown = [SimpleNamespace(text=a["text"]) for a in json.loads(body)["articles"]]
        found: Found | None = second(body, shown, (), on=on)
        return found

    monkeypatch.setattr(checked.collector_class, "second_reading", staticmethod(of_the_file))
    async with run_env.session_factory.begin() as session:
        await session.execute(update(ProvisionVersion).values(text="Quite another text"))
    code, [line], _ = await command(name("A"))
    assert (code, "said" in line) == (1, False)
    assert await still_open(run_env) == [name("A")]
    [row] = await rows(run_env)
    assert row.shown_sha256 != settled.shown_sha256
    assert (row.kinds, row.detail) == (settled.kinds, settled.detail), "the finding is the same"


@pytest.mark.parametrize("text", ["Is WRONG", "Is BROKEN"])
async def test_a_person_cannot_speak_for_a_text_that_nobody_wrote_down(
    run_env: RunEnvironment,
    checked: RegisteredSource,
    toy_api: "ToyApi",
    command: Command,
    text: str,
) -> None:
    toy_api.add("A", toy_api.document("A", text=text))
    await collect(run_env, checked)
    async with run_env.session_factory.begin() as session:
        await session.execute(update(TextCheck).values(shown_sha256="another"))
    code, _, error = await command(name("A"), *SAID)
    assert code == 2 and "say it again" in error
    await command(name("A"))  # shows it, and writes it down
    assert (await command(name("A"), *SAID))[0] == 0


async def test_a_word_counts_for_one_finding_and_one_file(
    run_env: RunEnvironment, checked: RegisteredSource, toy_api: "ToyApi"
) -> None:
    toy_api.add("A", toy_api.document("A", text="Is WRONG"))
    await collect(run_env, checked)
    [row] = await rows(run_env)
    seen = Finding(
        row.native_id, row.raw_sha256, row.state, row.detail, dict(row.kinds), row.shown_sha256
    )
    async with run_env.session_factory.begin() as session:
        await settle(session, [row.id], SettledHow.RIGHT, by="a tester", why="seen")
        failed = replace(seen, state=CheckState.FAILED, detail="a fault", kinds={})
        for same in (seen, failed):
            assert await word_for(session, row.source_id, same) is not None
        for other in (
            replace(seen, detail="extra: ELSE"),
            replace(seen, kinds={"extra": 6}),
            replace(seen, raw_sha256="another"),
            replace(seen, shown_sha256="another"),
            replace(seen, shown_sha256=None),
            replace(failed, raw_sha256="another"),
            replace(failed, shown_sha256=None),
        ):
            assert await word_for(session, row.source_id, other) is None, other
        assert await word_for(session, row.source_id + 1, seen) is None


async def test_two_texts_that_nobody_knows_are_not_the_same(
    run_env: RunEnvironment, checked: RegisteredSource, toy_api: "ToyApi"
) -> None:
    toy_api.add("A", toy_api.document("A", text="Is BROKEN"))
    await collect(run_env, checked)
    [row] = await rows(run_env)
    async with run_env.session_factory.begin() as session:
        await session.execute(update(TextCheck).values(shown_sha256=None))
        await settle(session, [row.id], SettledHow.BY_HAND, by="a tester", why="read")
    unknown = Finding(row.native_id, row.raw_sha256, CheckState.FAILED, "a fault")
    async with run_env.session_factory() as session:
        assert (await session.scalars(select(TextCheck.settled_by))).all() == ["a tester"]
        assert await word_for(session, row.source_id, unknown) is None


async def test_a_word_settles_what_a_run_could_not_write_down_once_it_is_compared(
    run_env: RunEnvironment,
    checked: RegisteredSource,
    toy_api: "ToyApi",
    command: Command,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    toy_api.add("A", toy_api.document("A", text="Is WRONG"))
    await collect(run_env, checked)
    assert (await command(name("A"), *SAID))[0] == 0

    async def broken(*_: object) -> int:
        msg = "no"
        raise OSError(msg)

    with monkeypatch.context() as patched:
        patched.setattr(text_check, "record_findings", broken)
        await collect(run_env, checked)
    async with run_env.session_factory.begin() as session:
        source_id = await session.scalar(select(Run.source_id).limit(1))
        assert source_id is not None
        await write_unsaved(session, checked.key, source_id)
    assert await still_open(run_env) == [name("A")], "nobody knows what that run had found"

    found = await check_open(run_env.session_factory, run_env.blobstore, checked)
    assert found == {"open": 1, "compared": 1, "settled": 1}
    _, second = await rows(run_env)
    assert (second.settled_how, second.settled_by) == (SettledHow.RIGHT, "a tester")


async def test_a_word_for_one_difference_does_not_settle_another_one(
    run_env: RunEnvironment,
    checked: RegisteredSource,
    toy_api: "ToyApi",
    command: Command,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Also not when the comparison then fails, for which the word would count by itself."""
    toy_api.add("A", toy_api.document("A", text="Is WRONG"))
    await collect(run_env, checked)
    assert (await command(name("A"), *SAID))[0] == 0

    def says(find: Callable[..., Found]) -> None:
        monkeypatch.setattr(checked.collector_class, "second_reading", staticmethod(find))

    def fails(*_: object, **__: object) -> Found:
        raise RecursionError

    says(lambda *_, **__: Found({"missing": 9}, {"missing": "Else"}))
    await collect(run_env, checked)
    says(fails)
    code, [line], _ = await command(name("A"))
    assert (code, "said" in line) == (1, False)
    assert await still_open(run_env) == [name("A")]
    _, second = await rows(run_env)
    assert (second.state, second.kinds) == (CheckState.DIFFERS, {"missing": 9})


# --- texts that nothing compares ---------------------------------------------------------- #


async def unread(env: RunEnvironment, source: RegisteredSource) -> int:
    async with env.session_factory() as session:
        return await count_unread(session, source.key)


async def test_the_command_writes_down_that_a_text_cannot_be_compared(
    run_env: RunEnvironment,
    checked: RegisteredSource,
    toy_api: "ToyApi",
    command: Command,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    toy_api.add("A")
    await collect(run_env, checked)
    with monkeypatch.context() as patched:
        patched.setattr(text_check, "MAX_FILE", 1)
        code, [line], _ = await command(name("A"))
    assert (code, line["state"]) == (1, "not_checked")
    assert await unread(run_env, checked) == 1
    registry = CollectorRegistry()
    daily = replace(checked, config=checked.config.model_copy(update={"enabled": True}))
    await show_sources(run_env.session_factory, [daily], [], SourceFigures(registry))
    labels = {"source": checked.key}
    assert registry.get_sample_value("lawc_source_unread_texts", labels) == 1
    assert await still_open(run_env) == [], "without an alarm"

    code, [line], _ = await command(name("A"))  # it can be now
    assert (code, line["state"]) == (0, "right")
    assert await unread(run_env, checked) == 0


async def test_a_later_look_changes_only_the_rows_that_it_speaks_of(
    run_env: RunEnvironment, checked: RegisteredSource, toy_api: "ToyApi"
) -> None:
    """Three files of a document; the one that nothing compares is of a run that waits."""
    for text in ("Is BROKEN", "Is quite BROKEN", "On PAPER"):
        toy_api.add("A", toy_api.document("A", text=text))
        outcome = await collect(run_env, checked)
        await released(run_env, outcome)
    async with run_env.session_factory.begin() as session:
        await session.execute(
            update(Run).where(Run.id == outcome.run.run_id).values(verdict=RunVerdict.HELD)
        )
    first, second, paper = before = await rows(run_env)
    assert len({row.raw_sha256 for row in before}) == 3

    again = Finding(second.native_id, second.raw_sha256, CheckState.FAILED, "another fault")
    async with run_env.session_factory.begin() as session:
        await note_checked(session, [first.id, second.id], again)
        await settle_unread(session, paper.source_id, paper.native_id, paper.raw_sha256)
    after = await rows(run_env)
    assert [row.detail for row in after] == [first.detail, "another fault", paper.detail]
    assert after[2].settled_at is None, "the text of a run that waits was not the one compared"


async def test_of_two_live_texts_the_one_a_person_settled_stays_settled(
    run_env: RunEnvironment, checked: RegisteredSource, toy_api: "ToyApi", command: Command
) -> None:
    """A document that stands under two laws has two."""
    toy_api.add("A", toy_api.document("A", text="Is WRONG"))
    await collect(run_env, checked)
    assert (await command(name("A"), *SAID))[0] == 0
    toy_api.add("A", toy_api.document("A", text="Is BROKEN"))
    await released(run_env, await collect(run_env, checked))
    found = await rows(run_env)
    live = [
        Live(
            row.run_id,
            Finding(
                row.native_id,
                row.raw_sha256,
                CheckState(row.state),
                row.detail,
                row.kinds,
                row.shown_sha256,
            ),
            row.raw_sha256,
        )
        for row in found
    ]
    await write_down(run_env.session_factory, found[0].source_id, name("A"), [], live)
    settled, still = await rows(run_env)
    assert (settled.settled_by, still.settled_by) == ("a tester", None)


async def test_one_word_cannot_cover_two_live_texts_that_differ_in_two_ways(
    run_env: RunEnvironment,
    checked: RegisteredSource,
    toy_api: "ToyApi",
    command: Command,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    toy_api.add("A", toy_api.document("A", text="Is WRONG"))
    await collect(run_env, checked)
    [row] = await rows(run_env)
    state = CheckState(row.state)
    one = Finding(row.native_id, row.raw_sha256, state, row.detail, row.kinds, row.shown_sha256)
    two = replace(one, raw_sha256="f" * 64, detail="another")

    async def both(*_: object) -> list[Live]:
        return [Live(row.run_id, found, found.raw_sha256) for found in (one, two)]

    monkeypatch.setattr(check_texts, "compare_live", both)
    assert (await command(name("A")))[0] == 1
    code, printed, error = await command(name("A"), *SAID)
    assert (code, printed) == (2, [])
    assert "has 2 live texts" in error and "lawc reparse" in error
    assert "say it again" not in error, "that would help nothing"


async def test_the_texts_that_nothing_read_again_are_listed(
    run_env: RunEnvironment, checked: RegisteredSource, toy_api: "ToyApi", command: Command
) -> None:
    toy_api.add("A", toy_api.document("A", text="On PAPER"))
    toy_api.add("B", toy_api.document("B", text="Is WRONG"))
    toy_api.add("C")
    await collect(run_env, checked)
    code, printed, _ = await command("--not-checked")
    assert (code, [line["document"] for line in printed]) == (0, [name("A")])
    assert printed[0]["state"] == "not_checked" and printed[0]["detail"]
    checked.collector_class.right.add("PAPER")  # type: ignore[attr-defined]
    assert await command("--not-checked") == (0, [], ""), "the code can read it by now"
    assert await unread(run_env, checked) == 0


def without_an_id(api: "ToyApi", document: str, text: str) -> bytes:
    """A file that gives its version no id, as the contract allows."""
    data = json.loads(api.document(document, text=text))
    del data["version"]
    return json.dumps(data).encode()


async def test_a_text_without_an_id_of_its_own_stands_under_that_of_its_document(
    run_env: RunEnvironment, checked: RegisteredSource, toy_api: "ToyApi", command: Command
) -> None:
    """Else what is wrong with it is in the table, and in no alert, email or list."""
    for document, text in {"A": "Is WRONG", "B": "Is BROKEN", "C": "On PAPER"}.items():
        toy_api.add(document, without_an_id(toy_api, document, text))
    await collect(run_env, checked)
    async with run_env.session_factory() as session:
        assert set(await session.scalars(select(Expression.native_id))) == {None}
    assert await still_open(run_env) == ["A", "B"]
    figures = await alerts(run_env, checked)
    assert (figures["differing"], figures["uncompared"]) == (1, 1)
    assert await unread(run_env, checked) == 1
    code, printed, _ = await command("--not-checked")
    assert (code, [line["document"] for line in printed]) == (0, ["C"])

    checked.collector_class.right.update({"WRONG", "BROKEN"})  # type: ignore[attr-defined]
    code, printed, _ = await command("--open")
    assert (code, [line["state"] for line in printed]) == (0, ["right", "right"])
    assert await still_open(run_env) == []


async def test_the_id_of_a_document_is_not_that_of_a_text_that_has_its_own(
    run_env: RunEnvironment, checked: RegisteredSource, toy_api: "ToyApi", command: Command
) -> None:
    toy_api.add("A", toy_api.document("A", text="Is WRONG"))
    await collect(run_env, checked)
    async with run_env.session_factory.begin() as session:
        await session.execute(update(TextCheck).values(native_id="A"))
    assert await still_open(run_env) == []
    _, printed, _ = await command("A")
    assert [line["state"] for line in printed] == ["not_live"]


async def test_a_file_that_is_no_longer_the_one_of_the_text_is_not_unread(
    run_env: RunEnvironment, checked: RegisteredSource, toy_api: "ToyApi"
) -> None:
    """Nobody has to look at it: our text comes from another file by now."""
    toy_api.add("A", toy_api.document("A", text="On PAPER"))
    await collect(run_env, checked)
    assert await unread(run_env, checked) == 1
    async with run_env.session_factory.begin() as session:
        await session.execute(update(TextCheck).values(raw_sha256="f" * 64))
    assert await unread(run_env, checked) == 0


async def test_one_text_that_is_not_live_hides_no_other(
    run_env: RunEnvironment, checked: RegisteredSource, toy_api: "ToyApi"
) -> None:
    """Until 2027-01-02 one withdrawn version anywhere made the count 0."""
    for document in "AB":
        toy_api.add(document, toy_api.document(document, text="On PAPER"))
    await collect(run_env, checked)
    assert await unread(run_env, checked) == 2
    async with run_env.session_factory.begin() as session:
        gone = await session.scalar(select(Expression.id).where(Expression.native_id == name("B")))
        session.add(Tombstone(expression_id=gone, reason=TombstoneReason.TAKEDOWN))
    assert await unread(run_env, checked) == 1


async def test_a_text_that_is_not_live_is_not_unread(
    run_env: RunEnvironment, checked: RegisteredSource, toy_api: "ToyApi"
) -> None:
    toy_api.add("A", toy_api.document("A", text="On PAPER"))
    first = await collect(run_env, checked)
    assert await unread(run_env, checked) == 1
    for verdict, count in ((RunVerdict.HELD, 0), (RunVerdict.PUBLISHABLE, 1)):
        async with run_env.session_factory.begin() as session:
            await session.execute(
                update(Run).where(Run.id == first.run.run_id).values(verdict=verdict)
            )
        assert await unread(run_env, checked) == count
    async with run_env.session_factory.begin() as session:
        expression = (await session.scalars(select(Expression))).one()
        session.add(Tombstone(expression_id=expression.id, reason=TombstoneReason.TAKEDOWN))
    assert await unread(run_env, checked) == 0


async def test_a_text_that_differs_is_not_unread(
    run_env: RunEnvironment, checked: RegisteredSource, toy_api: "ToyApi", command: Command
) -> None:
    toy_api.add("A", toy_api.document("A", text="On PAPER and WRONG"))
    await collect(run_env, checked)
    await collect(run_env, checked)  # two runs, two rows
    assert await unread(run_env, checked) == 1
    checked.collector_class.right.add("PAPER")  # type: ignore[attr-defined]
    code, [line], _ = await command(name("A"))
    assert (code, line["state"]) == (1, "differs")
    assert await unread(run_env, checked) == 0
    assert await still_open(run_env) == [name("A")]


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("On PAPER", {"differing": 0, "uncompared": 0, "unknown": 0}),
        ("Has a TYPO", {"differing": 0, "uncompared": 0, "unknown": 0}),
        ("Is BROKEN", {"differing": 0, "uncompared": 1, "unknown": 0}),
    ],
)
async def test_what_a_run_could_not_write_down_keeps_its_kind(
    run_env: RunEnvironment,
    checked: RegisteredSource,
    toy_api: "ToyApi",
    monkeypatch: pytest.MonkeyPatch,
    text: str,
    shown: dict[str, float],
) -> None:
    async def broken(*_: object) -> int:
        msg = "no"
        raise OSError(msg)

    toy_api.add("A", toy_api.document("A", text=text))
    with monkeypatch.context() as patched:
        patched.setattr(text_check, "record_findings", broken)
        await released(run_env, await collect(run_env, checked))
    assert await alerts(run_env, checked) == shown
    await check_open(run_env.session_factory, run_env.blobstore, checked)
    assert await alerts(run_env, checked) == shown
    [row] = await rows(run_env)
    states = {"PAPER": "not_checked", "TYPO": "contradicts", "BROKEN": "failed"}
    assert row.state == states[text.split()[-1]]


# --- the names that nobody knows ------------------------------------------------------------ #


async def test_the_command_lists_the_names_that_nobody_knows(
    run_env: RunEnvironment,
    checked: RegisteredSource,
    toy_api: "ToyApi",
    command: Command,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for document in "AB":
        toy_api.add(document, toy_api.document(document, text=f"{document} is NEW"))
    await collect(run_env, checked)
    code, printed, _ = await command("--unknown")
    known = {"unknown_name": "change NEW", "texts": 2, "first_document": name("A")}
    assert (code, printed) == (1, [known])

    found = staticmethod(lambda *_, **__: Found(unknown={"element X": 1, "element Y": 1}))
    monkeypatch.setattr(checked.collector_class, "second_reading", found)
    monkeypatch.setattr(text_check, "MAX_NAMES", 1)
    outcome = await collect(run_env, checked)
    assert (await stats(run_env, outcome.run.run_id))["unknown_left_out"] == 2
    code, printed, _ = await command("--unknown")
    assert [line.get("unknown_name") for line in printed] == ["change NEW", "element X", None]
    assert printed[-1]["left_out"] == 2

    checked.collector_class.right.update({"change NEW", "element X"})  # type: ignore[attr-defined]
    assert [line["left_out"] for line in (await command("--unknown"))[1]] == [2]


async def test_no_unknown_names(
    run_env: RunEnvironment, checked: RegisteredSource, toy_api: "ToyApi", command: Command
) -> None:
    toy_api.add("A")
    await collect(run_env, checked)
    assert await command("--unknown") == (0, [], "")


# --- the files at odds with themselves ------------------------------------------------------ #


async def test_the_files_at_odds_with_themselves_are_listed(
    run_env: RunEnvironment, checked: RegisteredSource, toy_api: "ToyApi", command: Command
) -> None:
    for document, text in {"A": "Has a TYPO", "B": "Is WRONG", "C": "Good."}.items():
        toy_api.add(document, toy_api.document(document, text=text))
    await collect(run_env, checked)
    code, printed, _ = await command("--contradicts")
    assert (code, [line["document"] for line in printed]) == (0, [name("A")])
    assert printed[0]["detail"] == "art_3 has the title 2"
    toy_api.items.clear()
    toy_api.add("A", toy_api.document("A", text="Good."))
    await released(run_env, await collect(run_env, checked))
    assert (await command("--contradicts"))[1] == [], "the source mended its file"


async def test_the_comparison_leaves_the_worker_free(
    run_env: RunEnvironment,
    checked: RegisteredSource,
    toy_api: "ToyApi",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    threads: list[threading.Thread] = []

    def second_reading(*_: object, **__: object) -> Found:
        threads.append(threading.current_thread())
        return Found({"extra": 1}, {"extra": "x"})

    monkeypatch.setattr(checked.collector_class, "second_reading", staticmethod(second_reading))
    toy_api.add("A")
    await collect(run_env, checked, daily=True)
    assert len(threads) == 2, "in the run, and again after it"
    assert threading.main_thread() not in threads


async def test_a_row_that_opens_during_the_comparison_stays_open(
    run_env: RunEnvironment,
    checked: RegisteredSource,
    toy_api: "ToyApi",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    toy_api.add("A", toy_api.document("A", text="Is WRONG"))
    toy_api.add("B")
    await collect(run_env, checked)
    sessions = run_env.session_factory
    [first] = await rows(run_env)

    async def right_and_then_a_release(*_: object) -> list[text_check.Live]:
        toy_api.add("A", toy_api.document("A", text="Is WRONG again"))
        await collect(run_env, checked)
        return [text_check.Live(1, None, first.raw_sha256)]  # what was live before

    monkeypatch.setattr(text_check, "compare_live", right_and_then_a_release)
    await check_open(sessions, run_env.blobstore, checked)
    first, second = await rows(run_env)
    assert first.settled_how is SettledHow.SAME
    assert second.settled_at is None
    assert await still_open(run_env) == [name("A")]


async def test_two_people_at_the_same_time(
    run_env: RunEnvironment, checked: RegisteredSource, toy_api: "ToyApi"
) -> None:
    toy_api.add("A", toy_api.document("A", text="Is WRONG"))
    await collect(run_env, checked)
    sessions = run_env.session_factory
    [row] = await rows(run_env)

    async def say(who: str) -> int:
        async with sessions.begin() as session:
            settled = await settle(session, [row.id], SettledHow.RIGHT, by=who, why="seen")
            await asyncio.sleep(0.1)
            return settled

    assert sorted(await asyncio.gather(say("one"), say("two"))) == [0, 1]


@pytest.mark.parametrize(
    ("words", "says"),
    [
        ((), "name the documents"),
        (("A", "--open"), "name the documents"),
        (("A", "--by", "x"), "go with --right"),
        (("--open", "--contradicts"), "name the documents"),
        (("--other-number", "--contradicts"), "name the documents"),
        (("--not-checked", "--open"), "--not-checked"),
        (("A", "B", "--right", "--by", "x", "--why", "y"), "one document"),
        (("A", "--right", "--by", "x"), "--right needs"),
        (("A", "--right", "--by", " ", "--why", "y"), "--right needs"),
        (("A",), "has never run"),
    ],
)
async def test_a_mistake_in_the_command(
    command: Command, words: tuple[str, ...], says: str
) -> None:
    code, printed, error = await command(*words)
    assert (code, printed) == (2, [])
    assert says in error


async def test_a_source_that_cannot_be_compared(
    unchecked: RegisteredSource, command: Command, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "load_registry", lambda: Registry([unchecked]))
    code, _, error = await command("A")
    assert code == 2 and "no second way" in error


# --- the figures --------------------------------------------------------------------- #


async def test_the_figures_that_the_alerts_read(
    run_env: RunEnvironment, checked: RegisteredSource, toy_api: "ToyApi"
) -> None:
    async def shown() -> tuple[float | None, ...]:
        return tuple((await alerts(run_env, checked)).values())

    right = checked.collector_class.right  # type: ignore[attr-defined]
    toy_api.add("A", toy_api.document("A", text="Is WRONG and NEW"))
    toy_api.add("B", toy_api.document("B", text="Is BROKEN"))
    toy_api.add("C")
    assert await shown() == (0, 0, 0)
    first = await collect(run_env, checked)
    assert await shown() == (1, 1, 1)

    toy_api.items.clear()  # a day without documents proves nothing
    await collect(run_env, checked, daily=True)
    assert await shown() == (1, 1, 1)

    async def judged(verdict: RunVerdict) -> None:
        async with run_env.session_factory.begin() as session:
            await session.execute(
                update(Run).where(Run.id == first.run.run_id).values(verdict=verdict)
            )

    await judged(RunVerdict.HELD)  # nobody sees those texts
    assert await shown() == (0, 0, 0)
    await judged(RunVerdict.PUBLISHABLE)

    right.add("change NEW")  # the code has learned the name
    assert await shown() == (1, 1, 0)
    right.update({"WRONG", "BROKEN"})  # the comparison failed by chance, or is mended
    await collect(run_env, checked, daily=True)
    assert await shown() == (0, 0, 0)


async def test_a_run_that_compared_nothing_leaves_no_figure_behind(
    run_env: RunEnvironment, checked: RegisteredSource, toy_api: "ToyApi"
) -> None:
    toy_api.add("A", toy_api.document("A", text="Is WRONG"))
    await collect(run_env, checked)
    checked.collector_class.right.add("WRONG")  # type: ignore[attr-defined]
    last = await collect(run_env, checked, daily=True)
    async with run_env.session_factory.begin() as session:
        run = await session.get_one(Run, last.run.run_id)
        run.stats = {key: value for key, value in run.stats.items() if key != "second_reading"}
    assert await alerts(run_env, checked) == {"differing": 0, "uncompared": 0, "unknown": 0}


async def test_figures_that_cannot_be_read_keep_their_values_and_stop_no_others(
    run_env: RunEnvironment,
    checked: RegisteredSource,
    toy_api: "ToyApi",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    toy_api.add("A", toy_api.document("A", text="Is WRONG"))
    await collect(run_env, checked)
    registry = CollectorRegistry()
    figures = SourceFigures(registry)
    daily = replace(checked, config=checked.config.model_copy(update={"enabled": True}))
    await show_sources(run_env.session_factory, [daily], [], figures)

    async def broken(session: AsyncSession, _: str) -> None:
        await session.execute(select(literal(1) / 0))

    monkeypatch.setattr(source_metrics, "count_open", broken)
    later = datetime.now(UTC) + timedelta(minutes=5)
    await show_sources(run_env.session_factory, [daily, daily], [], figures, later)
    labels = {"source": checked.key}
    assert registry.get_sample_value("lawc_source_differing_texts", labels) == 1
    assert registry.get_sample_value(source_metrics.READ_AT) == later.timestamp()


async def test_a_source_that_compares_nothing_has_no_figures(
    run_env: RunEnvironment, unchecked: RegisteredSource, toy_api: "ToyApi"
) -> None:
    toy_api.add("A")
    await collect(run_env, unchecked, daily=True)
    assert set((await alerts(run_env, unchecked)).values()) == {None}


@pytest.mark.parametrize("how", [SettledHow.RIGHT, SettledHow.BY_HAND])
@pytest.mark.parametrize(
    "said",
    [
        {},
        {"settled_by": "a tester"},
        {"settled_why": "seen"},
        {"settled_by": "", "settled_why": ""},
    ],
)
async def test_the_table_refuses_a_word_without_who_or_why(
    run_env: RunEnvironment,
    checked: RegisteredSource,
    toy_api: "ToyApi",
    said: dict[str, str],
    how: SettledHow,
) -> None:
    toy_api.add("A", toy_api.document("A", text="Is WRONG"))
    await collect(run_env, checked)
    right = update(TextCheck).values(settled_at=func.now(), settled_how=how, **said)
    with pytest.raises(IntegrityError, match="said_with_who_and_why"):
        async with run_env.session_factory.begin() as session:
            await session.execute(right)
