"""procrastinate's job-queue schema (3.12.0), for the scheduler and the run jobs (ADR-0003).

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-14

Upgrade runs procrastinate's own `schema.sql`, vendored beside this file as
`0002_procrastinate_3_12_0_schema.sql` so this revision always creates the same schema
whatever procrastinate version is installed. A later procrastinate needs a later
revision that applies its SQL migrations (lawc.runs.queue_schema explains, and a test
fails until it is written).

Downgrade drops every object the schema creates, in dependency order: the triggers on
its tables, every `procrastinate_*` function (one returns the jobs table's row type, and
the triggers call others), the four tables with their indexes, then the four types.
"""

from collections.abc import Sequence
from pathlib import Path

from alembic import op
from sqlalchemy.engine.interfaces import AdaptedConnection

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SCHEMA_SQL = Path(__file__).with_name("0002_procrastinate_3_12_0_schema.sql")
TABLES = (
    "procrastinate_events",
    "procrastinate_periodic_defers",
    "procrastinate_jobs",
    "procrastinate_workers",
)
TYPES = (
    "procrastinate_job_to_defer_v2",
    "procrastinate_lock_mode",
    "procrastinate_job_event_type",
    "procrastinate_job_status",
)
DROP_TRIGGERS = """
DO $$
DECLARE
    trg record;
BEGIN
    FOR trg IN
        SELECT t.tgname, c.relname FROM pg_trigger t
        JOIN pg_class c ON c.oid = t.tgrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = current_schema() AND c.relname LIKE 'procrastinate\\_%'
            AND NOT t.tgisinternal
    LOOP
        EXECUTE format('DROP TRIGGER %I ON %I', trg.tgname, trg.relname);
    END LOOP;
END
$$
"""
DROP_FUNCTIONS = """
DO $$
DECLARE
    fn regprocedure;
BEGIN
    FOR fn IN
        SELECT p.oid::regprocedure FROM pg_proc p
        JOIN pg_namespace n ON n.oid = p.pronamespace
        WHERE n.nspname = current_schema() AND p.proname LIKE 'procrastinate\\_%'
    LOOP
        EXECUTE 'DROP FUNCTION ' || fn;
    END LOOP;
END
$$
"""


def _execute_script(sql: str) -> None:
    """Run a multi-statement script as is.

    procrastinate's SQL holds several statements, `$$` bodies, `%` and `:name`-like
    text, so it goes to the driver as one plain script, not through SQLAlchemy's
    parameter handling. With `--sql`, it is written out instead.
    """
    context = op.get_context()
    if context.as_sql:
        context.impl.static_output(sql)
        return
    dbapi = op.get_bind().connection.dbapi_connection
    if isinstance(dbapi, AdaptedConnection):
        dbapi.run_async(lambda connection: connection.execute(sql))
        return
    if dbapi is None:
        msg = "migration 0002 needs a live database connection"
        raise RuntimeError(msg)
    cursor = dbapi.cursor()
    try:
        cursor.execute(sql)
    finally:
        cursor.close()


def upgrade() -> None:
    _execute_script(SCHEMA_SQL.read_text(encoding="utf-8"))


def downgrade() -> None:
    _execute_script(DROP_TRIGGERS)
    _execute_script(DROP_FUNCTIONS)
    for table in TABLES:
        op.execute(f"DROP TABLE {table}")
    for type_name in TYPES:
        op.execute(f"DROP TYPE {type_name}")
