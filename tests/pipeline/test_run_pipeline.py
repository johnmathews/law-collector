"""`run_pipeline`: run_source with the staging sink, then the verdict, then publication.

Also where discovery starts: from the last *published* run, so the items of a held or
quarantined run are discovered again.
"""

from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING

from sqlalchemy import select

from lawc.collectors.registry import RegisteredSource
from lawc.db.models import ChangeKind, Run, RunKind, RunVerdict, Work
from lawc.pipeline import release_run, run_pipeline
from lawc.runs.service import RunEnvironment

if TYPE_CHECKING:
    from tests.pipeline.conftest import FixedVerdict, PipelineHarness, ToyBody
    from tests.runs.conftest import ToyApi


def _since_of_last_feed_request(api: "ToyApi") -> datetime:
    feeds = [request for request in api.requests if request.url.path == "/changes"]
    return datetime.fromisoformat(feeds[-1].url.params["since"])


async def test_the_outcome_carries_the_run_and_its_verdict(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    toy_api.add("A")
    toy_api.withdraw("Z")
    outcome = await run_pipeline(run_env, toy)

    summary = outcome.summary()
    assert summary["status"] == "succeeded"
    assert summary["verdict"] == "publishable"
    assert "0 of 0 published works" in summary["verdict_reason"]
    assert summary["changes"]["new_works"] == 1
    assert summary["changes"]["unknown_withdrawals"] == 1
    assert summary["changes"]["events"] == {"added": 1}
    assert summary["published"] is True


async def test_a_run_that_changes_too_much_is_held_until_released(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    toy_body: "ToyBody",
    harness: "PipelineHarness",
) -> None:
    toy_api.add("A", toy_body("A", articles=(("1", None, "Eerste tekst van A."),)))
    toy_api.add("B", toy_body("B", articles=(("1", None, "Eerste tekst van B."),)))
    await run_pipeline(run_env, toy)
    published = await harness.events()

    toy_api.items.clear()
    toy_api.add("A", toy_body("A", articles=(("1", None, "Tweede tekst van A."),)))
    toy_api.add("B", toy_body("B", articles=(("1", None, "Tweede tekst van B."),)))
    held = await run_pipeline(run_env, toy)  # 2 of 2 changed, above the toy's 50%

    assert held.publish is not None
    assert held.publish.verdict is RunVerdict.HELD
    assert "2 of 2" in held.publish.reason
    assert f"lawc release {held.run.run_id}" in held.publish.reason
    assert await harness.events() == published

    released = await release_run(run_env.session_factory, held.run.run_id, reason="new year")
    assert released.verdict is RunVerdict.PUBLISHABLE
    events = await harness.events(after=published[-1].id)
    assert [event.kind for event in events] == [ChangeKind.MODIFIED] * 2


async def test_discovery_starts_from_the_last_published_run(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    fixed_verdict: "type[FixedVerdict]",
) -> None:
    toy_api.add("A")
    before_first = datetime.now(UTC)
    first = await run_pipeline(run_env, toy)
    initial = timedelta(days=toy.config.schedule.initial_lookback_days)
    assert _since_of_last_feed_request(toy_api) <= before_first - initial + timedelta(seconds=5)

    quarantined = await run_pipeline(
        run_env, toy, verdicts=fixed_verdict(RunVerdict.QUARANTINED, "volume halved")
    )
    assert quarantined.publish is not None
    assert quarantined.publish.verdict is RunVerdict.QUARANTINED

    await run_pipeline(run_env, toy)
    async with run_env.session_factory() as session:
        published = await session.get(Run, first.run.run_id)
    assert published is not None
    overlap = timedelta(hours=toy.config.schedule.overlap_hours)
    # Not from the quarantined run: from the last one that published.
    assert _since_of_last_feed_request(toy_api) == published.started_at - overlap


async def test_days_of_fallback_runs_do_not_move_the_next_primary_window(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    """W46: a fallback route can miss what only the primary lists (nl_op's `event-files`
    misses a metadata change). After three days of published fallback runs, more than the
    overlap covers, the next primary run reads from the last primary run."""
    toy_api.add("A")
    now = datetime.now(UTC)
    primary = await run_pipeline(run_env, toy, kind=RunKind.SCHEDULED)
    started = {primary.run.run_id: now - timedelta(days=4)}
    for days in (3, 2, 1):
        fallback = await run_pipeline(run_env, toy, kind=RunKind.SCHEDULED, route="all")
        assert fallback.publish is not None
        assert fallback.publish.verdict is RunVerdict.PUBLISHABLE
        started[fallback.run.run_id] = now - timedelta(days=days)
    async with run_env.session_factory.begin() as session:
        for run_id, at in started.items():
            run = await session.get(Run, run_id)
            assert run is not None
            run.started_at = at

    await run_pipeline(run_env, toy, kind=RunKind.SCHEDULED)

    overlap = timedelta(hours=toy.config.schedule.overlap_hours)
    assert _since_of_last_feed_request(toy_api) == now - timedelta(days=4) - overlap


async def test_an_explicit_since_and_a_backfill_window_are_kept(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    toy_api.add("A")
    since = datetime(2026, 12, 1, tzinfo=UTC)
    outcome = await run_pipeline(run_env, toy, since=since)
    assert outcome.run.since == since
    assert _since_of_last_feed_request(toy_api) == since

    backfill = await run_pipeline(
        run_env, toy, kind=RunKind.BACKFILL, window=(date(2020, 1, 1), date(2020, 12, 31))
    )
    assert backfill.run.kind is RunKind.BACKFILL
    assert backfill.publish is not None
    assert backfill.publish.verdict is RunVerdict.PUBLISHABLE
    async with run_env.session_factory() as session:
        assert len((await session.scalars(select(Work))).all()) == 1
