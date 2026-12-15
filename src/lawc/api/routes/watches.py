"""`/v1/watches`: a key's watches and their deliveries (docs/webhooks.md §2).

A watch belongs to the key that created it: another key's watch answers exactly like one
that does not exist (`404 unknown-watch`). Creating one checks the URL with the same
guard deliveries use (`lawc.webhooks.targets`) and every filter against what
law-collector has, and says what to fix. Each endpoint answers `503
webhooks-unavailable` while the server may not sign (the public local key without
LAWC_ENV=local set explicitly), and only to a caller with a valid key: the key is
checked first.
"""

import base64
import binascii
from functools import lru_cache
from typing import Annotated, Any, NoReturn

from fastapi import Depends, Path, Query, Response

from lawc.api.auth import ApiCaller, ApiContext, api_context
from lawc.api.errors import PROBLEM_MEDIA_TYPE, ProblemError, problem_type
from lawc.api.metering import admit, metered_router
from lawc.api.schemas.common import CHANGES_CURSOR, encode_cursor, invalid, refuse_nul
from lawc.collectors.registry import UnknownSourceError
from lawc.db.models.webhooks import DeliveryStatus
from lawc.db.models.webhooks import Watch as WatchRow
from lawc.webhooks.runtime import local_allowed
from lawc.webhooks.schemas import (
    Attempt,
    Delivery,
    DeliveryEvent,
    DeliveryPage,
    Watch,
    WatchCreate,
    WatchList,
)
from lawc.webhooks.signing import SigningKey, signing_key_refusal
from lawc.webhooks.targets import TargetRefusedError, check_url
from lawc.webhooks.watches import (
    MAX_WATCHES_PER_KEY,
    WatchLimitError,
    WatchSpec,
    check_work_ids,
    create_watch,
    deliveries_of,
    watch_of,
    watches_of,
)
from lawc.webhooks.watches import delete_watch as remove_watch

UNKNOWN_WATCH = problem_type(
    "unknown-watch",
    404,
    "Unknown watch",
    "Your API key has no watch with this id: it never existed, was deleted, or belongs to "
    "another key. GET /v1/watches lists your watches.",
)
WATCH_LIMIT_REACHED = problem_type(
    "watch-limit-reached",
    409,
    "Watch limit reached",
    f"An API key may have {MAX_WATCHES_PER_KEY} watches. Delete one you no longer need "
    "(DELETE /v1/watches/{id}), or widen an existing watch's filters.",
)
WEBHOOKS_UNAVAILABLE = problem_type(
    "webhooks-unavailable",
    503,
    "Webhooks unavailable",
    "This server is not set up to sign webhooks, so it does not create or serve watches. "
    "The change feed (GET /v1/changes) still works; try the watches again later.",
)

DELIVERIES_CURSOR = "d1"
DEFAULT_LIMIT = 50
MAX_LIMIT = 100
MAX_POSITION = 2**63 - 1


def _problem(description: str) -> dict[str, Any]:
    return {
        "description": description,
        "content": {PROBLEM_MEDIA_TYPE: {"schema": {"$ref": "#/components/schemas/Problem"}}},
    }


Context = Annotated[ApiContext, Depends(api_context)]
Caller = Annotated[ApiCaller, Depends(admit)]


@lru_cache(maxsize=4)
def _public_key(secret: str) -> str:
    return SigningKey.from_secret(secret).public_key


def webhooks_ready(context: Context, _caller: Caller) -> str:
    """The server's public key; `503 webhooks-unavailable` while it may not sign.

    It depends on the key check itself (`Caller`; FastAPI runs it once per request), so a
    caller without a valid key gets the 401 and learns nothing about the server's set-up,
    whatever order the route's dependencies run in.
    """
    if signing_key_refusal(context.settings) is not None:
        raise ProblemError(
            WEBHOOKS_UNAVAILABLE,
            "This server has no webhook signing key of its own (its operator must set one), "
            "so it cannot sign deliveries and does not create or serve watches. The change "
            "feed (GET /v1/changes) still works.",
        )
    return _public_key(context.settings.webhook_signing_key.get_secret_value())


PublicKey = Annotated[str, Depends(webhooks_ready)]

router = metered_router(
    tags=["watches"],
    responses={
        503: _problem(
            "The database cannot be reached (`service-unavailable`), or the server may not sign "
            "webhooks (`webhooks-unavailable`)."
        )
    },
)
router.dependencies.extend([Depends(refuse_nul), Depends(webhooks_ready)])

WatchId = Annotated[int, Path(alias="id", ge=1, le=MAX_POSITION, description="The watch's id.")]
NOT_FOUND: dict[int | str, dict[str, Any]] = {
    404: _problem("Your key has no watch with this id (`unknown-watch`).")
}


