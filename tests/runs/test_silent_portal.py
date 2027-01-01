"""A run ends when its portal gives no answer to request after request (issue #167).

The worker makes one run at a time, so a portal that accepts connections and never answers held
up every other source for hours. docs/fetch-layer.md §3.5. No test waits: the portal moves the
run's clock by the time that its silence takes. Copying runs are in test_collect_only.py, and the
look-back in test_look_back.py."""

from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from datetime import date, datetime
from typing import TYPE_CHECKING, Any

import httpx2
import pytest

from lawc.collectors.base import CollectorError, DocRef
from lawc.collectors.registry import RegisteredSource
from lawc.db.models import Run, RunKind, RunStatus, RunVerdict
from lawc.fetch import ManualClock
from lawc.fetch.silence import SilenceLimit
from lawc.health import HealthEvaluator
from lawc.health.triage import TRANSIENT, TriageDecision
from lawc.pipeline.service import run_pipeline
from lawc.runs import service
from lawc.runs.service import RunEnvironment, run_source

if TYPE_CHECKING:
    from tests.runs.conftest import ToyApi

HOST = "toy.example.test"
HOUR = 3600
WINDOW = (date(2026, 1, 1), date(2026, 1, 1))


def timing_out(
    env: RunEnvironment,
    api: "ToyApi",
    silent: Callable[[str], bool],
    seconds: float = 60,
    *,
    dies: bool = False,
) -> tuple[RunEnvironment, ManualClock]:
    """The environment whose portal never answers the paths that `silent` picks. One that `dies`
    answers nothing at all from the first of them on."""
    clock, dead = ManualClock(), False

    async def handle(request: httpx2.Request) -> httpx2.Response:
        nonlocal dead
        if dead or silent(request.url.path):
            dead = dies
            api.requests.append(request)
            clock.now += seconds
            msg = "no answer"
            raise httpx2.ReadTimeout(msg)
        return await api.handle(request)

    return replace(env, clock=clock, transport=httpx2.MockTransport(handle)), clock


async def row(env: RunEnvironment, run_id: int) -> Run:
    async with env.session_factory() as session:
        return await session.get_one(Run, run_id)


