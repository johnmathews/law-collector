"""The objects every law endpoint shares, the opaque cursor, and invalid-parameter errors.

A cursor is base64url (no padding) of `<kind>:<position>`. The kind names the endpoint
that issued it, so a cursor sent to another endpoint is refused; the position is a
number: the last id seen, or for search an offset. Clients never build or parse one
(docs/api.md §7.2): it is opaque so that what it holds can change without a `/v2`.
"""

import base64
import binascii
from collections.abc import Mapping
from datetime import UTC, date, datetime
from typing import Any, NoReturn, Self

from fastapi import Request
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from lawc.api.errors import INVALID_REQUEST, ProblemError
from lawc.api.provenance import Provenance
from lawc.collectors.source_config import SourceConfig
from lawc.db import models as db
from lawc.db.models.missing import MissingReason
from lawc.product import PRODUCT
from lawc.vocabulary import DocumentClass, VersionState

# --- invalid parameters ------------------------------------------------------------ #


def invalid(location: str, message: str, detail: str) -> NoReturn:
    """Refuse the request with `422 invalid-request`, naming the parameter at fault.

    `location` is where the parameter is (`query.cursor`), as FastAPI's own validation
    errors name it; `detail` says what is wrong and what to send instead.
    """
    raise ProblemError(INVALID_REQUEST, detail, errors=[{"location": location, "message": message}])


def refuse_nul(request: Request) -> None:
    """Refuse a NUL character in any query or path value with a 422, before a query runs.

    Postgres text can't hold NUL, so without this a `%00` in a free-text parameter would
    reach the database and come back as a 500. Every law router has it as a dependency.
    """
    for name, value in (*request.query_params.multi_items(), *request.path_params.items()):
        if "\x00" in str(value):
            where = "query" if name in request.query_params else "path"
            invalid(
                f"{where}.{name}",
                "contains a NUL character",
                f"The parameter `{name}` contains a NUL character (%00), which no law text or "
                "identifier holds. Remove it and send the request again.",
            )


# --- cursors ------------------------------------------------------------------------ #

CHANGES_CURSOR = "c1"
WORKS_CURSOR = "w1"
PUBLICATIONS_CURSOR = "p1"
SEARCH_CURSOR = "s1"

# Each cursor kind and the endpoint that issues it.
CURSOR_ENDPOINTS = {
    CHANGES_CURSOR: "/v1/changes",
    WORKS_CURSOR: "/v1/works",
    PUBLICATIONS_CURSOR: "/v1/publications",
    SEARCH_CURSOR: "/v1/search",
}
_MAX_POSITION = 2**63 - 1


def encode_cursor(kind: str, position: int) -> str:
    """The opaque cursor for `position` on the endpoint of `kind`."""
    raw = f"{kind}:{position}".encode()
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_cursor(cursor: str, kind: str) -> int:
    """The position a cursor of `kind` holds; a 422 for any other or a damaged one."""
    endpoint = CURSOR_ENDPOINTS[kind]
    damaged = (
        f"The cursor {cursor!r} is not one {endpoint} issued, or it was changed. Send back "
        f"a `next_cursor` from {endpoint} unchanged, or leave `cursor` out to start from "
        "the beginning."
    )
    try:
        text = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode("ascii")
    except (binascii.Error, UnicodeDecodeError, ValueError):
        invalid("query.cursor", "not a cursor", damaged)
    found, _, value = text.partition(":")
    if found != kind and found in CURSOR_ENDPOINTS:
        invalid(
            "query.cursor",
            "a cursor of another endpoint",
            f"The cursor was issued by {CURSOR_ENDPOINTS[found]}, and a cursor works only on "
            f"the endpoint that issued it. Use a `next_cursor` from {endpoint}, the "
            "`next_cursor` of the endpoint you are paging.",
        )
    # 19 digits hold any position up to 2**63 - 1; a longer value would also hit int()'s
    # 4,300-digit limit and raise past the 422.
    if found != kind or not value.isascii() or not value.isdigit() or len(value) > 19:
        invalid("query.cursor", "not a cursor", damaged)
    position = int(value)
    if position > _MAX_POSITION:
        invalid("query.cursor", "not a cursor", damaged)
    return position


