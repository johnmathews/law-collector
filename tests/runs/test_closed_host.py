"""W61: a run stops at once when its portal is closed, and its files are kept.

Until W61 a run went on after a bot check and marked every later document as failed. These
first runs have a clock of their own, so their pace is in memory; the others share it through
Postgres, as real runs do."""

from collections.abc import AsyncIterator, Callable, Coroutine
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any

import httpx2
import pytest
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import OperationalError

from lawc.collectors.base import DocRef, NormalizedDocument, RawSnapshot, WebPageError
from lawc.collectors.registry import RegisteredSource
from lawc.db.models import Expression, Run, RunKind, RunStatus, RunVerdict
from lawc.db.models.fetch import FetchHost, FetchHostEvent, FetchHostEventKind, FetchSlot
from lawc.db.models.staging import StagedItem
from lawc.fetch import ManualClock, shared
from lawc.health import HealthEvaluator
from lawc.health.triage import Action, TriageDecision
from lawc.pipeline.service import PipelineOutcome, run_pipeline
from lawc.runs.jobs import prune_staged_items
from lawc.runs.reuse import rerun_reusing
from lawc.runs.service import RunEnvironment

if TYPE_CHECKING:
    from tests.runs.conftest import ToyApi

WINDOW = (date(2026, 1, 1), date(2026, 1, 1))


