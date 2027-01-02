"""Fixtures for health tests: synthetic runs to judge, and runs seeded in Postgres.

Pure tests build a `RunReview` with `make_review` (no database: `session` is None) and a
`Baseline` by hand, then call `lawc.health.assess`. Database tests follow the stack
convention (plan §10): the Postgres fixtures are W3's, re-exported through
`tests/runs/conftest.py` (loaded by path, as `tests/pipeline` does), so every test gets
a private migrated `lawc_test_*` database (`fresh_database_url`, `run_env`), skipped
when Postgres is down and failing instead under `LAWC_REQUIRE_STACK=1`. Metrics go to a
`CollectorRegistry` per test, so nothing is shared between tests or xdist workers.
"""

import importlib.util
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any, cast

import pytest
from prometheus_client import CollectorRegistry
from sqlalchemy.ext.asyncio import AsyncSession

from lawc.collectors.registry import RegisteredSource
from lawc.collectors.source_config import SourceConfig
from lawc.db.models import Run, RunKind, RunStatus, RunVerdict
from lawc.health import HealthMetrics
from lawc.pipeline.batch import OverFirstBatch
from lawc.pipeline.verdicts import ChangeSummary, RunFacts, RunReview
from lawc.runs.service import RunEnvironment, ensure_source

TESTS = Path(__file__).resolve().parents[1]
# A Monday, in the toy source's schedule timezone (Europe/Amsterdam) as in UTC.
MONDAY = datetime(2026, 12, 14, 4, 30, tzinfo=UTC)
TOY_FIELDS = ("expression.title", "provisions", "provisions.text")


def _load_runs_conftest() -> ModuleType:
    path = TESTS / "runs" / "conftest.py"
    spec = importlib.util.spec_from_file_location("lawc_tests_health_run_fixtures", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_runs = _load_runs_conftest()
postgres_available = _runs.postgres_available
template_database = _runs.template_database
fresh_database_url = _runs.fresh_database_url
toy = _runs.toy
toy_api = _runs.toy_api
blobstore = _runs.blobstore
run_env = _runs.run_env


def run_stats(
    *,
    documents: int = 100,
    blank: dict[str, int] | None = None,
    outcomes: dict[str, int] | None = None,
    failures: dict[str, int] | None = None,
    schema_drift: dict[str, int] | None = None,
    route: str = "changes",
) -> dict[str, Any]:
    """`run.stats` as `run_source` writes it, for `documents` parsed documents.

    Each document has one title, one provisions list and five provisions. `blank` gives
    blank counts per required-field path (default none). `outcomes` defaults to one
    feed request plus one `ok` per document.
    """
    totals = {"expression.title": documents, "provisions": documents}
    totals["provisions.text"] = documents * 5
    blanks = blank or {}
    stats: dict[str, Any] = {
        "route": route,
        "since": "2026-12-12T04:30:00+00:00",
        "window": None,
        "fetch_outcomes": outcomes if outcomes is not None else {"ok": documents + 1},
        "withdrawn": 0,
        "duplicates": 0,
        "failures": failures or {},
        "failed_documents": [],
        "required_fields": {
            path: {"blank": blanks.get(path, 0), "total": total} for path, total in totals.items()
        },
    }
    if schema_drift:
        stats["schema_drift"] = {"undeclared": schema_drift, "declared": ["toy-1", "toy-2"]}
    return stats


MakeReview = Callable[..., RunReview]
MakeStats = Callable[..., dict[str, Any]]


@pytest.fixture
def make_stats() -> MakeStats:
    """`run_stats`: `run.stats` as `run_source` writes it."""
    return run_stats


@pytest.fixture
def monday() -> datetime:
    """A Monday morning (2026-12-14 04:30 UTC), when the toy runs are judged."""
    return MONDAY


@pytest.fixture
def make_review(toy: RegisteredSource) -> MakeReview:
    """Build a `RunReview` of a toy run without a database.

    Keyword arguments: `volume` (discovered documents, default 100), `parsed`,
    `fetched`, `failed` (default: all of `volume`, and 0 failed), `status`, `error`,
    `kind`, `stats` (default `run_stats(documents=parsed)`), `config`, `volume_min` (the
    source's floor, in place of the toy source's 0), and the change summary's `changed`
    (works changed) and `published_works`. `over_batch`: the run passes the limit of a new source.
    """

    def build(
        *,
        volume: int = 100,
        parsed: int | None = None,
        fetched: int | None = None,
        failed: int = 0,
        status: RunStatus = RunStatus.SUCCEEDED,
        error: str | None = None,
        kind: RunKind = RunKind.SCHEDULED,
        stats: dict[str, Any] | None = None,
        config: SourceConfig | None = None,
        volume_min: int | None = None,
        changed: int = 0,
        published_works: int = 1000,
        over_batch: OverFirstBatch | None = None,
    ) -> RunReview:
        parsed = volume if parsed is None else parsed
        fetched = parsed if fetched is None else fetched
        config = config or toy.config
        if volume_min is not None:
            health = config.health.model_copy(update={"volume_min": volume_min})
            config = config.model_copy(update={"health": health})
        run = RunFacts(
            id=42,
            source_id=1,
            source_key="toy_source",
            kind=kind,
            status=status,
            error=error,
            discovered_count=volume,
            fetched_count=fetched,
            parsed_count=parsed,
            failed_count=failed,
            stats=stats if stats is not None else run_stats(documents=parsed),
        )
        changes = ChangeSummary(documents=parsed, changed=changed, published_works=published_works)
        for work_id in range(1, changed + 1):
            changes.mark_changed(work_id)
        return RunReview(
            run=run,
            config=config,
            changes=changes,
            session=cast(AsyncSession, None),
            over_batch=over_batch,
        )

    return build


@pytest.fixture
def registry() -> CollectorRegistry:
    """A private Prometheus registry for one test."""
    return CollectorRegistry()


@pytest.fixture
def health_metrics(registry: CollectorRegistry) -> HealthMetrics:
    return HealthMetrics(registry)


AddRun = Callable[..., Awaitable[int]]


@pytest.fixture
def add_run(run_env: RunEnvironment, toy: RegisteredSource) -> AddRun:
    """Insert a finished run of the toy source (or `source_id`) and return its id.

    Keyword arguments: `started_at` (default MONDAY), `volume`, `verdict` (default
    publishable; None for a run not judged yet), `status`, `kind`, `stats`, `source_id`.
    `finished_at` is ten minutes after the start.
    """

    async def add(
        *,
        started_at: datetime = MONDAY,
        volume: int = 100,
        verdict: RunVerdict | None = RunVerdict.PUBLISHABLE,
        status: RunStatus = RunStatus.SUCCEEDED,
        kind: RunKind = RunKind.SCHEDULED,
        stats: dict[str, Any] | None = None,
        source_id: int | None = None,
    ) -> int:
        if source_id is None:
            source_id = await ensure_source(run_env, toy)
        async with run_env.session_factory.begin() as session:
            run = Run(
                source_id=source_id,
                kind=kind,
                status=status,
                verdict=verdict,
                verdict_reason=None if verdict is None else "seeded by the test",
                started_at=started_at,
                finished_at=started_at + timedelta(minutes=10),
                discovered_count=volume,
                fetched_count=volume,
                parsed_count=volume,
                stats=stats if stats is not None else run_stats(documents=volume),
            )
            session.add(run)
            await session.flush()
            return run.id

    return add
