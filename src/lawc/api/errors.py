"""RFC 9457 problem details: every error the API returns, and the page for each type.

A problem body is `application/problem+json` with `type`, `title`, `status`, `detail` and
`instance`, plus extension members where a type has them (`errors`, `request_id`).
`type` is a relative URL, `/problems/<slug>`, which this app serves as a short HTML page
(docs/api.md §5 says why relative).

Raise `ProblemError(problem_type, detail)` from any endpoint or dependency. Define a new
type where it is raised with `problem_type(...)`; it joins `PROBLEM_TYPES` and gets its
page. `install_error_handlers` turns everything else into problems too: Starlette's 404
and 405, FastAPI's validation errors, an unreachable database (503) and any unexpected
exception (500, logged with a reference, never shown).

Every `detail` says what went wrong, why, and what to do next. It never holds a stack
trace, SQL, a host name or a secret.
"""

import html
import logging
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from http import HTTPStatus
from typing import Any, Protocol, cast

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import InterfaceError, OperationalError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import Response
from starlette.types import HTTPExceptionHandler

from lawc.product import PRODUCT

log = logging.getLogger("lawc.api")

PROBLEM_MEDIA_TYPE = "application/problem+json"
PROBLEM_BASE = "/problems/"
DOCS = "/docs"

# Where `lawc.api.metering` leaves an admitted request's rate limit in the request's
# state. Its RateLimitHeaders middleware adds the headers to most responses; the 500
# handler adds them itself, because Starlette answers an unexpected error from its
# outermost middleware, outside RateLimitHeaders.
RATE_LIMIT_STATE_KEY = "lawc_rate_limit"


class _RateLimitHeaders(Protocol):
    def headers(self) -> dict[str, str]: ...


@dataclass(frozen=True, slots=True)
class ProblemType:
    """One kind of error: its slug (`/problems/<slug>`), status, title and description."""

    slug: str
    status: int
    title: str
    description: str

    @property
    def uri(self) -> str:
        """The `type` member: a relative URL, the same on every host."""
        return f"{PROBLEM_BASE}{self.slug}"


PROBLEM_TYPES: dict[str, ProblemType] = {}


def problem_type(slug: str, status: int, title: str, description: str) -> ProblemType:
    """Define a problem type once, at import. It gets its page at `/problems/<slug>`."""
    if slug in PROBLEM_TYPES:
        msg = f"problem type {slug!r} is already defined"
        raise ValueError(msg)
    kind = ProblemType(slug=slug, status=status, title=title, description=description)
    PROBLEM_TYPES[slug] = kind
    return kind


NOT_FOUND = problem_type(
    "not-found",
    404,
    "Not found",
    "Nothing exists at the requested path. Every data endpoint is under /v1, and the "
    "reference at /docs lists them.",
)
METHOD_NOT_ALLOWED = problem_type(
    "method-not-allowed",
    405,
    "Method not allowed",
    "The endpoint exists, but not for this HTTP method. The Allow header lists the methods "
    "it accepts.",
)
INVALID_REQUEST = problem_type(
    "invalid-request",
    422,
    "Invalid request",
    "A parameter is missing or has a value the endpoint cannot use. The `errors` member "
    "names each one, and the reference at /docs describes every parameter.",
)
INTERNAL_ERROR = problem_type(
    "internal-error",
    500,
    "Internal error",
    f"{PRODUCT} hit an unexpected error while handling the request. It was logged with "
    "the `request_id` in the body; quote it when reporting the problem.",
)
SERVICE_UNAVAILABLE = problem_type(
    "service-unavailable",
    503,
    "Service unavailable",
    f"{PRODUCT} could not reach its database. This is on {PRODUCT}'s side and "
    "usually passes within minutes: retry after the Retry-After delay.",
)


class ProblemError(Exception):
    """An error that becomes a problem response: its type, detail, headers and extensions."""

    def __init__(
        self,
        kind: ProblemType,
        detail: str,
        *,
        headers: Mapping[str, str] | None = None,
        **extensions: Any,
    ) -> None:
        super().__init__(detail)
        self.kind = kind
        self.detail = detail
        self.headers = dict(headers or {})
        self.extensions = extensions


