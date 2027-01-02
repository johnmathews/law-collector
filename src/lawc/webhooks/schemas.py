"""The watches endpoints' request and response bodies (docs/webhooks.md §2).

They live with the webhooks rather than in `lawc.api.schemas`, which holds the law
endpoints' shared objects; the change event a delivery carries is that module's
`ChangeEvent`.
"""

from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from lawc.api.schemas.common import WithClass
from lawc.db.models import ChangeKind
from lawc.db.models.webhooks import DeliveryStatus, WatchStatus
from lawc.product import PRODUCT
from lawc.vocabulary import DocumentClass

WorkId = Annotated[int, Field(ge=1, le=2**63 - 1)]


class WatchCreate(BaseModel):
    """What to watch, and where to send it."""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "examples": [
                {
                    "url": "https://hooks.example.com/law",
                    "description": "rent law",
                    "jurisdiction": "NL",
                    "type": "wet",
                }
            ]
        },
    )

    url: str = Field(
        min_length=1,
        description="Where to POST each change: an https:// URL on the public internet, at "
        "most 2,048 characters, without a user name, password or fragment.",
    )
    description: str | None = Field(
        default=None, max_length=200, description="Your own note about the watch."
    )
    jurisdiction: str | None = Field(
        default=None,
        max_length=16,
        description="Only changes of works of this jurisdiction (`NL`, `EU`); "
        "GET /v1/jurisdictions lists them.",
    )
    source: str | None = Field(
        default=None,
        max_length=64,
        description="Only changes of works from this source (`nl_bwb`); GET /v1/sources "
        "lists them.",
    )
    # By its alias only: a request with `class_` is refused like any other unknown field.
    class_: DocumentClass | None = Field(
        default=None,
        alias="class",
        description="Only changes of works of this class: `legislation`, `regulator_rules`, "
        "`guidance` or `publication`. The class that the work has when it changes counts.",
    )
    type: str | None = Field(
        default=None,
        min_length=1,
        max_length=200,
        description="Only changes of works of this type, exactly as the source names it (`wet`).",
    )
    work_ids: list[WorkId] | None = Field(
        default=None,
        min_length=1,
        max_length=100,
        description="Only changes of these works (1 to 100 work ids; GET /v1/resolve finds them).",
    )


class Watch(WithClass):
    """A watch: what it matches, where it sends, and how to verify what it sends."""

    id: int = Field(description="The watch's id.")
    url: str = Field(description="Where each change is POSTed.")
    description: str | None = Field(description="Your note about the watch.")
    jurisdiction: str | None = Field(description="The jurisdiction filter, or null for any.")
    source: str | None = Field(description="The source filter, or null for any.")
    class_: DocumentClass | None = Field(
        alias="class", description="The class filter, or null for any."
    )
    type: str | None = Field(description="The work type filter, or null for any.")
    work_ids: list[int] | None = Field(description="The works filter, or null for any work.")
    status: WatchStatus = Field(
        description="`active`, or `disabled` after persistent failure (see `disabled_reason`)."
    )
    disabled_at: AwareDatetime | None = Field(description="When it was disabled (UTC).")
    disabled_reason: str | None = Field(description="Why it was disabled, for people.")
    consecutive_failures: int = Field(
        description="Its failed requests since its last success; 0 after a success."
    )
    paused_until: AwareDatetime | None = Field(
        description="While set, nothing is sent to it before this time (UTC): its last "
        f"requests all failed, so {PRODUCT} waits before trying again. The deliveries' "
        "attempts say what went wrong."
    )
    created_at: AwareDatetime = Field(description="When it was created (UTC).")
    last_delivered_at: AwareDatetime | None = Field(
        description="When a delivery to it last succeeded (UTC)."
    )
    starts_after: str = Field(
        description="A change-feed cursor: the watch is sent every matching change after "
        "it. Page GET /v1/changes up to it for anything earlier."
    )
    endpoint_id: str = Field(
        description="The endpoint id to verify signatures with; fixed for the watch's life."
    )
    public_key: str = Field(
        description=f"{PRODUCT}'s public key (`whpk_...`) to verify signatures with."
    )
    signature_scheme: Literal["v2a"] = Field(
        description="Standard Webhooks `v2a`: ed25519 over the SHA-256 of "
        "`endpoint_id.webhook-id.webhook-timestamp.body`."
    )
    deliveries_url: str = Field(description="Its deliveries: `/v1/watches/{id}/deliveries`.")


class WatchList(BaseModel):
    """Your watches, oldest first."""

    data: list[Watch] = Field(description="The watches.")


class Attempt(BaseModel):
    """One request of a delivery."""

    number: int = Field(description="1 for the first attempt.")
    attempted_at: AwareDatetime = Field(description="When it was made (UTC).")
    status_code: int | None = Field(
        description="The HTTP status your URL answered; null when there was no answer."
    )
    error: str | None = Field(description="What went wrong, for people; null on success.")
    duration_ms: int = Field(description="How long it took, in milliseconds.")
    succeeded: bool = Field(description="Whether your URL answered 2xx.")


class DeliveryEvent(BaseModel):
    """The change event a delivery carries."""

    id: int = Field(description="The event's id in the change feed.")
    kind: ChangeKind = Field(description="The event's kind.")
    cursor: str = Field(description="GET /v1/changes?cursor= resumes the feed right after it.")


class Delivery(BaseModel):
    """One change event sent to one watch, with every attempt."""

    id: int = Field(description="The delivery's id.")
    webhook_id: str = Field(
        description="The `webhook-id` header: the same on every attempt; skip one you "
        "have already processed."
    )
    event: DeliveryEvent = Field(description="The change event it carries.")
    status: DeliveryStatus = Field(
        description="`pending`, `succeeded`, `failed` (out of attempts, or your URL "
        "answered 410) or `cancelled` (the watch was disabled or deleted)."
    )
    created_at: AwareDatetime = Field(description="When it was created (UTC).")
    next_attempt_at: AwareDatetime | None = Field(
        description="When it will next be tried, while pending (UTC)."
    )
    finished_at: AwareDatetime | None = Field(description="When it ended (UTC).")
    reason: str | None = Field(description="Why it failed or was cancelled, for people.")
    attempts: list[Attempt] = Field(description="Every attempt, oldest first.")


class DeliveryPage(BaseModel):
    """One page of a watch's deliveries, newest first."""

    data: list[Delivery] = Field(description="The deliveries.")
    has_more: bool = Field(description="Whether older deliveries follow.")
    next_cursor: str | None = Field(
        description="Send it back as `cursor` for the next page; null on the last page."
    )
