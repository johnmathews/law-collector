"""W61: a run stops at once when its portal is closed, and its files are kept.

Until W61 a run went on after a bot check and marked every later document as failed. These
runs have a clock of their own, so their pace is in memory. `test_shared_pace_runs.py` does
the same with the shared pace."""

from dataclasses import replace
from datetime import date
from typing import TYPE_CHECKING

import httpx2
from sqlalchemy import select

from lawc.collectors.registry import RegisteredSource
from lawc.db.models import Run, RunKind, RunStatus, RunVerdict
from lawc.fetch import ManualClock
from lawc.pipeline.service import run_pipeline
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