# --- the shared objects ------------------------------------------------------------- #


def utc(moment: datetime) -> datetime:
    """`moment` in UTC, so every time in a response ends in `Z`."""
    return moment.astimezone(UTC)


def work_url(work_id: int) -> str:
    return f"/v1/works/{work_id}"


class WithClass(BaseModel):
    """A model with a field `class`. That word is reserved in Python, so the field is `class_`,
    and every dump writes `class`: an answer, a webhook's body and the web app's."""

    model_config = ConfigDict(
        validate_by_name=True, validate_by_alias=True, serialize_by_alias=True
    )


CLASS = (
    "What it is, whatever its source calls its type: `legislation` (acts, decrees, ministerial "
    "regulations, treaties), `regulator_rules` (binding rules that a regulator or public body "
    "makes), `guidance` (how an authority reads or applies the law) or `publication` (other "
    "official documents). Null for a type without a class."
)
STATE = (
    "The source's mark on the version: `no_longer_current` when the source keeps the text and "
    "says that it is no longer current. Null without a mark."
)
STATE_SINCE = "The day since which the version has that state; null when the source gives none."
PAGE_URL = "The official page of the version, for people; null when none is known."


class Identifier(BaseModel):
    """Another identifier that names the work."""

    scheme: str = Field(description="The identifier's scheme: `bwb`, `celex`, `eli`, ...")
    value: str = Field(description="The identifier, exactly as the source writes it.")


class Work(WithClass):
    """A law or a publication, independent of version and language."""

    id: int = Field(description=f"{PRODUCT}'s id of the work, used in every path.")
    source: str = Field(description="The key of the source it comes from (`GET /v1/sources`).")
    jurisdiction: str = Field(description="Its jurisdiction: ISO 3166-1 alpha-2, or `EU`.")
    class_: DocumentClass | None = Field(alias="class", description=CLASS)
    type: str = Field(
        description="Its type as the source names it: `wet`, `ministeriele-regeling`, "
        "`staatsblad`, ..."
    )
    native_id: str = Field(description="The source's own identifier, such as a BWB id.")
    identifiers: list[Identifier] = Field(
        description="Other identifiers that name it, by scheme then value."
    )
    languages: list[str] = Field(
        description="The languages it has versions in, as ISO 639-1 codes."
    )
    url: str = Field(description="Its document: `/v1/works/{id}`.")


class WorkRef(WithClass):
    """A work, briefly: enough to name it and find it."""

    id: int = Field(description=f"{PRODUCT}'s id of the work.")
    source: str = Field(description="The key of the source it comes from.")
    jurisdiction: str = Field(description="Its jurisdiction.")
    class_: DocumentClass | None = Field(alias="class", description=CLASS)
    type: str = Field(description="Its type as the source names it.")
    native_id: str = Field(description="The source's own identifier.")
    url: str = Field(description="Its document: `/v1/works/{id}`.")

    @classmethod
    def of(cls, work: db.Work, source_key: str, class_: DocumentClass | None) -> Self:
        return cls(
            id=work.id,
            source=source_key,
            jurisdiction=work.jurisdiction,
            class_=class_,
            type=work.type,
            native_id=work.native_id,
            url=work_url(work.id),
        )


def provenance_of(expression: db.Expression, config: SourceConfig) -> Provenance:
    """The expression's provenance, its time in UTC."""
    provenance = Provenance.for_expression(expression, config)
    return provenance.model_copy(update={"retrieved_at": utc(provenance.retrieved_at)})


