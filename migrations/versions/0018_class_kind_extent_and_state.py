"""What a text is, where it applies, when the source changed it, and the source's marks (W10).

Revision ID: 0018
Revises: 0016
Create Date: 2027-01-02

`expression` gets where the version applies, the source's own date of last change, the source's
mark (`no_longer_current`) with its date, and the official page. `expression_provision` gets the
same for one provision, and its kind (rule, guidance). `watch` can choose a class, and
`change_event` takes the sixth kind, `state_changed`. The class of a document is not stored
(`lawc.collectors.classes`).

Nothing is filled: each column may be empty, and is for every row that exists. So no table is
read or written here, whatever its size. That is also why the checks are NOT VALID and stay so:
they hold for each new row, every old row passes them (an empty value, or one of the five old
kinds), and validating them would read `expression_provision` from end to end, 15 million rows on
the home server, while nobody can use it.

The locks are short, but they shut out every reader, and one that waits holds up each request
behind it. So all four are taken together, and again after a pause when somebody reads or writes
for longer. Each is waited for an eighth of a second, so a try holds up a request for half a second
at most. That is less than Postgres waits before it looks for a deadlock, so it is the migration
that gives way and never a request.

An autovacuum holds a lock too, and for hours on a large table. Postgres ends it for a session that
waits, but only after `deadlock_timeout`: a second by default, which no try here lasts. So it is
50 ms in this transaction. Only a superuser may set it. Another role goes on without it and says so
in the output: it gets the locks once no autovacuum has one of the tables.

After two to three minutes it gives up with an error, and
nothing has changed.

The image before this one runs on the new schema. Downgrade drops the columns and what is in them.
`change_event` keeps its `state_changed` rows, as its rows are never deleted: an older image cannot
read them, so go back only while there is none.
"""

import logging
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op
from sqlalchemy.dialects import postgresql

revision: str = "0018"
down_revision: str | None = "0016"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

log = logging.getLogger("alembic.runtime.migration")

OLD_KINDS = ("added", "modified", "removed", "renumbered", "withdrawn")
CHECKS = {
    ("expression", "state"): ("no_longer_current",),
    ("expression_provision", "kind"): ("rule", "guidance", "evidential_provision", "other"),
    ("expression_provision", "state"): ("not_in_force",),
    ("watch", "work_class"): ("legislation", "regulator_rules", "guidance", "publication"),
}

TAKE_THE_LOCKS = """
DO $$
BEGIN
    BEGIN
        SET LOCAL deadlock_timeout = '50ms';  -- an autovacuum gives way after this wait
    EXCEPTION WHEN insufficient_privilege THEN
        NULL;  -- _take_the_locks says so
    END;
    SET LOCAL lock_timeout = '125ms';  -- for each of the four tables
    FOR attempt IN 1..120 LOOP
        BEGIN
            LOCK TABLE expression, expression_provision, watch, change_event
                IN ACCESS EXCLUSIVE MODE;
            SET LOCAL lock_timeout = DEFAULT;
            RETURN;
        EXCEPTION WHEN lock_not_available OR deadlock_detected THEN
            PERFORM pg_sleep(1);
        END;
    END LOOP;
    RAISE EXCEPTION 'another session uses the tables for too long; nothing changed, try again';
END
$$
"""


def _take_the_locks() -> None:
    op.execute(TAKE_THE_LOCKS)
    if not context.is_offline_mode():
        waits = op.get_bind().scalar(sa.text("SHOW deadlock_timeout"))
        if waits != "50ms":
            log.info("no right to set deadlock_timeout (%s): an autovacuum is not ended", waits)


def _check(table: str, column: str, values: Sequence[str]) -> None:
    allowed = ", ".join(f"'{value}'" for value in values)
    op.execute(
        f"ALTER TABLE {table} ADD CONSTRAINT ck_{table}_{column} "
        f"CHECK ({column} IN ({allowed})) NOT VALID"
    )


def upgrade() -> None:
    _take_the_locks()
    op.add_column("expression", sa.Column("extent", postgresql.ARRAY(sa.Text())))
    op.add_column("expression", sa.Column("source_changed_on", sa.Date()))
    op.add_column("expression", sa.Column("state", sa.String(32)))
    op.add_column("expression", sa.Column("state_since", sa.Date()))
    op.add_column("expression", sa.Column("page_url", sa.Text()))
    op.add_column("expression_provision", sa.Column("kind", sa.String(32)))
    op.add_column("expression_provision", sa.Column("extent", postgresql.ARRAY(sa.Text())))
    op.add_column("expression_provision", sa.Column("source_changed_on", sa.Date()))
    op.add_column("expression_provision", sa.Column("state", sa.String(32)))
    op.add_column("watch", sa.Column("work_class", sa.String(32)))
    for (table, column), values in CHECKS.items():
        _check(table, column, values)
    op.execute(
        "ALTER TABLE expression ADD CONSTRAINT ck_expression_state_since_a_state "
        "CHECK (state_since IS NULL OR state IS NOT NULL) NOT VALID"
    )
    op.execute("ALTER TABLE change_event DROP CONSTRAINT ck_change_event_kind")
    _check("change_event", "kind", (*OLD_KINDS, "state_changed"))


def downgrade() -> None:
    _take_the_locks()
    op.execute("ALTER TABLE change_event DROP CONSTRAINT ck_change_event_kind")
    _check("change_event", "kind", OLD_KINDS)
    op.drop_column("watch", "work_class")
    for column in ("state", "source_changed_on", "extent", "kind"):
        op.drop_column("expression_provision", column)
    for column in ("page_url", "state_since", "state", "source_changed_on", "extent"):
        op.drop_column("expression", column)
