"""How much slower a portal is asked after it told us to wait (W5).

Revision ID: 0015
Revises: 0014
Create Date: 2027-01-01

`fetch_host.slow_percent` is the part of the rate that counts until `slow_until`. NULL is half,
as before this revision, so no row changes, and the image before this one runs on the new schema:
it asks a slowed portal at half its rate.

Downgrade drops the column. A portal that is slow then goes on at half its rate.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0015"
down_revision: str | None = "0014"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CHECK = "ck_fetch_host_slow_percent_in_range"


def upgrade() -> None:
    op.add_column("fetch_host", sa.Column("slow_percent", sa.SmallInteger(), nullable=True))
    op.create_check_constraint(op.f(CHECK), "fetch_host", "slow_percent BETWEEN 1 AND 99")


def downgrade() -> None:
    op.drop_constraint(op.f(CHECK), "fetch_host", type_="check")
    op.drop_column("fetch_host", "slow_percent")