def _unknown(watch_id: int) -> ProblemError:
    return ProblemError(
        UNKNOWN_WATCH,
        f"Your API key has no watch {watch_id}. GET /v1/watches lists your watches.",
    )


def _watch_out(watch: WatchRow, public_key: str) -> Watch:
    return Watch(
        id=watch.id,
        url=watch.url,
        description=watch.description,
        jurisdiction=watch.jurisdiction,
        source=watch.source_key,
        type=watch.work_type,
        work_ids=list(watch.work_ids) if watch.work_ids is not None else None,
        status=watch.status,
        disabled_at=watch.disabled_at,
        disabled_reason=watch.disabled_reason,
        consecutive_failures=watch.consecutive_failures,
        paused_until=watch.paused_until,
        created_at=watch.created_at,
        last_delivered_at=watch.last_delivered_at,
        starts_after=encode_cursor(CHANGES_CURSOR, watch.starts_after_event_id),
        endpoint_id=watch.endpoint_id,
        public_key=public_key,
        signature_scheme="v2a",
        deliveries_url=f"/v1/watches/{watch.id}/deliveries",
    )


def _no_nul(location: str, name: str, value: str | None) -> None:
    if value is not None and "\x00" in value:
        invalid(
            location,
            "contains a NUL character",
            f"The field `{name}` contains a NUL character (\\u0000), which no URL, law or "
            "identifier holds. Remove it and send the request again.",
        )


def _spec(body: WatchCreate, context: ApiContext) -> WatchSpec:
    """The checked watch, or a 422 naming the field at fault."""
    _no_nul("body.url", "url", body.url)
    _no_nul("body.description", "description", body.description)
    _no_nul("body.jurisdiction", "jurisdiction", body.jurisdiction)
    _no_nul("body.source", "source", body.source)
    _no_nul("body.type", "type", body.type)
    try:
        url = check_url(body.url, allow_http=local_allowed(context.settings))
    except TargetRefusedError as refused:
        invalid("body.url", "is not a URL law-collector sends webhooks to", str(refused))

    jurisdiction = body.jurisdiction.strip().upper() if body.jurisdiction is not None else None
    known = sorted({source.config.jurisdiction for source in context.registry})
    if jurisdiction is not None and jurisdiction not in known:
        invalid(
            "body.jurisdiction",
            "is not a jurisdiction law-collector covers",
            f"law-collector has no source for the jurisdiction {body.jurisdiction!r}. Send "
            f"one of {', '.join(known)} (GET /v1/jurisdictions lists them), or leave it out.",
        )
    if body.source is not None:
        try:
            context.registry.get(body.source)
        except UnknownSourceError:
            keys = sorted(source.key for source in context.registry)
            invalid(
                "body.source",
                "is not a source law-collector has",
                f"law-collector has no source {body.source!r}. Send one of {', '.join(keys)} "
                "(GET /v1/sources lists them), or leave it out.",
            )
    return WatchSpec(
        url=url,
        description=body.description,
        jurisdiction=jurisdiction,
        source_key=body.source,
        work_type=body.type,
        work_ids=tuple(dict.fromkeys(body.work_ids)) if body.work_ids is not None else None,
    )


@router.post(
    "/watches",
    summary="Create a watch",
    status_code=201,
    responses={
        409: _problem(f"The key has {MAX_WATCHES_PER_KEY} watches (`watch-limit-reached`)."),
        422: _problem("The URL or a filter is not accepted (`invalid-request`)."),
    },
)
async def post_watch(
    body: WatchCreate,
    caller: Caller,
    context: Context,
    public_key: PublicKey,
    response: Response,
) -> Watch:
    """Watch for changes: every published change event that matches the filters (all of
    them; none matches every change) is POSTed to `url`, signed per Standard Webhooks
    (`v2a`, ed25519). Verify it with the `endpoint_id` and `public_key` in the answer."""
    spec = _spec(body, context)
    async with context.session_factory.begin() as session:
        if spec.work_ids is not None:
            check = await check_work_ids(session, spec.work_ids)
            if check.unknown:
                missing = ", ".join(str(i) for i in check.unknown)
                invalid(
                    "body.work_ids",
                    "names works law-collector does not have",
                    f"law-collector has no work with the id {missing}. GET /v1/resolve finds a "
                    "work's id from a source's identifier.",
                )
            if check.withdrawn:
                gone = ", ".join(str(i) for i in check.withdrawn)
                invalid(
                    "body.work_ids",
                    "names withdrawn works",
                    f"The work {gone} was withdrawn, so it will not change again. Remove it "
                    "from `work_ids`.",
                )
        try:
            watch = await create_watch(session, api_key_id=caller.key_id, spec=spec)
        except WatchLimitError:
            raise ProblemError(
                WATCH_LIMIT_REACHED,
                f"This API key already has {MAX_WATCHES_PER_KEY} watches, the most a key may "
                "have. Delete one you no longer need (DELETE /v1/watches/{id}) and try again.",
            ) from None
        out = _watch_out(watch, public_key)
    response.headers["Location"] = f"/v1/watches/{out.id}"
    return out


