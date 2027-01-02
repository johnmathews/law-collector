"""`repair_note`: who repairs an open problem, and when that goes live, for the daily email (W89).

Nothing in the code can know this, so a person or a session says it with `lawc notes add`
(`lawc.digest.notes`). docs/daily-email.md section 2.3; migration `0017`.
"""

from datetime import date, datetime

from sqlalchemy import CheckConstraint, ForeignKey, func
from sqlalchemy.orm import Mapped, mapped_column

from lawc.db.models.base import Base


class RepairNote(Base):
    """What is said of one problem. A new note about it takes the place of the old one."""

    __tablename__ = "repair_note"

    source_id: Mapped[int] = mapped_column(
        ForeignKey("source.id"), primary_key=True, autoincrement=False
    )
    # The id of a law or a document, or `daily` for the source's daily run or copy.
    about: Mapped[str] = mapped_column(primary_key=True)
    who: Mapped[str]
    what: Mapped[str]
    # When the repair goes live: a time, or a day when no hour is known. Neither when none is
    # planned.
    live_at: Mapped[datetime | None]
    live_on: Mapped[date | None]
    said_at: Mapped[datetime] = mapped_column(server_default=func.now())

    __table_args__ = (
        CheckConstraint(
            "btrim(about) <> '' AND btrim(who) <> '' AND btrim(what) <> ''", name="says_all"
        ),
        CheckConstraint("live_at IS NULL OR live_on IS NULL", name="one_go_live"),
    )