async def test_a_dead_portal_ends_the_run_within_the_hour_and_says_why(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    toy_api.add("GOOD")
    for number in range(200):
        toy_api.add(f"D{number}")
    env, clock = timing_out(run_env, toy_api, lambda path: path.startswith("/docs/D"), dies=True)
    decisions: list[TriageDecision] = []

    async def note(decision: TriageDecision) -> None:
        decisions.append(decision)

    outcome = await run_pipeline(env, toy, verdicts=HealthEvaluator(on_triage=note))

    assert clock.now < HOUR
    assert outcome.run.status == RunStatus.FAILED
    asked = outcome.run.failed
    assert 5 <= asked < 20
    assert (outcome.run.discovered, outcome.run.parsed) == (asked + 2, 1)
    assert outcome.run.error is not None
    assert outcome.run.error.startswith(
        f"NoAnswerError: {HOST} gave an error or no answer to {asked} requests in a row"
    )
    assert outcome.run.error.endswith("The last one: ReadTimeout: no answer")
    stats = (await row(run_env, outcome.run.run_id)).stats
    assert (stats["stopped"], stats["stopped_host"]) == ("no_answer", HOST)
    assert stats["stopped_requests"] == asked
    assert stats["fetch_outcomes"] == {"ok": 2, "error": asked}
    assert "closed_host" not in stats
    # As after every stop: nothing of it is published, and it is run again. No incident.
    assert outcome.publish.verdict is RunVerdict.QUARANTINED
    assert HOST in outcome.publish.reason
    [decision] = decisions
    assert (decision.actions, decision.failing_host) == (TRANSIENT, HOST)


async def test_scattered_failures_do_not_end_a_run(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    for number in range(60):
        toy_api.add(f"{'D' if number % 5 else 'GOOD'}{number}")
    env, clock = timing_out(run_env, toy_api, lambda path: path.startswith("/docs/D"))
    outcome = await run_source(env, toy)
    assert (outcome.status, outcome.failed, outcome.parsed) == (RunStatus.SUCCEEDED, 48, 12)
    assert clock.now > 2 * HOUR


async def test_a_row_of_broken_documents_does_not_end_a_run(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    for number in range(40):
        toy_api.add(f"D{number}")
        toy_api.statuses[f"D{number}"] = 500
    toy_api.add("GOOD")
    env, _ = timing_out(run_env, toy_api, lambda path: False)
    outcome = await run_source(env, toy)
    assert (outcome.status, outcome.failed, outcome.parsed) == (RunStatus.SUCCEEDED, 40, 1)


async def test_lists_without_an_answer_end_a_run_too(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    """A collector can go on after a list that failed, and ask the next one."""
    toy_class: Any = toy.collector_class

    class ManyLists(toy_class):  # type: ignore[misc]
        async def discover(
            self, since: datetime, *, route: str | None = None
        ) -> AsyncIterator[DocRef]:
            for number in range(200):
                try:
                    (await self.http.get(f"https://{HOST}/lists/{number}")).require_body()
                except CollectorError:
                    continue
                yield DocRef(native_id="never", url=f"https://{HOST}/docs/x.json")

    env, clock = timing_out(run_env, toy_api, lambda path: path.startswith("/lists/"))
    outcome = await run_source(env, replace(toy, collector_class=ManyLists))
    assert outcome.status == RunStatus.FAILED
    assert clock.now < HOUR
    stats = (await row(run_env, outcome.run_id)).stats
    assert (stats["stopped"], stats["stopped_host"]) == ("no_answer", HOST)


async def test_lists_and_documents_count_together(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    """An answer to a list shows that the portal is there."""
    toy_class: Any = toy.collector_class

    class ListByList(toy_class):  # type: ignore[misc]
        async def discover(
            self, since: datetime, *, route: str | None = None
        ) -> AsyncIterator[DocRef]:
            for number in range(5):
                async for ref in super().discover(since, route=route):
                    name = f"{ref.native_id}-{number}"
                    yield ref.model_copy(update={"native_id": name, "expression_native_id": name})

    for number in range(4):
        toy_api.add(f"D{number}")
    env, clock = timing_out(run_env, toy_api, lambda path: path.startswith("/docs/D"), 120)
    outcome = await run_source(env, replace(toy, collector_class=ListByList))
    assert (outcome.status, outcome.failed) == (RunStatus.SUCCEEDED, 20)
    assert clock.now > 2 * HOUR


async def test_a_backfill_outlives_an_outage(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    """It can have days behind it: an outage costs it the documents of that time, not the run."""
    for number in range(50):
        toy_api.add(f"D{number}")
    toy_api.add("GOOD")
    env, clock = timing_out(run_env, toy_api, lambda path: path.startswith("/docs/D"))
    outcome = await run_source(env, toy, kind=RunKind.BACKFILL, window=WINDOW, route="all")
    assert clock.now > 2 * HOUR
    assert (outcome.status, outcome.failed, outcome.parsed) == (RunStatus.SUCCEEDED, 50, 1)


async def test_a_refusal_of_the_extra_question_blocks_the_run_and_says_why(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    for number in range(50):
        toy_api.add(f"D{number}")
    env, _ = timing_out(run_env, toy_api, lambda path: path.startswith("/docs/D"))
    portal = env.transport
    assert portal is not None

    async def handle(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/changes" and toy_api.requests:
            return httpx2.Response(403)
        return await portal.handle_async_request(request)

    env = replace(env, transport=httpx2.MockTransport(handle))
    outcome = await run_pipeline(env, toy, verdicts=HealthEvaluator())
    assert outcome.publish.verdict is RunVerdict.BLOCKED
    assert "(HTTP 403 Forbidden)" in outcome.publish.reason
    stats = (await row(run_env, outcome.run.run_id)).stats
    assert (stats["closed_host"], stats["refused"]) == (HOST, "HTTP 403 Forbidden")
    assert stats["fetch_outcomes"] == {"ok": 1, "error": 10, "blocked": 1}
    assert "stopped" not in stats


async def test_a_run_that_reads_stored_answers_has_no_limit(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    """A re-parse asks no portal: what it does not find in the store is no silence."""
    for number in range(40):  # the 31st would end a run that asks a portal
        toy_api.add(f"D{number}")
    env, _ = timing_out(run_env, toy_api, lambda path: path.startswith("/docs/D"))
    outcome = await run_source(replace(env, sends_nothing=True), toy)
    assert (outcome.status, outcome.failed) == (RunStatus.SUCCEEDED, 40)


async def test_it_ends_a_run_at_the_pace_that_production_uses(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The shared pace in Postgres and the machine's own clock, so without the half hour."""
    monkeypatch.setattr(service, "RUN_SILENCE", SilenceLimit(requests=5, seconds=0))
    for number in range(20):
        toy_api.add(f"D{number}")

    async def handle(request: httpx2.Request) -> httpx2.Response:
        if request.url.path.startswith("/docs/"):
            toy_api.feed_status = 501  # not tried again, so nothing waits
            return httpx2.Response(501)
        return await toy_api.handle(request)

    outcome = await run_source(replace(run_env, transport=httpx2.MockTransport(handle)), toy)
    assert (outcome.status, outcome.failed) == (RunStatus.FAILED, 5)
    assert "5 requests in a row" in (outcome.error or "")


async def test_a_portal_that_answers_only_its_list_ends_the_run_within_two_hours(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    """And its first document, here the smallest answer: that one shows twice that the portal is
    there. 200 documents without an answer take 10 hours."""
    toy_api.add("GOOD")
    for number in range(200):
        toy_api.add(f"D{number}")
    env, clock = timing_out(run_env, toy_api, lambda path: path.startswith("/docs/D"))
    outcome = await run_pipeline(env, toy, verdicts=HealthEvaluator())
    assert 1.5 * HOUR <= clock.now <= 2 * HOUR
    assert outcome.run.status == RunStatus.FAILED
    assert (outcome.run.failed, outcome.run.parsed) == (30, 1), "it keeps what it has"
    assert outcome.publish.verdict is RunVerdict.QUARANTINED
    assert "30 requests in a row" in (outcome.run.error or "")
    assert "it still answered another address 2 times" in (outcome.run.error or "")
    asked = [request.url.path for request in toy_api.requests]
    assert [path for path in asked if "/D" not in path] == ["/changes", *["/docs/GOOD.json"] * 3]
    stats = (await row(run_env, outcome.run.run_id)).stats
    assert (stats["stopped"], stats["stopped_requests"]) == ("no_answer", 30)
    assert stats["fetch_outcomes"] == {"ok": 2, "error": 30}