async def test_a_run_stops_at_the_first_bot_check(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    for name in ("A", "B", "C", "D"):
        toy_api.add(name)

    async def handle(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/docs/B.json":
            toy_api.requests.append(request)
            return httpx2.Response(202, headers={"x-amzn-waf-action": "challenge"})
        return await toy_api.handle(request)

    env = replace(run_env, clock=ManualClock(), transport=httpx2.MockTransport(handle))
    outcome = await run_pipeline(env, toy, kind=RunKind.BACKFILL, window=WINDOW, route="all")

    assert [request.url.path for request in toy_api.requests] == [
        "/all",
        "/docs/A.json",
        "/docs/B.json",
    ]
    assert outcome.run.status == RunStatus.FAILED
    assert "x-amzn-waf-action" in (outcome.run.error or "")
    assert (outcome.run.discovered, outcome.run.parsed, outcome.run.failed) == (2, 1, 1)
    assert outcome.publish.verdict is RunVerdict.BLOCKED
    async with run_env.session_factory() as session:
        stats = (await session.scalars(select(Run.stats))).one()
    assert stats["fetch_outcomes"] == {"ok": 2, "blocked": 1}
    assert stats["closed_host"] == "toy.example.test"


async def test_a_bot_check_on_the_last_document_stops_the_run_too(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    """A run that `succeeded` cannot be reused, so it must not end as one."""
    toy_api.add("A")
    toy_api.statuses["A"] = 403
    env = replace(run_env, clock=ManualClock())
    outcome = await run_pipeline(env, toy, kind=RunKind.BACKFILL, window=WINDOW, route="all")
    assert outcome.run.status == RunStatus.FAILED
    assert outcome.publish.verdict is RunVerdict.BLOCKED


HTML = {"content-type": "text/html"}
LOGIN = b'<html><title>Sign in</title><body><input type="password"/></body></html>'
NOTICE = b"<html><title>Maintenance</title><body>Back soon.</body></html>"


def _sends(
    toy_api: "ToyApi", path: str, page: bytes
) -> Callable[[httpx2.Request], Coroutine[None, None, httpx2.Response]]:
    async def handle(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == path:
            toy_api.requests.append(request)
            return httpx2.Response(200, content=page, headers=HTML)
        return await toy_api.handle(request)

    return handle


async def test_a_run_stops_at_the_first_login_page_and_its_reason_says_so(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    for name in ("A", "B", "C"):
        toy_api.add(name)
    transport = httpx2.MockTransport(_sends(toy_api, "/docs/B.json", LOGIN))
    env = replace(run_env, clock=ManualClock(), transport=transport)
    outcome = await run_pipeline(
        env, toy, kind=RunKind.BACKFILL, window=WINDOW, route="all", verdicts=HealthEvaluator()
    )
    assert [request.url.path for request in toy_api.requests][-1] == "/docs/B.json"
    assert outcome.publish.verdict is RunVerdict.BLOCKED
    assert "refused 1 request (HTTP 200 with a login page)" in outcome.publish.reason
    assert "`lawc rates show toy.example.test` gives the address" in outcome.publish.reason
    assert "`lawc rates open toy.example.test --rate N" in outcome.publish.reason
    async with run_env.session_factory() as session:
        assert (await session.scalars(select(StagedItem.id))).all() != []  # A is kept


async def test_a_web_page_in_place_of_a_document_fails_that_document_alone(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    for name in ("A", "B", "C"):
        toy_api.add(name)
    transport = httpx2.MockTransport(_sends(toy_api, "/docs/B.json", NOTICE))
    env = replace(run_env, clock=ManualClock(), transport=transport)
    outcome = await run_pipeline(
        env, toy, kind=RunKind.BACKFILL, window=WINDOW, route="all", verdicts=HealthEvaluator()
    )
    assert (outcome.run.parsed, outcome.run.failed) == (2, 1)
    assert outcome.run.status == RunStatus.SUCCEEDED
    assert "most often: HTTP 200 with a web page (title 'Maintenance')" in outcome.publish.reason


async def test_a_page_that_only_the_reader_knows_is_no_drift(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    """The EU sends its documents as XHTML, so its reader knows a page that is none. Here it
    comes after a 404 for the first format, and in place of a document that is published: that
    one stays as it was."""
    toy_class: Any = toy.collector_class
    decisions: list[TriageDecision] = []

    class TwoFormats(toy_class):  # type: ignore[misc]
        async def fetch(self, ref: DocRef) -> RawSnapshot:
            first = await self.http.get(f"{ref.url}.first")
            assert not first.ok
            return await super().fetch(ref)  # type: ignore[no-any-return]

        def parse(self, raw: RawSnapshot) -> NormalizedDocument:
            if raw.body == b"a page":
                msg = "no mark (title 'Back soon')"
                raise WebPageError(msg)
            return super().parse(raw)  # type: ignore[no-any-return]

    async def keep(decision: TriageDecision) -> None:
        decisions.append(decision)

    source = replace(toy, collector_class=TwoFormats)
    env = replace(run_env, clock=ManualClock())
    toy_api.add("A", version="A@2026-01-01")
    toy_api.add("B", version="B@2026-01-01")
    verdicts = HealthEvaluator(on_triage=keep)

    async def run() -> tuple[PipelineOutcome, dict[str, Any]]:
        outcome = await run_pipeline(env, source, verdicts=verdicts)
        async with run_env.session_factory() as session:
            run = await session.get_one(Run, outcome.run.run_id)
        return outcome, run.stats

    async def texts() -> list[str | None]:
        async with run_env.session_factory() as session:
            found = await session.scalars(
                select(Expression.raw_sha256).order_by(Expression.native_id)
            )
            return list(found)

    first, _ = await run()
    assert first.publish.verdict is RunVerdict.PUBLISHABLE
    before = await texts()
    toy_api.documents["B"] = b"a page"
    outcome, stats = await run()
    assert outcome.publish.verdict is RunVerdict.QUARANTINED
    assert "1 of 2 documents could not be fetched" in outcome.publish.reason
    assert (stats["failures"], stats["web_pages"]) == ({"web_page": 1}, 1)
    assert stats["outcomes_set_aside"] == {"not_found": 2}
    assert stats["unreadable_works"] == 0
    assert decisions[-1].transient
    toy_api.add("C")
    for name in "DEFGHIJKLMNO":
        toy_api.add(name)
    outcome, _ = await run()  # one of fifteen: published without it
    assert outcome.publish.verdict is RunVerdict.PUBLISHABLE
    assert "1 web page in place of a document" in outcome.publish.reason
    assert (await texts())[:2] == before


@pytest.mark.parametrize(("last", "passing"), [(503, True), (404, False), (406, False)])
async def test_a_documents_last_answer_is_the_one_that_counts(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi", last: int, passing: bool
) -> None:
    """A 404 for its first format says nothing about a document whose second one gets a 503.
    A 406 for the second one does: the portal works and has no file in that format either."""
    toy_class: Any = toy.collector_class
    decisions: list[TriageDecision] = []

    class TwoFormats(toy_class):  # type: ignore[misc]
        async def fetch(self, ref: DocRef) -> RawSnapshot:
            await self.http.get(f"{ref.url}.first")
            return await super().fetch(ref)  # type: ignore[no-any-return]

    async def keep(decision: TriageDecision) -> None:
        decisions.append(decision)

    toy_api.add("A")
    toy_api.statuses["A"] = last
    outcome = await run_pipeline(
        replace(run_env, clock=ManualClock()),
        replace(toy, collector_class=TwoFormats),
        verdicts=HealthEvaluator(on_triage=keep),
    )
    async with run_env.session_factory() as session:
        stats = (await session.get_one(Run, outcome.run.run_id)).stats
    assert stats["outcomes_set_aside"] == {"not_found": 1}
    assert decisions[-1].transient is passing


async def test_a_web_page_in_place_of_a_list_is_passing(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    decisions: list[TriageDecision] = []

    async def keep(decision: TriageDecision) -> None:
        decisions.append(decision)

    transport = httpx2.MockTransport(_sends(toy_api, "/all", NOTICE))
    env = replace(run_env, clock=ManualClock(), transport=transport)
    outcome = await run_pipeline(
        env,
        toy,
        kind=RunKind.BACKFILL,
        window=WINDOW,
        route="all",
        verdicts=HealthEvaluator(on_triage=keep),
    )
    assert outcome.publish.verdict is RunVerdict.QUARANTINED
    assert "with a web page (title 'Maintenance')" in outcome.publish.reason
    async with run_env.session_factory() as session:
        stats = (await session.scalars(select(Run.stats))).one()
    assert (stats["web_pages"], stats["failures"]) == (1, {})
    [decision] = decisions
    assert Action.OPEN_INCIDENT not in decision.actions


# --- through Postgres --------------------------------------------------------------------- #


async def backfill(env: RunEnvironment, source: RegisteredSource) -> PipelineOutcome:
    return await run_pipeline(env, source, kind=RunKind.BACKFILL, window=WINDOW, route="all")


async def close(env: RunEnvironment, *, opened: datetime | None = None) -> None:
    values = {"closed_at": func.now(), "closed_by": "run 9", "closed_reason": "a bot check"}
    async with env.session_factory.begin() as session:
        await session.execute(delete(FetchHost))
        session.add(FetchHost(host="toy.example.test", opened_at=opened))
        if opened is None:
            await session.flush()
            await session.execute(update(FetchHost).values(**values))


async def test_a_bot_check_to_one_run_stops_the_next_before_its_first_request(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    toy_api.add("A")
    toy_api.add("B")
    toy_api.statuses["B"] = 403
    first = await backfill(run_env, toy)
    assert first.publish.verdict is RunVerdict.BLOCKED
    toy_api.requests.clear()

    second = await backfill(run_env, toy)

    assert toy_api.requests == []
    assert second.run.status == RunStatus.FAILED
    assert "closed" in (second.run.error or "")
    assert f"run {first.run.run_id}" in (second.run.error or "")
    assert second.publish.verdict is RunVerdict.BLOCKED
    async with run_env.session_factory() as session:
        stats = await session.scalar(select(Run.stats).where(Run.id == second.run.run_id))
        event = (
            await session.scalars(
                select(FetchHostEvent).where(FetchHostEvent.kind == FetchHostEventKind.CLOSED)
            )
        ).one()
        requests = await session.scalar(select(func.sum(FetchSlot.requests)))
    assert stats is not None
    assert stats["fetch_outcomes"] == {"blocked": 1}
    assert stats["closed_host"] == "toy.example.test"
    assert event.who == f"run {first.run.run_id}"
    assert requests == 3  # the list, A and B


async def test_a_run_stops_when_another_process_closes_the_portal(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    for name in ("A", "B", "C", "D"):
        toy_api.add(name)

    async def handle(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/docs/A.json":
            await close(run_env)
        return await toy_api.handle(request)

    outcome = await backfill(replace(run_env, transport=httpx2.MockTransport(handle)), toy)
    assert [request.url.path for request in toy_api.requests] == ["/all", "/docs/A.json"]
    assert outcome.run.status == RunStatus.FAILED
    assert outcome.run.discovered == 2, "C and D are not tried, and not counted as failed"
    assert outcome.publish.verdict is RunVerdict.BLOCKED


async def test_a_refused_list_keeps_what_was_staged_before_it(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    """A backfill reads its list page by page between the documents."""
    toy_class: Any = toy.collector_class
    toy_api.add("A")

    class TwoPages(toy_class):  # type: ignore[misc]
        async def _feed(self, url: str, route: str) -> AsyncIterator[DocRef]:
            async for ref in super()._feed(url, route):
                yield ref
            toy_api.feed_status = 403
            async for ref in super()._feed(url, route):
                yield ref

    outcome = await backfill(run_env, replace(toy, collector_class=TwoPages))
    assert outcome.publish.verdict is RunVerdict.BLOCKED
    in_four_days = datetime.now(UTC) + timedelta(days=4)
    await prune_staged_items(
        run_env.session_factory, older_than=timedelta(days=3), now=in_four_days
    )
    async with run_env.session_factory() as session:
        stats = (await session.scalars(select(Run.stats))).one()
        staged = await session.scalar(select(func.count()).select_from(StagedItem))
    assert stats["closed_host"] == "toy.example.test"
    assert staged == 1


async def test_after_opening_the_stopped_run_is_continued(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    toy_class: Any = toy.collector_class
    monday = datetime(2026, 1, 5, tzinfo=UTC)

    class Dated(toy_class):  # type: ignore[misc]
        async def _feed(self, url: str, route: str) -> AsyncIterator[DocRef]:
            async for ref in super()._feed(url, route):
                yield ref.model_copy(
                    update={"source_modified": monday, "accept": "application/json"}
                )

    dated = replace(toy, collector_class=Dated)
    toy_api.add("A", version="A@2026-01-01")
    toy_api.add("B", version="B@2026-01-01")
    toy_api.statuses["B"] = 403
    stopped = await backfill(run_env, dated)
    del toy_api.statuses["B"]
    await close(run_env, opened=datetime.now(UTC))
    toy_api.requests.clear()

    outcome, stats = await rerun_reusing(
        run_env, dated, stopped.run.run_id, window=WINDOW, route="all"
    )

    assert outcome.publish.verdict is RunVerdict.PUBLISHABLE, outcome.publish.reason
    assert (stats["reused"], stats["fetched"]) == (1, {"not_staged": 1})
    assert [request.url.path for request in toy_api.requests] == ["/all", "/docs/B.json"]


@pytest.mark.parametrize(
    ("opened_days_ago", "kept"), [(None, True), (2, True), (4, False)], ids=["closed", "2", "4"]
)
async def test_a_stopped_runs_documents_stay_until_three_days_after_opening(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    opened_days_ago: int | None,
    kept: bool,
) -> None:
    toy_api.add("A")
    toy_api.add("B")
    toy_api.statuses["B"] = 403
    await backfill(run_env, toy)
    now = datetime.now(UTC) + timedelta(days=30)
    if opened_days_ago is not None:
        await close(run_env, opened=now - timedelta(days=opened_days_ago))

    await prune_staged_items(run_env.session_factory, older_than=timedelta(days=3), now=now)

    async with run_env.session_factory() as session:
        left = await session.scalar(select(func.count()).select_from(StagedItem))
    assert left == (1 if kept else 0)


async def test_a_run_stops_when_the_database_of_the_pace_stays_away(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The run's own queries work here: only the pace's do not."""
    toy_api.add("A")

    async def away(*_: object) -> None:
        raise OperationalError("SELECT 1", {}, Exception("server closed the connection"))

    monkeypatch.setattr(shared.SharedPace, "_ask", away)
    monkeypatch.setattr(shared, "DATABASE_AWAY_SECONDS", 0.0)
    outcome = await backfill(run_env, toy)
    assert toy_api.requests == []
    assert outcome.run.status == RunStatus.FAILED
    assert "database stayed away" in (outcome.run.error or "")
    assert outcome.publish.verdict is RunVerdict.QUARANTINED
    async with run_env.session_factory() as session:
        stats = (await session.scalars(select(Run.stats))).one()
    assert (stats["stopped"], stats["fetch_outcomes"]) == ("database", {}), "nothing was asked"
    assert "stopped_host" not in stats