@router.get("/watches", summary="List your watches")
async def list_watches(caller: Caller, context: Context, public_key: PublicKey) -> WatchList:
    """Your key's watches, oldest first. Deleted watches are not listed."""
    async with context.session_factory() as session:
        rows = await watches_of(session, caller.key_id)
    return WatchList(data=[_watch_out(row, public_key) for row in rows])


@router.get("/watches/{id}", summary="Get a watch", responses=NOT_FOUND)
async def get_watch(
    watch_id: WatchId,
    caller: Caller,
    context: Context,
    public_key: PublicKey,
) -> Watch:
    """One of your key's watches, with its status and, if disabled, why."""
    async with context.session_factory() as session:
        row = await watch_of(session, caller.key_id, watch_id)
    if row is None:
        raise _unknown(watch_id)
    return _watch_out(row, public_key)


@router.delete(
    "/watches/{id}",
    summary="Delete a watch",
    status_code=204,
    response_class=Response,
    responses=NOT_FOUND,
)
async def delete_watch(watch_id: WatchId, caller: Caller, context: Context) -> Response:
    """Stop the watch: nothing more is sent, and its pending deliveries are cancelled."""
    async with context.session_factory.begin() as session:
        deleted = await remove_watch(session, caller.key_id, watch_id, now=context.clock())
    if not deleted:
        raise _unknown(watch_id)
    return Response(status_code=204)


def _decode(cursor: str) -> int:
    def refuse() -> NoReturn:
        invalid(
            "query.cursor",
            "is not a cursor of this endpoint",
            "The cursor is not one this endpoint issued. Send back `next_cursor` from the "
            "previous page unchanged, or leave `cursor` out for the newest deliveries.",
        )

    try:
        text = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode("ascii")
    except (binascii.Error, ValueError):
        refuse()
    kind, _, position = text.partition(":")
    if kind != DELIVERIES_CURSOR or not position.isdigit() or int(position) > MAX_POSITION:
        refuse()
    return int(position)


def _encode(position: int) -> str:
    return base64.urlsafe_b64encode(f"{DELIVERIES_CURSOR}:{position}".encode()).decode().rstrip("=")


@router.get("/watches/{id}/deliveries", summary="List a watch's deliveries", responses=NOT_FOUND)
async def list_deliveries(
    watch_id: WatchId,
    caller: Caller,
    context: Context,
    status: Annotated[
        DeliveryStatus | None, Query(description="Only deliveries in this state.")
    ] = None,
    limit: Annotated[
        int, Query(ge=1, le=MAX_LIMIT, description="Deliveries per page (1 to 100).")
    ] = DEFAULT_LIMIT,
    cursor: Annotated[
        str | None,
        Query(max_length=64, description="`next_cursor` from the previous page."),
    ] = None,
) -> DeliveryPage:
    """The watch's deliveries, newest first, each with every attempt: the status your URL
    answered, or what went wrong."""
    before = _decode(cursor) if cursor is not None else None
    async with context.session_factory() as session:
        if await watch_of(session, caller.key_id, watch_id) is None:
            raise _unknown(watch_id)
        rows = await deliveries_of(session, watch_id, before=before, status=status, limit=limit + 1)
    more = len(rows) > limit
    rows = rows[:limit]
    return DeliveryPage(
        data=[
            Delivery(
                id=row.delivery.id,
                webhook_id=row.delivery.message_id,
                event=DeliveryEvent(
                    id=row.delivery.change_event_id,
                    kind=row.kind,
                    cursor=encode_cursor(CHANGES_CURSOR, row.delivery.change_event_id),
                ),
                status=row.delivery.status,
                created_at=row.delivery.created_at,
                next_attempt_at=row.delivery.next_attempt_at,
                finished_at=row.delivery.finished_at,
                reason=row.delivery.reason,
                attempts=[
                    Attempt(
                        number=attempt.number,
                        attempted_at=attempt.attempted_at,
                        status_code=attempt.status_code,
                        error=attempt.error,
                        duration_ms=attempt.duration_ms,
                        succeeded=attempt.succeeded,
                    )
                    for attempt in row.attempts
                ],
            )
            for row in rows
        ],
        has_more=more,
        next_cursor=_encode(rows[-1].delivery.id) if more else None,
    )
