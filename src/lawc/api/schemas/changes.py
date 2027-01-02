"""The change feed's event (docs/api.md §7.6), also the payload of webhooks (W15)."""

from datetime import date
from typing import Literal

from pydantic import AwareDatetime, BaseModel, Field

from lawc.api.provenance import Provenance
from lawc.api.schemas.common import VersionRef, WorkRef
from lawc.api.schemas.works import KIND
from lawc.db.models import ChangeKind, TombstoneReason
from lawc.product import PRODUCT
from lawc.vocabulary import ProvisionKind, VersionState

EventScope = Literal["work", "expression", "provision"]


class ProvisionChange(BaseModel):
    """The provision a provision event is about, before and after."""

    path: str | None = Field(description="Its path after the change; null for `removed`.")
    number: str | None = Field(description="Its number after the change.")
    previous_path: str | None = Field(description="Its path before the change; null for `added`.")
    previous_number: str | None = Field(description="Its number before the change.")
    kind: ProvisionKind | None = Field(
        description=f"{KIND} The event's own `kind` says what happened."
    )
    text_changed: bool | None = Field(
        description="For `renumbered`: whether its heading or text changed too."
    )
    similarity: float | None = Field(
        description="For `renumbered`: 1.0 for an exact move, lower when the text changed."
    )
    deleted_by: str | None = Field(
        description="The act that deleted it, by its number in the source (`32025D1096`), when "
        "the source says so. Its text is now a line that names the act."
    )
    deleted_since: date | None = Field(
        description="With `deleted_by`: the start of the first version that has it deleted. "
        "Null when that cannot be told, for example because the version before is not here."
    )


class StateChange(BaseModel):
    """The source's mark on a version, before and after. Null on a side without a mark."""

    before: VersionState | None = Field(description="The version's state before.")
    after: VersionState | None = Field(
        description="Its state now; null when the source took its mark back."
    )


class Withdrawal(BaseModel):
    """Why a work or version was withdrawn."""

    reason: TombstoneReason = Field(
        description="`source_withdrawn` (the source removed it) or `takedown` (removed on request)."
    )


class ChangeEvent(BaseModel):
    """One published change. Events never change, and none is inserted behind another."""

    id: int = Field(description="The event's id; ids increase in the order events publish.")
    cursor: str = Field(description="Send it as `cursor` to resume the feed after this event.")
    kind: ChangeKind = Field(
        description="`added`, `modified`, `removed`, `renumbered`, `withdrawn` or "
        "`state_changed` (the source marked a version as no longer current, or took that back; "
        "its text stays). New kinds can be added: ignore one you do not know."
    )
    scope: EventScope = Field(
        description="What it is about: a work, a version (`expression`) or a provision."
    )
    recorded_at: AwareDatetime = Field(description=f"When {PRODUCT} published it (UTC).")
    work: WorkRef = Field(description="The work it is about.")
    version: VersionRef | None = Field(
        description="The version it is about: the new one, or the withdrawn one (whose "
        "text is no longer served). Null when a whole work was withdrawn."
    )
    previous_version_id: int | None = Field(
        description="The version it was compared with; equal to `version.id` for a "
        "correction in place and for `state_changed`."
    )
    provision: ProvisionChange | None = Field(
        description="For provision events: the provision before and after."
    )
    change_class: str | None = Field(
        description="What kind of change it is: `text`, `added`, `removed`, `repealed`, "
        "`figures`, `reference`, `moved`, `formatting`, `punctuation` or `correction`. New "
        "values can be added: treat one you do not know as `text`. Null for an event about a "
        "whole work or version, for events from before the classes, and when no class could be "
        "given."
    )
    correction: bool = Field(
        description="Whether the text we showed was corrected and the law did not change: the "
        "source corrected a version in place, or we read its file better."
    )
    state_change: StateChange | None = Field(
        description="For `state_changed`: the version's state before and after."
    )
    withdrawal: Withdrawal | None = Field(description="For `withdrawn`: why.")
    provenance: Provenance | None = Field(
        description="The version's provenance; null for `withdrawn`."
    )


class ChangePage(BaseModel):
    """One page of the change feed, oldest event first."""

    data: list[ChangeEvent] = Field(description="The events, in feed order.")
    has_more: bool = Field(
        description="Whether more events follow now; false means you are at the end."
    )
    next_cursor: str = Field(
        description="Always set: send it back as `cursor` for the next page, or to poll for "
        "new events."
    )
