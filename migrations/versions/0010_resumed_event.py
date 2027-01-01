"""A pause that a person ended, in the record of a portal (W61).

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-28

`lawc rates resume` ends a pause that a portal asked for, and writes an event of the new
kind `resumed`. Only the CHECK on `fetch_host_event.kind` changes; no row does.

Downgrade turns each `resumed` event into a note that says so, because 0009 does not know
the kind. Who, why and when stay.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CHECK = "ck_fetch_host_event_kind"
KINDS_0009 = (
    "known",
    "set",
    "trial_held",
    "trial_ended",
    "slowed",
    "paused",
    "closed",
    "opened",
    "note",
)


def _allow(kinds: Sequence[str]) -> None:
    op.drop_constraint(op.f(CHECK), "fetch_host_event", type_="check")
    allowed = ", ".join(f"'{kind}'" for kind in kinds)
    op.create_check_constraint(op.f(CHECK), "fetch_host_event", f"kind IN ({allowed})")


def upgrade() -> None:
    _allow((*KINDS_0009, "resumed"))


def downgrade() -> None:
    op.execute(
        "UPDATE fetch_host_event SET kind = 'note', why = 'a pause ended early: ' || why "
        "WHERE kind = 'resumed'"
    )
    _allow(KINDS_0009)
