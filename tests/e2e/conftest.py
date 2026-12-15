"""Fixtures for the end-to-end tests: real collectors, the real health evaluator and the
real pipeline, on recorded source data and a private Postgres database.

Nothing here touches the network. The sources are the collectors' own mocks, loaded by
path from their test folders (`tests/collectors/nl_bwb/conftest.py`,
`tests/collectors/nl_op/conftest.py`): `httpx2.MockTransport`s that play back the
responses recorded from the live sources on 2026-12-14 and the golden fixtures' raw
files. This folder adds no recordings of its own.

Postgres follows the stack convention (plan §10): the fixtures are W3's, loaded by path
through `tests/runs/conftest.py`, so each test gets a private migrated database, skipped
when Postgres is down and failing instead under `LAWC_REQUIRE_STACK=1`. Nothing is
shared between tests (xdist-safe).
"""

import importlib.util
from collections.abc import AsyncIterator, Callable
from datetime import date
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx2
import pytest
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from lawc.blobstore import InMemoryBlobStore
from lawc.collectors.nl_bwb.collector import NlBwbCollector
from lawc.collectors.nl_op.collector import NlOpCollector
from lawc.collectors.registry import RegisteredSource, load_source_package
from lawc.db.session import create_session_factory
from lawc.fetch import ManualClock
from lawc.runs.service import RunEnvironment

TESTS = Path(__file__).resolve().parents[1]
COLLECTORS = TESTS.parent / "src" / "lawc" / "collectors"


def _load(path: Path, name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_runs = _load(TESTS / "runs" / "conftest.py", "lawc_tests_e2e_run_fixtures")
postgres_available = _runs.postgres_available
template_database = _runs.template_database
fresh_database_url = _runs.fresh_database_url

# The collectors' mock sources and helpers (their `Kit` classes), not their fixtures.
_BWB_KIT: Any = _load(TESTS / "collectors" / "nl_bwb" / "conftest.py", "lawc_tests_e2e_bwb").Kit
_OP_KIT: Any = _load(TESTS / "collectors" / "nl_op" / "conftest.py", "lawc_tests_e2e_op").Kit


@pytest.fixture
def bwb_kit() -> Any:
    """nl_bwb's test kit: `Api` (the mock BWB), `manifest_xml`, `sru_response`, ..."""
    return _BWB_KIT


@pytest.fixture
def op_kit() -> Any:
    """nl_op's test kit: `Api` (the mock repository), `event_file`, `published`, ..."""
    return _OP_KIT


@pytest.fixture
def nl_bwb() -> RegisteredSource:
    return load_source_package(COLLECTORS / "nl_bwb")


@pytest.fixture
def nl_op() -> RegisteredSource:
    return load_source_package(COLLECTORS / "nl_op")


@pytest.fixture
def pin_today(monkeypatch: pytest.MonkeyPatch) -> Callable[[date], None]:
    """Fix both collectors' idea of today (Amsterdam), which bounds the days they read."""

    def pin(day: date) -> None:
        monkeypatch.setattr(NlBwbCollector, "today", lambda self: day)
        monkeypatch.setattr(NlOpCollector, "today", lambda self: day)

    return pin


MakeEnvironment = Callable[[httpx2.MockTransport], RunEnvironment]


@pytest.fixture
async def make_env(fresh_database_url: str) -> AsyncIterator[MakeEnvironment]:
    """`make_env(transport)`: a run environment on this test's private database."""
    engine = create_async_engine(fresh_database_url, poolclass=NullPool)

    def make(transport: httpx2.MockTransport) -> RunEnvironment:
        return RunEnvironment(
            engine=engine,
            session_factory=create_session_factory(engine),
            blobstore=InMemoryBlobStore(),
            transport=transport,
            clock=ManualClock(),
        )

    try:
        yield make
    finally:
        await engine.dispose()
