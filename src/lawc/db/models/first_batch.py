"""`first_batch_release`: who said that the first batch of a new source is right (W8).

Until a source has its row, clients see at most `first_batch` documents of it
(`lawc.pipeline.batch`). Only `lawc batch release` writes one (`lawc.runs.batch_release`), and
nothing changes or deletes it. docs/operations.md section 2.5; migration `0016`.
"""

from datetime import datetime

from sqlalchemy import CheckConstraint, ForeignKey, func
from sqlalchemy.orm import Mapped, mapped_column

from lawc.db.models.base import Base


class FirstBatchRelease(Base):
    """One source's release: there is never a second one."""

    __tablename__ = "first_batch_release"

    source_id: Mapped[int] = mapped_column(
        ForeignKey("source.id"), primary_key=True, autoincrement=False
    )
    # The run that published the batch.
    run_id: Mapped[int] = mapped_column(ForeignKey("run.id"))
    # How many documents of the source clients saw at the time.
    works: Mapped[int]
    released_by: Mapped[str]
    why: Mapped[str]
    released_at: Mapped[datetime] = mapped_column(server_default=func.now())

    __table_args__ = (
        CheckConstraint("works > 0", name="works_positive"),
        CheckConstraint("btrim(released_by) <> '' AND btrim(why) <> ''", name="says_who_and_why"),
    )
