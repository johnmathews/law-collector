"""A restarted worker shows each enabled source's latest stored verdict (W42).

The quarantine, held and blocked alerts read `lawc_health_run_verdict`, a gauge that lives
in the worker process. Every merge rolls the worker, so without a restore a firing alert's
series vanishes, and Grafana (noData OK) resolves it until the source is judged again.
`restore_verdicts` sets the gauge from the latest run with a stored verdict, of any kind,
by run id (docs/health.md §7.1).
"""

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from prometheus_client import CollectorRegistry

from lawc.db.models import RunStatus, RunVerdict
from lawc.health import HealthMetrics, restore_verdicts
from lawc.pipeline import PublishOutcome
from lawc.pipeline.verdicts import ChangeSummary
from lawc.runs.service import RunEnvironment

if TYPE_CHECKING:
    from tests.health.conftest import AddRun

VERDICT = "lawc_health_run_verdict"
MONDAY = datetime(2026, 12, 14, 4, 30, tzinfo=UTC)
DAY = timedelta(days=1)


def shown(registry: CollectorRegistry, source: str = "toy_source") -> dict[str, float | None]:
    """The verdict gauge's value per verdict for `source` (None: no series)."""
    return {
        verdict.value: registry.get_sample_value(
            VERDICT, {"source": source, "verdict": verdict.value}
        )
        for verdict in RunVerdict
    }


def only(verdict: RunVerdict) -> dict[str, float | None]:
    return {name.value: 1.0 if name is verdict else 0.0 for name in RunVerdict}


async def test_the_latest_quarantined_run_is_shown_after_a_restart(
    run_env: RunEnvironment, add_run: "AddRun"
) -> None:
    registry = CollectorRegistry()
    await add_run(started_at=MONDAY - DAY)  # an older publishable run: not the latest
    latest = await add_run(started_at=MONDAY, verdict=RunVerdict.QUARANTINED)
    restored = await restore_verdicts(
        run_env.session_factory, ["toy_source", "never_ran"], HealthMetrics(registry)
    )
    assert restored == {"toy_source": (latest, RunVerdict.QUARANTINED)}
    assert shown(registry) == only(RunVerdict.QUARANTINED)
    # A source with no judged run gets no series, so no rule fires or resolves for it.
    assert shown(registry, "never_ran") == dict.fromkeys(shown(registry, "never_ran"))


async def test_a_failed_run_counts_as_judged(run_env: RunEnvironment, add_run: "AddRun") -> None:
    # A run that failed is stored quarantined (it did not complete): it keeps alerting.
    registry = CollectorRegistry()
    await add_run(started_at=MONDAY - DAY)
    await add_run(started_at=MONDAY, status=RunStatus.FAILED, verdict=RunVerdict.QUARANTINED)
    await restore_verdicts(run_env.session_factory, ["toy_source"], HealthMetrics(registry))
    assert shown(registry) == only(RunVerdict.QUARANTINED)


async def test_a_run_not_judged_yet_is_skipped(run_env: RunEnvironment, add_run: "AddRun") -> None:
    # The newest run has finished but is not published yet (no verdict stored, as a
    # stopped backfill before the dead-publish sweep): the gauge shows the one before it.
    registry = CollectorRegistry()
    await add_run(started_at=MONDAY - DAY, verdict=RunVerdict.HELD)
    await add_run(started_at=MONDAY, verdict=None)
    await restore_verdicts(run_env.session_factory, ["toy_source"], HealthMetrics(registry))
    assert shown(registry) == only(RunVerdict.HELD)


async def test_the_latest_run_is_chosen_by_id_not_by_start(
    run_env: RunEnvironment, add_run: "AddRun"
) -> None:
    # Runs of one source are serialised by its lock, so the higher id is normally judged
    # later. The dead-publish recovery is the exception (a retried run can be judged
    # before the dead, older run is republished): the newer run still wins, by design.
    registry = CollectorRegistry()
    await add_run(started_at=MONDAY, verdict=RunVerdict.BLOCKED)
    await add_run(started_at=MONDAY - DAY, verdict=RunVerdict.PUBLISHABLE)
    await restore_verdicts(run_env.session_factory, ["toy_source"], HealthMetrics(registry))
    assert shown(registry) == only(RunVerdict.PUBLISHABLE)


async def test_releasing_a_restored_held_run_shows_publishable(
    run_env: RunEnvironment, add_run: "AddRun"
) -> None:
    # record_release flips the gauge only if it shows that run, so the restore records
    # which run it shows.
    registry = CollectorRegistry()
    metrics = HealthMetrics(registry)
    held = await add_run(started_at=MONDAY, verdict=RunVerdict.HELD)
    await restore_verdicts(run_env.session_factory, ["toy_source"], metrics)
    metrics.record_release(
        PublishOutcome(
            run_id=held,
            source_key="toy_source",
            verdict=RunVerdict.PUBLISHABLE,
            reason="released",
            published=True,
            changes=ChangeSummary(),
            events=0,
        ),
        finished_at=MONDAY + timedelta(minutes=10),
    )
    assert shown(registry) == only(RunVerdict.PUBLISHABLE)


def test_an_older_reading_does_not_replace_a_newer_run() -> None:
    """The worker rereads the database while it judges runs: a reading that began before a
    run was stored arrives after it."""
    registry = CollectorRegistry()
    metrics = HealthMetrics(registry)
    metrics.set_verdicts({"toy_source": (8, RunVerdict.HELD)})
    metrics.set_verdicts({"toy_source": (7, RunVerdict.PUBLISHABLE)})
    assert shown(registry) == only(RunVerdict.HELD)
    metrics.set_verdicts({"toy_source": (8, RunVerdict.PUBLISHABLE)})  # released since
    assert shown(registry) == only(RunVerdict.PUBLISHABLE)


def test_a_dead_older_run_that_is_judged_late_does_not_replace_a_newer_one() -> None:
    """Else its alert fires, and resolves at the next reading, for nothing."""
    registry = CollectorRegistry()
    metrics = HealthMetrics(registry)
    metrics.set_verdicts({"toy": (8, RunVerdict.PUBLISHABLE)})
    late = PublishOutcome(
        run_id=7,
        source_key="toy",
        verdict=RunVerdict.QUARANTINED,
        reason="its publish died 3 times",
        published=False,
        changes=ChangeSummary(),
        events=0,
    )
    metrics.record_outcome(late, judged_at=MONDAY, finished_at=MONDAY, failed_closed="apply")

    def shown(verdict: RunVerdict) -> float | None:
        labels = {"source": "toy", "verdict": verdict.value}
        return registry.get_sample_value("lawc_health_run_verdict", labels)

    assert shown(RunVerdict.PUBLISHABLE) == 1
    assert shown(RunVerdict.QUARANTINED) == 0
    counted = {"source": "toy", "check": "apply"}
    assert registry.get_sample_value("lawc_health_quarantines_total", counted) == 1


def test_an_older_reading_does_not_move_the_last_good_run_back() -> None:
    registry = CollectorRegistry()
    metrics = HealthMetrics(registry)
    metrics.set_last_good({"toy_source": MONDAY})
    metrics.set_last_good({"toy_source": MONDAY - DAY})
    last_good = "lawc_health_last_good_run_timestamp_seconds"
    assert registry.get_sample_value(last_good, {"source": "toy_source"}) == MONDAY.timestamp()
