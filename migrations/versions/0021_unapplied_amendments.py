"""Amendments that a source knows of and has not put in a law's text yet (W11).

Revision ID: 0021
Revises: 0019
Create Date: 2027-01-02

`unapplied_effect` is there since 0001, and nothing ever wrote to it. Now publishing does
(`lawc.pipeline.effects`). So it gets what a stored list needs: the language, the source's own id of
each amendment and the run that wrote it, with a unique key on law, language and id. And what a
client asks for: a link to the amending act, its provisions, and every day on which the amendment
starts to hold. `effect_list` says of which file a law's list is, also when the list is empty.

Language, id and run may not be null, and nobody could say what they are for a row from before. So
the upgrade stops when there is one.

`ix_unapplied_effect_newest` has the order in which the API gives the amendments, and every column
that their number depends on. With it, a page of 100 laws with 1,500 amendments each takes 19 ms,
and without it 77, both after a vacuum.

Every answer about a law reads `unapplied_effect`, and the foreign keys keep every writer from
`run`, `raw_snapshot` and `work`. So the locks are taken together, and again after a pause when
somebody uses the tables for longer, as in 0018. Each is waited for an eighth of a second, so a try
holds up a reader for that long at most, and a writer for half a second. The downgrade shuts out
readers of all five tables.

An autovacuum holds a lock too, and for hours on a large table. Postgres ends it for a session that
waits, but only after `deadlock_timeout`: a second by default, which no try here lasts. So it is
50 ms in this transaction. Only a superuser may set it. Another role goes on without it and says so
in the output: it gets the locks once no autovacuum has one of the tables.

After two to three minutes it gives up with an error, and nothing has changed.

The image before this one runs on the new schema. Downgrade deletes the lists: the old columns
cannot say of which language a row is, and the upgrade would stop at it. On this revision again, a
law gets its list with the next file of it, or from the stored one with `lawc reparse
--expressions`.
"""

import logging
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op
from sqlalchemy.dialects import postgresql

revision: str = "0021"
down_revision: str | None = "0019"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

log = logging.getLogger("alembic.runtime.migration")

KEY = ["work_id", "language"]
NEW_COLUMNS = (
    "run_id",
    "date_to_come",
    "dates",
    "affecting_provisions",
    "affecting_url",
    "source_ref",
    "language",
)

TAKE_THE_LOCKS = """
DO $$
BEGIN
    BEGIN
        SET LOCAL deadlock_timeout = '50ms';  -- an autovacuum gives way after this wait
    EXCEPTION WHEN insufficient_privilege THEN
        NULL;  -- _take_the_locks says so
    END;
    SET LOCAL lock_timeout = '125ms';  -- for each of the tables
    FOR attempt IN 1..120 LOOP
        BEGIN
            {locks}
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

MUST_BE_EMPTY = """
DO $$
BEGIN
    IF EXISTS (SELECT FROM unapplied_effect) THEN
        RAISE EXCEPTION 'unapplied_effect has rows, and nobody can say of which language and which '
            'file they are; nothing changed, delete them and try again';
    END IF;
END
$$
"""


def _take_the_locks(locks: str) -> None:
    op.execute(TAKE_THE_LOCKS.format(locks=locks))
    if not context.is_offline_mode():
        waits = op.get_bind().scalar(sa.text("SHOW deadlock_timeout"))
        if waits != "50ms":
            log.info("no right to set deadlock_timeout (%s): an autovacuum is not ended", waits)


def upgrade() -> None:
    _take_the_locks(
        "LOCK TABLE run, raw_snapshot, work IN SHARE ROW EXCLUSIVE MODE; "
        "LOCK TABLE unapplied_effect IN ACCESS EXCLUSIVE MODE;"
    )
    op.execute(MUST_BE_EMPTY)
    table = "unapplied_effect"
    op.add_column(table, sa.Column("language", sa.Text(), nullable=False))
    op.add_column(table, sa.Column("source_ref", sa.Text(), nullable=False))
    op.add_column(table, sa.Column("affecting_url", sa.Text()))
    op.add_column(table, sa.Column("affecting_provisions", sa.Text()))
    op.add_column(
        table,
        sa.Column(
            "dates", postgresql.JSONB(), server_default=sa.text("'[]'::jsonb"), nullable=False
        ),
    )
    op.add_column(
        table,
        sa.Column("date_to_come", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )
    op.add_column(table, sa.Column("run_id", sa.BigInteger(), nullable=False))
    op.create_foreign_key(op.f("fk_unapplied_effect_run_id"), table, "run", ["run_id"], ["id"])
    op.create_unique_constraint(
        op.f("uq_unapplied_effect_work_id_language_source_ref"), table, [*KEY, "source_ref"]
    )
    op.create_index(
        "ix_unapplied_effect_newest",
        table,
        [
            *KEY,
            sa.text("observed_at DESC"),
            sa.text("in_force_on DESC NULLS LAST"),
            sa.text("id DESC"),
        ],
        postgresql_include=["expression_id"],
    )
    op.drop_index(op.f("ix_unapplied_effect_work_id"), table_name=table)

    op.create_table(
        "effect_list",
        sa.Column("work_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("language", sa.Text(), nullable=False),
        sa.Column("raw_sha256", sa.Text(), nullable=False),
        sa.Column("retrieved_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("run_id", sa.BigInteger(), nullable=False),
        sa.ForeignKeyConstraint(["work_id"], ["work.id"], name=op.f("fk_effect_list_work_id")),
        sa.ForeignKeyConstraint(
            ["raw_sha256"], ["raw_snapshot.sha256"], name=op.f("fk_effect_list_raw_sha256")
        ),
        sa.ForeignKeyConstraint(["run_id"], ["run.id"], name=op.f("fk_effect_list_run_id")),
        sa.PrimaryKeyConstraint(*KEY, name=op.f("pk_effect_list")),
    )


def downgrade() -> None:
    _take_the_locks(
        "LOCK TABLE run, raw_snapshot, work, effect_list, unapplied_effect "
        "IN ACCESS EXCLUSIVE MODE;"
    )
    op.drop_table("effect_list")
    op.execute("DELETE FROM unapplied_effect")
    op.create_index(op.f("ix_unapplied_effect_work_id"), "unapplied_effect", ["work_id"])
    for column in NEW_COLUMNS:
        op.drop_column("unapplied_effect", column)