class Problem(BaseModel):
    """An RFC 9457 problem: what went wrong, in a form a program and a person can read."""

    model_config = ConfigDict(
        extra="allow",
        json_schema_extra={
            "examples": [
                {
                    "type": "/problems/missing-api-key",
                    "title": "API key missing",
                    "status": 401,
                    "detail": f"This request has no API key, so {PRODUCT} cannot tell who "
                    "is calling. Send your key in the Authorization header: "
                    "`Authorization: Bearer <your key>`.",
                    "instance": "/v1/sources",
                }
            ]
        },
    )

    type: str = Field(
        description="The problem type, such as `/problems/quota-exceeded`. Match on this; "
        "opening it shows a page about the type."
    )
    title: str = Field(description="A short summary of the type; the same every time.")
    status: int = Field(description="The HTTP status code.")
    detail: str = Field(
        description="This occurrence: what went wrong and what to do. For people; never parse it."
    )
    instance: str = Field(description="The path that was requested.")


def _response(
    request: Request,
    *,
    type_uri: str,
    title: str,
    status: int,
    detail: str,
    headers: Mapping[str, str] | None = None,
    extensions: Mapping[str, Any] | None = None,
) -> JSONResponse:
    body: dict[str, Any] = {
        "type": type_uri,
        "title": title,
        "status": status,
        "detail": detail,
        "instance": request.url.path,
    }
    for name, value in (extensions or {}).items():
        body.setdefault(name, value)
    return JSONResponse(
        body, status_code=status, headers=dict(headers or {}), media_type=PROBLEM_MEDIA_TYPE
    )


def problem_response(
    request: Request,
    kind: ProblemType,
    detail: str,
    *,
    headers: Mapping[str, str] | None = None,
    extensions: Mapping[str, Any] | None = None,
) -> JSONResponse:
    """The problem response of type `kind` for this request."""
    return _response(
        request,
        type_uri=kind.uri,
        title=kind.title,
        status=kind.status,
        detail=detail,
        headers=headers,
        extensions=extensions,
    )


def _plural(count: int, word: str) -> str:
    return f"{count} {word}{'' if count == 1 else 's'}"


async def _problem_error(request: Request, error: ProblemError) -> JSONResponse:
    return problem_response(
        request, error.kind, error.detail, headers=error.headers, extensions=error.extensions
    )


async def _http_error(request: Request, error: StarletteHTTPException) -> JSONResponse:
    status = error.status_code
    headers = dict(error.headers or {})
    phrase = HTTPStatus(status).phrase
    custom = isinstance(error.detail, str) and error.detail and error.detail != phrase
    path = request.url.path
    if status == NOT_FOUND.status:
        detail = (
            str(error.detail)
            if custom
            else f"There is no endpoint at {path}. Every data endpoint is under /v1; the "
            f"reference at {DOCS} lists them."
        )
        return problem_response(request, NOT_FOUND, detail, headers=headers)
    if status == METHOD_NOT_ALLOWED.status:
        allowed = headers.get("Allow") or headers.get("allow")
        accepts = f" It accepts {allowed}." if allowed else ""
        detail = (
            f"{request.method} is not allowed on {path}.{accepts} The reference at {DOCS} "
            "lists the methods of every endpoint."
        )
        return problem_response(request, METHOD_NOT_ALLOWED, detail, headers=headers)
    return status_problem(request, status, str(error.detail) if custom else None, headers=headers)


def status_problem(
    request: Request,
    status: int,
    detail: str | None = None,
    *,
    headers: Mapping[str, str] | None = None,
) -> JSONResponse:
    """A problem with no type of its own (`about:blank`), titled by its HTTP status.

    RFC 9457 §4.2.1: about:blank says the problem means no more than its status, as for
    a 413 from the body limit.
    """
    phrase = HTTPStatus(status).phrase
    return _response(
        request,
        type_uri="about:blank",
        title=phrase,
        status=status,
        detail=detail or f"The request failed with HTTP {status} {phrase}.",
        headers=headers,
    )


def _location(loc: tuple[Any, ...] | list[Any]) -> str:
    return ".".join(str(part) for part in loc)


async def _validation_error(request: Request, error: RequestValidationError) -> JSONResponse:
    # Location and message only: the rejected input is the client's own, but echoing it
    # back adds nothing and could repeat something sensitive.
    errors = [
        {"location": _location(item.get("loc", ())), "message": str(item.get("msg", ""))}
        for item in error.errors()
    ]
    listed = "; ".join(f"{item['location']}: {item['message']}" for item in errors)
    detail = (
        f"The request has {_plural(len(errors), 'invalid parameter')}: {listed}. Fix "
        f"{'it' if len(errors) == 1 else 'them'} and try again; the reference at {DOCS} "
        "describes every parameter."
    )
    return problem_response(request, INVALID_REQUEST, detail, extensions={"errors": errors})


