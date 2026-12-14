"""`api_key` and `api_usage`: who may call the API, and how much each key has used.

A key is `lawc_<prefix>_<secret>`. Only its SHA-256 is stored (`key_sha256`); the prefix
is public and finds the row. `api_usage` has one row per key per UTC day, incremented by
one atomic upsert per counted request (`lawc.api.metering`). Keys are revoked, never
deleted, so a key's usage stays the record billing will read.

docs/api.md explains the design; migration `0004` creates both tables.
"""

from datetime import date, datetime

from sqlalchemy import CheckConstraint, ForeignKey, Identity, func
from sqlalchemy.orm import Mapped, mapped_column

from lawc.db.models.base import Base

PREFIX_PATTERN = "^[a-z0-9]{12}$"


class ApiKey(Base):
    """One API key: its public prefix, the hash of the whole key, its owner and quota."""

    __tablename__ = "api_key"

    id: Mapped[int] = mapped_column(Identity(always=True), primary_key=True)
    # Public: shown in `lawc keys list`, logs and errors; `lawc keys revoke` takes it.
    prefix: Mapped[str] = mapped_column(unique=True)
    # SHA-256 (lowercase hex) of the whole key, `lawc_<prefix>_<secret>`.
    key_sha256: Mapped[str] = mapped_column(unique=True)
    # A name or an email during the invite-only beta. W17's accounts add an account id.
    owner: Mapped[str]
    label: Mapped[str | None]
    # Counted requests per UTC day; NULL means LAWC_API_DEFAULT_DAILY_QUOTA.
    daily_quota: Mapped[int | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    revoked_at: Mapped[datetime | None]

    __table_args__ = (
        CheckConstraint(f"prefix ~ '{PREFIX_PATTERN}'", name="prefix_format"),
        CheckConstraint("key_sha256 ~ '^[0-9a-f]{64}$'", name="key_sha256_hex"),
        CheckConstraint("owner <> ''", name="owner_not_empty"),
        CheckConstraint("daily_quota IS NULL OR daily_quota > 0", name="daily_quota_positive"),
        CheckConstraint(
            "revoked_at IS NULL OR revoked_at >= created_at", name="revoked_after_created"
        ),
    )


class ApiUsage(Base):
    """One key's requests on one UTC day: counted (`requests`) and refused (`throttled`)."""

    __tablename__ = "api_usage"

    api_key_id: Mapped[int] = mapped_column(ForeignKey("api_key.id"), primary_key=True)
    day: Mapped[date] = mapped_column(primary_key=True)
    # Admitted requests: they count toward the quota, and billing will read them.
    requests: Mapped[int] = mapped_column(server_default="0")
    # Requests refused with a 429 because the quota was used up; never billed.
    throttled: Mapped[int] = mapped_column(server_default="0")

    __table_args__ = (
        CheckConstraint("requests >= 0 AND throttled >= 0", name="counts_not_negative"),
    )
