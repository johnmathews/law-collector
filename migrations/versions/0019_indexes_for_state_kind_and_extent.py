"""The indexes behind the filters `state`, `kind` and `extent` of /v1/works.

Revision ID: 0019
Revises: 0018
Create Date: 2027-01-02

They are partial: a version without a mark and a provision without a kind or an extent of its own
take no room in them, and that is every row of today. Without them a value that few rows have makes
Postgres read all of `expression` or of `expression_provision`.

Nobody waits for the builds: CREATE INDEX CONCURRENTLY lets everybody read and write. It cannot run
in a transaction, so whatever `upgrade head` did before it is committed first. That has to be so for
0018 as well, whose locks shut out every reader until then.

A build does wait for others: for each transaction that was writing to its table, and for each that
began to read before it. A run that publishes is one, for as long as it publishes. It waits five
minutes for each, and then the migration ends with "canceling statement due to lock timeout" and the
version stays 0018. Nothing is lost: the next run begins again, and where `migrate` runs by itself
first (docs/operations.md §2) the API and the worker of before go on. Deploy while nothing publishes
for long.

A build that was cut off or gave up leaves an index that is not valid: writers keep it up to date,
and no query uses it. So each run first drops what is there. At the end it fails unless all three
are valid.

On 2 January 2027, on a Mac with 14.9 million rows in `expression_provision` (1.1 GB) and 497,000 in
`expression`, the whole took 3 seconds, after the tables were put out of the memory of Postgres and
of its Linux. A server's disk is slower: each build reads its table twice, at most 5.5 GB in all,
which is about a minute at 100 MB/s.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0019"
down_revision: str | None = "0018"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Name, table, columns, and the column that has to be filled.
INDEXES = (
    ("ix_expression_state", "expression", ["work_id"], "state"),
    ("ix_expression_provision_kind", "expression_provision", ["kind", "expression_id"], "kind"),
    ("ix_expression_provision_extent", "expression_provision", ["expression_id"], "extent"),
)

WAIT = "SET lock_timeout = '5min'"

ALL_VALID = f"""
DO $$
DECLARE
    bad text;
BEGIN
    SELECT string_agg(name, ', ') INTO bad
    FROM unnest(ARRAY[{", ".join(f"'{name}'" for name, *_ in INDEXES)}]) AS name
    WHERE NOT EXISTS (
        SELECT FROM pg_index WHERE indexrelid = to_regclass(name) AND indisvalid AND indisready
    );
    IF bad IS NOT NULL THEN
        RAISE EXCEPTION 'not a valid index: %. Run the migration again', bad;
    END IF;
END
$$
"""  # noqa: S608 - our own names


def _drop_all() -> None:
    for name, table, *_ in INDEXES:
        op.drop_index(name, table_name=table, if_exists=True, postgresql_concurrently=True)


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(WAIT)
        _drop_all()
        for name, table, columns, filled in INDEXES:
            op.create_index(
                name,
                table,
                columns,
                postgresql_where=sa.text(f"{filled} IS NOT NULL"),
                postgresql_concurrently=True,
            )
        op.execute(ALL_VALID)
        op.execute("RESET lock_timeout")


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(WAIT)
        _drop_all()
        op.execute("RESET lock_timeout")
