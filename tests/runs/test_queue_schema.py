"""Migration 0002: procrastinate's schema, vendored at a pinned version, with a downgrade."""

import importlib.metadata
from collections.abc import Callable
from importlib import resources
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.pool import NullPool

from lawc.runs.queue_schema import QUEUE_SCHEMA_VERSION, QUEUE_TABLES, is_queue_table

VENDORED_SCHEMA = (
    Path(__file__).resolve().parents[2]
    / "migrations"
    / "versions"
    / "0002_procrastinate_3_12_0_schema.sql"
)


def _objects(url: str) -> dict[str, set[str]]:
    engine = create_engine(url, poolclass=NullPool)
    try:
        with engine.connect() as conn:
            return {
                "tables": set(
                    conn.scalars(
                        text(
                            "SELECT tablename FROM pg_tables WHERE schemaname = 'public' "
                            "AND tablename LIKE 'procrastinate%'"
                        )
                    )
                ),
                "functions": set(
                    conn.scalars(
                        text("SELECT proname FROM pg_proc WHERE proname LIKE 'procrastinate%'")
                    )
                ),
                "types": set(
                    conn.scalars(
                        text("SELECT typname FROM pg_type WHERE typname LIKE 'procrastinate%'")
                    )
                ),
            }
    finally:
        engine.dispose()


def test_the_installed_procrastinate_is_the_version_the_migrations_create() -> None:
    installed = importlib.metadata.version("procrastinate")
    assert installed == QUEUE_SCHEMA_VERSION, (
        f"procrastinate {installed} is installed, but the migrations create the schema of "
        f"{QUEUE_SCHEMA_VERSION}. Add a migration that applies procrastinate's SQL "
        "migrations between the two versions (procrastinate/sql/migrations/*.sql), then "
        "raise QUEUE_SCHEMA_VERSION in lawc/runs/queue_schema.py. docs/collectors.md §7."
    )


def test_the_vendored_schema_is_procrastinates_own() -> None:
    shipped = (resources.files("procrastinate.sql") / "schema.sql").read_text(encoding="utf-8")
    assert VENDORED_SCHEMA.read_text(encoding="utf-8") == shipped


def test_queue_tables_are_recognised() -> None:
    assert {"procrastinate_jobs", "procrastinate_events"} <= QUEUE_TABLES
    assert all(is_queue_table(name) for name in QUEUE_TABLES)
    assert not is_queue_table("run")
    assert not is_queue_table(None)


def test_upgrade_creates_the_queue_and_downgrade_removes_every_trace(
    empty_database_url: str, make_alembic_config: Callable[[str], Config]
) -> None:
    config = make_alembic_config(empty_database_url)
    command.upgrade(config, "0002")
    upgraded = _objects(empty_database_url)
    assert upgraded["tables"] == QUEUE_TABLES
    assert "procrastinate_fetch_job_v2" in upgraded["functions"]
    assert "procrastinate_job_status" in upgraded["types"]

    command.downgrade(config, "0001")
    assert _objects(empty_database_url) == {"tables": set(), "functions": set(), "types": set()}

    command.upgrade(config, "0002")
    assert _objects(empty_database_url) == upgraded
