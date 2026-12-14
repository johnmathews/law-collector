"""procrastinate's database schema: the version the migrations create, and its tables.

Migration `0002` runs procrastinate's own `schema.sql`, vendored next to it as
`migrations/versions/0002_procrastinate_3_12_0_schema.sql`, so a fresh database always
gets exactly the schema of `QUEUE_SCHEMA_VERSION`, whatever procrastinate is installed.
Upgrading procrastinate therefore takes a migration of its own: one that applies
procrastinate's SQL migrations between the two versions. A test fails until it exists.

procrastinate's tables are not SQLAlchemy models. `is_queue_table` lets Alembic's
autogenerate and the model-drift test leave them alone.
"""

QUEUE_SCHEMA_VERSION = "3.12.0"
QUEUE_TABLE_PREFIX = "procrastinate_"
QUEUE_TABLES = frozenset(
    {
        "procrastinate_events",
        "procrastinate_jobs",
        "procrastinate_periodic_defers",
        "procrastinate_workers",
    }
)


def is_queue_table(name: str | None) -> bool:
    """True for a table that procrastinate owns."""
    return name is not None and name.startswith(QUEUE_TABLE_PREFIX)


def include_name(name: str | None, type_: str, parent_names: object) -> bool:
    """Alembic's `include_name` hook: compare every table except procrastinate's.

    Used by `migrations/env.py` (so `alembic revision --autogenerate` never proposes
    dropping the queue) and by the model-drift test. Leaving a table out leaves out its
    indexes and constraints too.
    """
    return not (type_ == "table" and is_queue_table(name))