def _request_id() -> str:
    return uuid.uuid4().hex


async def _database_unreachable(request: Request, error: Exception) -> JSONResponse:
    request_id = _request_id()
    log.error(
        "the database could not be reached",
        extra={"request_id": request_id, "path": request.url.path, "error": type(error).__name__},
    )
    detail = (
        f"{PRODUCT} could not reach its database, so it could not handle this request. "
        f"This is on {PRODUCT}'s side and usually passes within minutes: try again in 30 "
        f"seconds. If it lasts, report the reference {request_id}."
    )
    return problem_response(
        request,
        SERVICE_UNAVAILABLE,
        detail,
        headers={"Retry-After": "30"},
        extensions={"request_id": request_id},
    )


async def _unexpected(request: Request, error: Exception) -> JSONResponse:
    request_id = _request_id()
    log.error(
        "unexpected error while handling a request",
        exc_info=error,
        extra={"request_id": request_id, "path": request.url.path},
    )
    detail = (
        f"{PRODUCT} failed to handle this request because of an unexpected error on its "
        f"side. It was logged with the reference {request_id}. Try again later; if it keeps "
        "failing, report that reference."
    )
    rate_limit: _RateLimitHeaders | None = (request.scope.get("state") or {}).get(
        RATE_LIMIT_STATE_KEY
    )
    return problem_response(
        request,
        INTERNAL_ERROR,
        detail,
        headers=rate_limit.headers() if rate_limit is not None else None,
        extensions={"request_id": request_id},
    )


def _register[E: Exception](
    app: FastAPI, kind: type[E], handler: Callable[[Request, E], Awaitable[Response]]
) -> None:
    # Starlette calls a handler only for instances of the class it was registered for,
    # so the narrower signature is safe; its own type says `Exception` for all of them.
    app.add_exception_handler(kind, cast("HTTPExceptionHandler", handler))


def install_error_handlers(app: FastAPI) -> None:
    """Make every error `app` returns a problem response."""
    _register(app, ProblemError, _problem_error)
    _register(app, StarletteHTTPException, _http_error)
    _register(app, RequestValidationError, _validation_error)
    _register(app, OperationalError, _database_unreachable)
    _register(app, InterfaceError, _database_unreachable)
    # Starlette sends this one from its outermost middleware, then re-raises the error so
    # the server logs it too.
    _register(app, Exception, _unexpected)


def problem_responses(*statuses: int) -> dict[int | str, dict[str, Any]]:
    """OpenAPI entries for the problem responses an endpoint can return."""
    descriptions = {
        401: "No API key, or a key that is not accepted (`missing-api-key`, "
        "`invalid-api-key`, `revoked-api-key`).",
        404: "Not found.",
        422: "A parameter is invalid (`invalid-request`).",
        429: "The key's daily quota is used up (`quota-exceeded`). Retry after Retry-After.",
        503: "The database cannot be reached (`service-unavailable`).",
    }
    return {
        status: {
            "description": descriptions.get(status, HTTPStatus(status).phrase),
            "content": {PROBLEM_MEDIA_TYPE: {"schema": {"$ref": "#/components/schemas/Problem"}}},
        }
        for status in statuses
    }


def problem_page(slug: str) -> HTMLResponse | None:
    """The HTML page for a problem type, or None for an unknown slug."""
    kind = PROBLEM_TYPES.get(slug)
    if kind is None:
        return None
    title = html.escape(kind.title)
    body = (
        '<!doctype html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n'
        f"<title>{title} - {PRODUCT} API</title>\n</head>\n<body>\n"
        f"<h1>{title}</h1>\n"
        f"<p>HTTP status {kind.status}. Problem type <code>{html.escape(kind.uri)}</code>.</p>\n"
        f"<p>{html.escape(kind.description)}</p>\n"
        f"<p>The <code>detail</code> member of each response says what happened that time. "
        f'<a href="{DOCS}">API reference</a>.</p>\n'
        "</body>\n</html>\n"
    )
    return HTMLResponse(body)
