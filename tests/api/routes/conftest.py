"""Fixtures for the read endpoints' tests (W14): the app on a database seeded through the
real pipeline.

Postgres follows the stack convention (plan §10): the database fixtures are W3's,
inherited from `tests/api/conftest.py`, so every test gets its own migrated
`lawc_test_*` database (`fresh_database_url`), skipped when Postgres is down and failing
instead under `LAWC_REQUIRE_STACK=1`. Nothing is shared between tests, so they run under
pytest-xdist in any order.

Data reaches the database the way production data does: parsed by a collector, staged
and published by the pipeline (`lawc.pipeline.publish_run`), with a fixed `publishable`
verdict standing in for the health evaluator. `Seeder.golden` publishes a source's
golden fixtures (real BWB and gazette documents); `Seeder.toy` publishes small
synthetic toy documents where a test needs a case the fixtures lack (a renumbering, a
Dutch rental-agreement text, a withdrawal). The pipeline harness comes from
`tests/pipeline/conftest.py`, loaded by path as the other test packages do.

`client` is the app with a registry of `nl_bwb`, `nl_op` and the toy source, the test's
engine and the frozen clock; `headers` carries a fresh key with a large quota.

`rulebook` turns the toy source into a regulator's: it declares kinds of provisions and parts of
the country, and has a type of each class. `Seeder.mark` writes what such a reader gives.
"""

import importlib.util
import tomllib
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from lawc.api.app import create_app
from lawc.blobstore import InMemoryBlobStore
from lawc.collectors.base import DocRef
from lawc.collectors.registry import RegisteredSource, Registry, load_source_package
from lawc.collectors.source_config import SourceConfig
from lawc.config import Settings
from lawc.db.models import (
    ChangeEvent,
    ChangeKind,
    Expression,
    ExpressionProvision,
    Provision,
    Work,
)
from lawc.pipeline import PublishOutcome
from lawc.runs.replay import fixtures_of
from lawc.runs.service import RunEnvironment

if TYPE_CHECKING:
    from tests.api.conftest import FrozenClock, IssueKey

TESTS = Path(__file__).resolve().parents[2]
COLLECTORS = Path(__file__).resolve().parents[3] / "src" / "lawc" / "collectors"


def _load(relative: str, name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, TESTS / relative)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_pipeline = _load("pipeline/conftest.py", "lawc_tests_routes_pipeline_fixtures")
# Classes and helpers only: none of these is a fixture, so nothing registers twice.
PipelineHarness = _pipeline.PipelineHarness
FixedVerdict = _pipeline.FixedVerdict
make_toy_body = _pipeline.make_toy_body
STAGED = _pipeline.STAGED

# A key quota no test reaches, so paging loops never hit a 429.
LARGE_QUOTA = 1_000_000


def load_sources() -> dict[str, RegisteredSource]:
    """The real NL sources and the toy source, by key."""
    sources = [
        load_source_package(COLLECTORS / "nl_bwb"),
        load_source_package(COLLECTORS / "nl_op"),
        load_source_package(TESTS / "collectors" / "toy_source"),
    ]
    return {source.key: source for source in sources}


@dataclass
class Seeder:
    """Publishes documents through the real pipeline, one run per call."""

    env: RunEnvironment
    sources: dict[str, RegisteredSource]
    harnesses: dict[str, Any] = field(default_factory=dict)

    def harness(self, key: str) -> Any:
        if key not in self.harnesses:
            self.harnesses[key] = PipelineHarness(env=self.env, source=self.sources[key])
        return self.harnesses[key]

    async def golden(self, key: str, *cases: str) -> PublishOutcome:
        """Publish golden fixtures of source `key`, parsed by its collector, in one run."""
        source = self.sources[key]
        fixtures = {fixture.name: fixture for fixture in fixtures_of(source)}
        collector = source.create()
        items = []
        for case in cases:
            raw = fixtures[case].raw_snapshot()
            items.append((raw, collector.parse(raw)))
        outcome: PublishOutcome = await self.harness(key).publish_items(*items)
        assert outcome.published, outcome.reason
        return outcome

    async def toy(
        self, *documents: dict[str, Any] | DocRef, retrieved_at: datetime | None = None
    ) -> PublishOutcome:
        """Publish toy documents (keyword arguments of `make_toy_body`, with `native_id`)
        and withdrawals (`withdrawal(...)`) in one run."""
        harness = self.harness("toy_source")
        items: list[Any] = []
        for document in documents:
            if isinstance(document, DocRef):
                items.append(document)
                continue
            fields = dict(document)
            native_id = fields.pop("native_id")
            if retrieved_at is not None:
                fields.setdefault("retrieved_at", retrieved_at)
            items.append(harness.document(native_id, **fields))
        outcome: PublishOutcome = await harness.publish_items(*items)
        assert outcome.published, outcome.reason
        return outcome

    @staticmethod
    def withdrawal(native_id: str, **fields: Any) -> DocRef:
        withdrawal: DocRef = PipelineHarness.withdrawal(native_id, **fields)
        return withdrawal

    async def work_id(self, native_id: str) -> int:
        async with self.env.session_factory() as session:
            work_id = await session.scalar(select(Work.id).where(Work.native_id == native_id))
        assert work_id is not None, native_id
        return int(work_id)

    async def expression_id(self, native_id: str) -> int:
        async with self.env.session_factory() as session:
            found = await session.scalar(
                select(Expression.id).where(Expression.native_id == native_id)
            )
        assert found is not None, native_id
        return int(found)

    async def mark(
        self,
        version: str,
        *,
        provisions: Mapping[str, Mapping[str, Any]] | None = None,
        **columns: Any,
    ) -> None:
        """Set columns of the version with this native id, and of its provisions by path."""
        expression_id = await self.expression_id(version)
        async with self.env.session_factory.begin() as session:
            if columns:
                await session.execute(
                    update(Expression).where(Expression.id == expression_id).values(**columns)
                )
            for path, values in (provisions or {}).items():
                found = await session.execute(
                    update(ExpressionProvision)
                    .where(
                        ExpressionProvision.expression_id == expression_id,
                        ExpressionProvision.provision_id == Provision.id,
                        Provision.path == path,
                    )
                    .values(**values)
                    .returning(ExpressionProvision.provision_id)
                )
                assert found.all(), path

    async def event(self, kind: ChangeKind, work: str, version: str, **details: Any) -> int:
        """Publish an event about a version, as the pipeline writes it, and return its id."""
        of_version = await self.expression_id(version)
        values = {
            "kind": kind,
            "work_id": await self.work_id(work),
            "expression_id": of_version,
            "previous_expression_id": of_version if kind is ChangeKind.STATE_CHANGED else None,
            "details": {"scope": "expression", "expression_native_id": version, **details},
        }
        async with self.env.session_factory.begin() as session:
            made = await session.execute(
                insert(ChangeEvent).values(**values).returning(ChangeEvent.id)
            )
            return int(made.scalar_one())


