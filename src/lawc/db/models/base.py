"""The declarative base every model shares, with the constraint naming convention.

Constraint and index names come from `NAMING_CONVENTION`, so Alembic autogenerate gives
the same name every time and a migration can drop a constraint by name. A composite key
whose generated name would pass Postgres's 63-character limit is named by hand.
"""

from datetime import date, datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import BigInteger, Date, DateTime, Enum, MetaData, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncAttrs
from sqlalchemy.orm import DeclarativeBase

NAMING_CONVENTION: dict[str, str] = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_N_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(AsyncAttrs, DeclarativeBase):
    """Base class of every lawc table. Later units add models in `lawc/db/models/*.py`."""

    metadata = MetaData(naming_convention=NAMING_CONVENTION)
    type_annotation_map = {  # noqa: RUF012 - SQLAlchemy reads this class attribute
        int: BigInteger,
        str: Text,
        date: Date,
        datetime: DateTime(timezone=True),
        dict[str, Any]: JSONB,
    }


def text_enum[E: StrEnum](enum: type[E], name: str) -> Enum:
    """A `StrEnum` stored as its values in a text column with a CHECK constraint.

    Not a Postgres enum type: a CHECK constraint can gain or lose a value in one
    transactional migration, while `ALTER TYPE ... ADD VALUE` cannot be used in the
    transaction that adds it and a value can never be removed. The constraint is named
    `ck_<table>_<name>`.
    """
    return Enum(
        enum,
        name=name,
        native_enum=False,
        create_constraint=True,
        length=32,
        values_callable=lambda members: [member.value for member in members],
        validate_strings=True,
    )
