"""Search that knows the signs of a text which shows a change in place (W87).

Revision ID: 0021
Revises: 0017
Create Date: 2027-01-02

`provision_version.marked_search` is a second search vector, only for a text with signs around
removed and new words (`lawc.marked_text`). Such texts are few, so its index holds only them.

- **The column** needs the table for an instant. It waits at most 5 seconds for that and then fails,
  so that no reader waits behind it. Run the migration again.
- **The index** is built while others read and write. It waits for every older transaction, such as
  a run that publishes, for at most 10 minutes. An index that a stopped build left is dropped first.
- **The texts of before** are filled in last. The image before this one runs on the new schema. A
  text with signs that it writes is found by `text_search`, as before.

Every step can be done twice, so a migration that stopped half-way is run again as it is.
Downgrade drops the index and the column.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0021"
down_revision: str | None = "0017"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

INDEX = "ix_provision_version_marked_search"


def _reading(column: str, left_out: str, signs: str) -> str:
    return f"regexp_replace(regexp_replace({column}, '{left_out}', '', 'g'), '{signs}', '', 'g')"


OLD = (r"\{\+.*?\+\}", r"\[-|-\]")
NEW = (r"\[-.*?-\]", r"\{\+|\+\}")
VECTOR = " || ".join(
    f"setweight(to_tsvector(v.search_config, {_reading(column, *kind)}), '{weight}')"
    for kind in (OLD, NEW)
    for column, weight in (("coalesce(v.heading, '')", "A"), ("v.text", "B"))
)


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE provision_version ADD COLUMN IF NOT EXISTS marked_search tsvector")
    with op.get_context().autocommit_block():
        op.execute("SET lock_timeout = '10min'")
        op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {INDEX}")
        op.execute(
            f"CREATE INDEX CONCURRENTLY {INDEX} ON provision_version USING gin (marked_search) "
            "WHERE marked_search IS NOT NULL"
        )
        op.execute("RESET lock_timeout")
    op.execute(
        f"""
        UPDATE provision_version v SET marked_search = {VECTOR}
        WHERE v.marked_search IS NULL
          AND concat(v.heading, v.text) ~ '\\[-|\\{{\\+'
          AND v.id IN (
              SELECT p.provision_version_id FROM expression_provision p
              JOIN expression e ON e.id = p.expression_id
              WHERE e.source_metadata ->> 'marked_changes' = 'true'
          )
        """  # noqa: S608 (constants of this file)
    )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {INDEX}")
    op.execute("ALTER TABLE provision_version DROP COLUMN IF EXISTS marked_search")