NORTH, SOUTH = "XX-N", "XX-S"
RULEBOOK: dict[str, Any] = {
    "classes": {
        "act": "legislation",
        "chapter": "regulator_rules",
        "manual": "guidance",
        "gazette_publication": "publication",
    },
    "extents": {SOUTH: "The south", NORTH: "The north"},
    "provision_kinds": ["rule", "guidance"],
}


@pytest.fixture
def rulebook(sources: dict[str, RegisteredSource]) -> RegisteredSource:
    """The toy source as a regulator's, in the registry of this test."""
    toy = sources["toy_source"]
    data = tomllib.loads((toy.path / "source.toml").read_text("utf-8"))
    data["about"]["types"] = {name: name for name in RULEBOOK["classes"]}
    sources["toy_source"] = replace(toy, config=SourceConfig.model_validate(data | RULEBOOK))
    return sources["toy_source"]


@pytest.fixture
def sources() -> dict[str, RegisteredSource]:
    return load_sources()


@pytest.fixture
def run_env(api_engine: AsyncEngine, sessions: async_sessionmaker[AsyncSession]) -> RunEnvironment:
    """A run environment on the test's database (the same engine the app uses)."""
    return RunEnvironment(
        engine=api_engine, session_factory=sessions, blobstore=InMemoryBlobStore()
    )


@pytest.fixture
def seed(run_env: RunEnvironment, sources: dict[str, RegisteredSource]) -> Seeder:
    return Seeder(env=run_env, sources=sources)


@pytest.fixture
def make_app(
    fresh_database_url: str,
    api_engine: AsyncEngine,
    sources: dict[str, RegisteredSource],
    clock: "FrozenClock",
) -> Callable[..., FastAPI]:
    """`make_app(**setting_overrides)`: the API on the test's database and clock, with the
    NL sources and the toy source registered."""

    def make(**overrides: Any) -> FastAPI:
        settings = Settings(_env_file=None, database_url=fresh_database_url, **overrides)
        return create_app(
            settings, engine=api_engine, registry=Registry(sources.values()), clock=clock
        )

    return make


@pytest.fixture
def client(make_app: Callable[..., FastAPI]) -> Iterator[TestClient]:
    """The app (overrides tests/api's `client`, whose registry holds only the toy)."""
    yield TestClient(make_app())


@pytest.fixture
async def headers(issue_key: "IssueKey") -> dict[str, str]:
    issued = await issue_key(daily_quota=LARGE_QUOTA)
    return {"Authorization": f"Bearer {issued.key}"}


def problem_of(response: Any, status: int, slug: str) -> dict[str, Any]:
    """The problem body of `response`, after checking its status, media type and type."""
    assert response.status_code == status, response.text
    assert response.headers["content-type"] == "application/problem+json"
    body: dict[str, Any] = response.json()
    assert body["type"] == f"/problems/{slug}", body
    assert body["status"] == status
    assert body["detail"]
    return body


ExpectProblem = Callable[[Any, int, str], dict[str, Any]]


@pytest.fixture
def expect_problem() -> ExpectProblem:
    """`expect_problem(response, status, slug)`: the problem body, checked."""
    return problem_of
