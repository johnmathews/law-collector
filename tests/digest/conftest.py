"""Fixtures of the daily email's tests: W3's Postgres fixtures, and a Grafana that is scripted.

No test touches the network: Grafana and the mail service are an `httpx2.MockTransport`.
"""

import importlib.util
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from lawc.collectors.registry import RegisteredSource, load_source_package

if TYPE_CHECKING:
    from tests.digest.digest_helpers import HOST, Grafana
else:  # pytest puts this folder on the path, not the repository
    from digest_helpers import HOST, Grafana

TESTS = Path(__file__).resolve().parents[1]


def _load_db_conftest() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "lawc_tests_db_fixtures", TESTS / "db" / "conftest.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_db = _load_db_conftest()
postgres_available = _db.postgres_available
template_database = _db.template_database
fresh_database_url = _db.fresh_database_url
make_alembic_config = _db.make_alembic_config


@pytest.fixture
async def sessions(fresh_database_url: str) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(fresh_database_url, poolclass=NullPool)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
def source() -> RegisteredSource:
    """The toy source as `daily`, collected at 06:30 in Amsterdam."""
    toy = load_source_package(TESTS / "collectors" / "toy_source")
    schedule = toy.config.schedule.model_copy(
        update={"cron": "30 6 * * *", "timezone": "Europe/Amsterdam"}
    )
    hosts = {HOST: next(iter(toy.config.hosts.values()))}
    config = toy.config.model_copy(
        update={"key": "daily", "enabled": True, "schedule": schedule, "hosts": hosts}
    )
    return replace(toy, key="daily", config=config)


@pytest.fixture
def grafana() -> Grafana:
    return Grafana()