class Version(BaseModel):
    """One version of a work in one language, with its four kinds of date (F3).

    Every `*_to` date is exclusive: the first day the version no longer holds.
    """

    id: int = Field(description=f"{PRODUCT}'s id of the version.")
    native_id: str | None = Field(description="The source's id of the version, if it has one.")
    language: str = Field(description="Its language, ISO 639-1.")
    title: str | None = Field(description="The work's title in this version.")
    valid_from: date = Field(description="First day the version is valid.")
    valid_to: date | None = Field(
        description="First day it is no longer valid (exclusive); null while it holds."
    )
    efficacy_from: date | None = Field(
        description="First day it has effect, when that differs from `valid_from`; null "
        "means the same as validity."
    )
    efficacy_to: date | None = Field(
        description="First day it no longer has effect (exclusive); null means the same as "
        "validity."
    )
    published_on: date | None = Field(
        description="When an official gazette published it, for a publication."
    )
    gazette_ref: str | None = Field(
        description="The gazette reference it was published under, for a publication."
    )
    observed_at: AwareDatetime = Field(description=f"When {PRODUCT} first saw this version (UTC).")
    source_declared: bool = Field(
        description=f"Whether the source declared the validity dates (false: {PRODUCT} "
        "inferred them)."
    )
    extent: list[str] | None = Field(
        description="Where it applies: codes of its source's list, which `GET /v1/sources` names. "
        "Null when the source does not say."
    )
    source_changed_on: date | None = Field(
        description="The day the source last changed it, by the source's own date; null when the "
        "source gives none."
    )
    state: VersionState | None = Field(description=STATE)
    state_since: date | None = Field(description=STATE_SINCE)
    page_url: str | None = Field(description=PAGE_URL)
    provenance: Provenance = Field(
        description="The official source the text came from, the original file, and the "
        "licence and attribution."
    )

    @classmethod
    def of(cls, expression: db.Expression, config: SourceConfig) -> Self:
        return cls(
            id=expression.id,
            native_id=expression.native_id,
            language=expression.language,
            title=expression.title,
            valid_from=expression.valid_from,
            valid_to=expression.valid_to,
            efficacy_from=expression.efficacy_from,
            efficacy_to=expression.efficacy_to,
            published_on=expression.published_on,
            gazette_ref=expression.gazette_ref,
            observed_at=utc(expression.observed_at),
            source_declared=expression.source_declared,
            extent=expression.extent,
            source_changed_on=expression.source_changed_on,
            state=expression.state,
            state_since=expression.state_since,
            page_url=expression.page_url,
            provenance=provenance_of(expression, config),
        )


class VersionRef(BaseModel):
    """A version, briefly, as an event names it."""

    id: int = Field(description=f"{PRODUCT}'s id of the version.")
    native_id: str | None = Field(description="The source's id of the version, if any.")
    language: str = Field(description="Its language, ISO 639-1.")
    valid_from: date = Field(description="First day the version is valid.")
    state: VersionState | None = Field(description=f"{STATE} As it was at the event.")
    state_since: date | None = Field(description=STATE_SINCE)
    page_url: str | None = Field(description=f"{PAGE_URL} As it was at the event.")

    @classmethod
    def of(cls, expression: db.Expression, event: db.ChangeEvent) -> Self:
        """The state and the page are from the event, not from the version: an event never
        changes."""
        details: Mapping[str, Any] = event.details
        return cls(
            id=expression.id,
            native_id=expression.native_id,
            language=expression.language,
            valid_from=expression.valid_from,
            state=details.get("state"),
            state_since=details.get("state_since"),
            page_url=details.get("page_url"),
        )


class InForceDate(BaseModel):
    """A day on which an amendment, or a part of it, comes into force."""

    on: date = Field(description="The day.")
    part: str | None = Field(
        description="What comes into force that day, in the source's words (`for specified "
        "purposes`). Null when the source names no part."
    )


