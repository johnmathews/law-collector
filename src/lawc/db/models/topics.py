"""What each document is about: Jev's answers, the topics they give, and what still waits.

A topic is no change of a document. Nothing here writes to `work`, `expression` or `change_event`,
and no run counts it. docs/specs/270102-law-topics.md, section 5; migration `0017`.
"""

from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    ForeignKey,
    Identity,
    Index,
    SmallInteger,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from lawc.db.models.base import Base, text_enum


class AskedFor(StrEnum):
    """What a question was paid for: each has its own cap."""

    JOB = "job"  # new and changed documents, in the worker
    FILL = "fill"  # `lawc topics fill`


class TopicAnswer(Base):
    """One answer of the model about one text of one work. Kept for good: it was paid for."""

    __tablename__ = "topic_answer"

    id: Mapped[int] = mapped_column(Identity(always=True), primary_key=True)
    work_id: Mapped[int] = mapped_column(ForeignKey("work.id"))
    model: Mapped[str]
    # `lawc.topics.jev.QUESTIONS_VERSION`: the questions, the model and the length of the text.
    questions_version: Mapped[str]
    # Of the title and the opening text that were sent.
    sent_sha256: Mapped[str]
    language: Mapped[str]
    # The probabilities by topic id. One that is left out is 0.
    yes: Mapped[dict[str, Any]]
    choices: Mapped[dict[str, Any]]
    # NULL: none of the topics.
    choice: Mapped[str | None]
    input_tokens: Mapped[int]
    asked_for: Mapped[AskedFor] = mapped_column(text_enum(AskedFor, "asked_for"))
    asked_at: Mapped[datetime] = mapped_column(server_default=func.now())
    # Whether the work's topics come from this answer: at most one of each work.
    current: Mapped[bool] = mapped_column(server_default=text("false"))

    __table_args__ = (
        UniqueConstraint("work_id", "questions_version", "sent_sha256"),
        Index("uq_topic_answer_current", "work_id", unique=True, postgresql_where=text("current")),
        Index(None, "asked_for", "asked_at"),
        CheckConstraint("input_tokens >= 0", name="input_tokens_not_negative"),
    )


class TopicLostTokens(Base):
    """Tokens that may have been paid for without a usable answer. The caps count them."""

    __tablename__ = "topic_lost_tokens"

    id: Mapped[int] = mapped_column(Identity(always=True), primary_key=True)
    asked_for: Mapped[AskedFor] = mapped_column(text_enum(AskedFor, "asked_for"))
    questions_version: Mapped[str]
    input_tokens: Mapped[int]
    asked_at: Mapped[datetime] = mapped_column(server_default=func.now())

    __table_args__ = (CheckConstraint("input_tokens > 0", name="input_tokens_positive"),)


class WorkTopic(Base):
    """A topic of a work, from `since` until `until` (NULL: now)."""

    __tablename__ = "work_topic"

    id: Mapped[int] = mapped_column(Identity(always=True), primary_key=True)
    work_id: Mapped[int] = mapped_column(ForeignKey("work.id"))
    topic: Mapped[str]
    # 1 is the main topic.
    position: Mapped[int] = mapped_column(SmallInteger)
    answer_id: Mapped[int] = mapped_column(ForeignKey("topic_answer.id"))
    since: Mapped[datetime] = mapped_column(server_default=func.now())
    until: Mapped[datetime | None]

    __table_args__ = (
        Index(
            "uq_work_topic_now",
            "work_id",
            "topic",
            unique=True,
            postgresql_where=text("until IS NULL"),
        ),
        Index(
            "ix_work_topic_topic_now", "topic", "work_id", postgresql_where=text("until IS NULL")
        ),
        CheckConstraint("position BETWEEN 1 AND 3", name="position_in_range"),
    )


class TopicTodo(Base):
    """A work that the job still has to look at, because it is new or its text changed."""

    __tablename__ = "topic_todo"

    work_id: Mapped[int] = mapped_column(
        ForeignKey("work.id"), primary_key=True, autoincrement=False
    )
    added_at: Mapped[datetime] = mapped_column(server_default=func.now())
    not_before: Mapped[datetime] = mapped_column(server_default=func.now())
    tries: Mapped[int] = mapped_column(server_default="0")
    last_error: Mapped[str | None]

    __table_args__ = (Index(None, "not_before"),)


class TopicCursor(Base):
    """How far the job is. One row, made when the job first runs."""

    __tablename__ = "topic_cursor"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    # The last change event that it has read.
    last_event_id: Mapped[int]
    # Why the service gave nothing to several documents in a row (`busy` or `stopped`), how many
    # passes ended so, and when the job asks again. NULL and 0 when the last answer came.
    trouble: Mapped[str | None]
    trouble_times: Mapped[int] = mapped_column(SmallInteger, server_default="0")
    ask_after: Mapped[datetime | None]
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now())

    __table_args__ = (CheckConstraint("id = 1", name="one_row"),)