class UnappliedEffect(BaseModel):
    """An amendment that the source knows of and has not put in the text yet."""

    affecting: str = Field(description="The amending act, as the source cites it.")
    affecting_url: str | None = Field(description="The official page of the amending act.")
    affecting_provisions: str | None = Field(
        description="The provisions of the amending act that make the change, as the source "
        "cites them."
    )
    affected_provisions: str | None = Field(
        description="The provisions it affects, as the source lists them."
    )
    effect_type: str | None = Field(
        description="What it does, in the source's words (`words substituted`)."
    )
    in_force_on: date | None = Field(
        description="The first day on which the amendment is in force; null when no day is known. "
        "An amendment can come into force in parts: `dates` has them all."
    )
    dates: list[InForceDate] = Field(
        description="Each day on which the amendment or a part of it comes into force, earliest "
        "first. An amendment can be in force for some purposes only."
    )
    date_to_come: bool = Field(
        description="Whether the source says that a day is still to be fixed, for the amendment or "
        "for a part of it. With `false` and no `dates`, the source says nothing about the day."
    )
    requires_applied: bool | None = Field(
        description="Whether the source will put the amendment in the text. Null when it does not "
        "say."
    )
    language: str = Field(description="The language of the text it concerns, ISO 639-1.")
    version_id: int | None = Field(
        description="The version it concerns, when it concerns one version only."
    )
    observed_at: AwareDatetime = Field(description=f"When {PRODUCT} learned of it (UTC).")

    @classmethod
    def of(cls, effect: db.UnappliedEffect) -> Self:
        return cls(
            affecting=effect.affecting_ref,
            affecting_url=effect.affecting_url,
            affecting_provisions=effect.affecting_provisions,
            affected_provisions=effect.affected_provisions,
            effect_type=effect.effect_type,
            in_force_on=effect.in_force_on,
            dates=[InForceDate.model_validate(date) for date in effect.dates],
            date_to_come=effect.date_to_come,
            requires_applied=effect.requires_applied,
            language=effect.language,
            version_id=effect.expression_id,
            observed_at=utc(effect.observed_at),
        )


LIST_OF_TODAY = "It is the list of today, also with an older version."
UNAPPLIED_EFFECTS = (
    "Every amendment that the source knows of and has not put in the text yet, in the language "
    f"shown, the newest first. {LIST_OF_TODAY}"
)
NEWEST_UNAPPLIED_EFFECTS = (
    "The newest three amendments that the source knows of and has not put in the text yet, in "
    f"the language shown. {LIST_OF_TODAY} `GET /v1/works/{{id}}` gives them all."
)
UNAPPLIED_EFFECTS_TOTAL = (
    "How many amendments the source knows of and has not put in the text yet, in the language "
    "shown."
)


class MissingVersion(BaseModel):
    """A version that the source lists and this API does not have (W75)."""

    language: str = Field(description="Its language, ISO 639-1.")
    valid_from: date = Field(description="First day the version is valid.")
    name: str | None = Field(
        description="What the source calls the version (a CELEX number), to find it there."
    )
    reason: MissingReason = Field(
        description="Why it is missing: `not_readable` (the file is too large, or could not be "
        "read), `not_delivered` (the source lists it and did not give the file) or "
        f"`not_collected` ({PRODUCT} has no record of trying it)."
    )


MISSING_VERSIONS = (
    f"Versions in the same language that {PRODUCT} knows of and does not have, newer than "
    "the text shown and valid from a day up to the date asked for, oldest first: the text "
    "shown is then not the law as it stands. Empty means that none is known, not that there "
    "is none."
)
NEWEST_MISSING_VERSION = (
    f"At most one: the newest version in the same language that {PRODUCT} knows of and does "
    "not have, newer than the version shown. The work itself names them all. Empty means that "
    "none is known, not that there is none."
)
ALL_MISSING_VERSIONS = (
    f"Every version of the work that {PRODUCT} knows of and does not have, by language, "
    "then validity start, future ones included. Empty means that none is known, not that "
    "there is none."
)


class WorkItem(BaseModel):
    """A work in a list, with the version it is listed by."""

    work: Work = Field(description="The work.")
    version: Version | None = Field(
        description="The version the work is listed by (docs/api.md §7.3), whose title "
        "names it; null only when no version is left to serve."
    )
    unapplied_effects: list[UnappliedEffect] = Field(description=NEWEST_UNAPPLIED_EFFECTS)
    unapplied_effects_total: int = Field(description=UNAPPLIED_EFFECTS_TOTAL)
    missing_versions: list[MissingVersion] = Field(description=NEWEST_MISSING_VERSION)


class WorkList(BaseModel):
    """The works an identifier names; usually one."""

    data: list[WorkItem] = Field(description="The works, by id.")


class WorkPage(BaseModel):
    """One page of works, oldest first."""

    data: list[WorkItem] = Field(description="The works on this page, by id.")
    has_more: bool = Field(description="Whether another page follows.")
    next_cursor: str | None = Field(
        description="Send it back as `cursor` for the next page; null on the last page."
    )
