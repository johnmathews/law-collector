"""The API app: `create_app()` builds it, `lawc api` serves it (docs/api.md).

What it serves:

- `/`, `/how-it-works` and `/updates`: the public pages, in English or Dutch (`lawc.api.landing`,
  docs/landing-page.md), under the web app's policy; their files are under `/static/landing/`.
- `/v1/...`: the data endpoints. Every module in `lawc.api.routes` that defines `router`
  or `routers` is included, in module-name order; build them with
  `lawc.api.metering.metered_router()`, so each route needs a key and counts against
  its quota.
- `/v1/openapi.json`: the OpenAPI 3.1 description, public. Errors are described as
  `application/problem+json` (`lawc.api.errors`).
- `/docs`: the API reference, Scalar, served from `static/` so the page loads nothing
  from another host; its Content-Security-Policy makes the browser enforce that.
- `/guides/...`: the API guides, a static site that `docs-site/build.py` builds into
  `guides/` beside this module (the image builds it; a checkout needs a build first).
  The same origin-only policy applies, and no script runs inline; without a build,
  `/guides` is a 404 problem that says how to build it.
- `/app/api/...`: the subscriber web app's own API, behind a session cookie
  (`lawc.api.routes.account`, docs/web-app.md). It is an app of its own, mounted before
  `/app`, so its routes always win, and it is not in the OpenAPI description.
- `/app/...`: the subscriber web app, a single-page app that `web/` builds into `webapp/`
  beside this module. A path under `/app` that is not a file gets `index.html`, so the
  app's own routes load; without a build, `/app` is a 404 problem that says how to build.
- `/healthz`, `/metrics`, `/problems/<slug>`: public, outside the OpenAPI description.
- `/readyz`: public too; 503 when the database or the worker does not answer
  (`lawc.api.readiness`). `/healthz` says only that this process runs.

`create_app` takes the engine, registry and clock as arguments so tests can supply
their own; by default it makes an engine from the settings, discovers the sources, and
reads the system clock.
"""

import importlib
import json
import pkgutil
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from os import PathLike
from pathlib import Path
from typing import Any

from fastapi import APIRouter, FastAPI, Request, Response
from fastapi.openapi.utils import get_openapi
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import Response as StarletteResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

import lawc.api.routes
from lawc import __version__
from lawc.api.auth import ApiContext, Clock
from lawc.api.errors import (
    NOT_FOUND,
    PROBLEM_MEDIA_TYPE,
    Problem,
    ProblemError,
    install_error_handlers,
    problem_page,
    status_problem,
)
from lawc.api.landing import (
    HOW_IT_WORKS_PAGES,
    HOW_IT_WORKS_PATH,
    PAGES,
    UPDATES_PAGES,
    UPDATES_PATH,
    choose_language,
)
from lawc.api.metering import RateLimitHeaders
from lawc.api.readiness import DatabaseProbe, Readiness, conninfo_of
from lawc.api.routes.account import NoStore, create_web_api
from lawc.api.traffic import Traffic
from lawc.collectors.registry import Registry
from lawc.config import Settings, get_settings
from lawc.db.session import create_engine, create_session_factory
from lawc.metrics import render_metrics
from lawc.product import PRODUCT

TITLE = f"{PRODUCT} API"
OPENAPI_URL = "/v1/openapi.json"
STATIC_DIR = Path(__file__).resolve().parent / "static"
# The built API guides (docs-site/build.py writes them here; ADR-0016).
GUIDES_DIR = Path(__file__).resolve().parent / "guides"
GUIDES_NOT_BUILT = (
    "The API guides are not built in this installation. Build them with "
    "`uv run python docs-site/build.py` from the repository root, then restart the API. "
    "The image builds them; the reference at /docs needs no build."
)
# The built web app (`web/`'s Vite build writes it here; served at /app).
WEB_API_PREFIX = "/app/api"
WEBAPP_DIR = Path(__file__).resolve().parent / "webapp"
WEBAPP_NOT_BUILT = (
    "The web app is not built in this installation. Build it with "
    "`cd web && npm ci && npm run build` from the repository root (it writes "
    "src/lawc/api/webapp/), then restart the API. The API itself, under /v1 and /app/api, "
    "needs no build."
)
# The vendored @scalar/api-reference release (static/scalar/<version>/SOURCE records
# where it came from and its digest; docs/api.md §8 says how to upgrade it).
SCALAR_VERSION = "1.88.0"
MAX_BODY_BYTES = 1024 * 1024
TOO_LARGE = (
    f"The request body is larger than {PRODUCT} accepts (1 MiB). Send a smaller body; "
    "no endpoint needs a large one."
)

DESCRIPTION = f"""\
Dutch and EU legislation, collected from the official sources, with the provenance of
every document.

**Keys.** Every `/v1` endpoint needs an API key, sent as `Authorization: Bearer <key>`.
{PRODUCT} is in an invite-only beta; keys are issued by its operator.

**Quotas.** Each key may make a fixed number of requests per UTC day. Every response
to a keyed request carries `RateLimit-Limit`, `RateLimit-Remaining` and
`RateLimit-Reset`; past the quota, requests get a 429 with `Retry-After`.
`GET /v1/usage` shows your quota and usage, and is not counted.

**Errors** are RFC 9457 problem details (`application/problem+json`). Match on `type`;
`detail` says what went wrong and what to do.

**Provenance.** Every text comes from an official source. Responses that carry law text
say which one, link to the original file, and give its licence and the attribution to
show.
"""

# Scalar injects its styles at run time, so styles need 'unsafe-inline'; everything else
# is this origin only. No script runs inline, and nothing may frame the page.
DOCS_CSP = "; ".join(
    [
        "default-src 'self'",
        "script-src 'self'",
        "style-src 'self' 'unsafe-inline'",
        "img-src 'self' data:",
        "font-src 'self' data:",
        "connect-src 'self'",
        "frame-ancestors 'none'",
        "base-uri 'none'",
        "form-action 'self'",
    ]
)

# The guides share an origin with the web app, whose API at /app/api answers to a session
# cookie, so no script on a guide page may run inline (issue #37): the build moves the
# theme's inline scripts into files and fails on any it cannot move (docs-site/build.py).
# The theme sets styles inline, so styles may be; every file comes from this origin only.
GUIDES_CSP = "; ".join(
    [
        "default-src 'self'",
        "script-src 'self'",
        "style-src 'self' 'unsafe-inline'",
        "img-src 'self' data:",
        "font-src 'self' data:",
        "connect-src 'self'",
        "worker-src 'self'",
        "frame-ancestors 'none'",
        "base-uri 'none'",
        "form-action 'self'",
    ]
)
GUIDES_HEADERS = {
    "Content-Security-Policy": GUIDES_CSP,
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-cache",
}

# The web app loads only its own built files: no inline script or style, no other host but
# one. Cloudflare, which proxies the origin, adds its Web Analytics beacon to every HTML page
# (an external script with an integrity hash, reporting to this origin's /cdn-cgi/rum), and
# the home server counts visits with it. Cloudflare can already change any response, so
# allowing its script host adds no new trust. The landing page uses this policy too.
WEBAPP_CSP = "; ".join(
    [
        "default-src 'self'",
        "script-src 'self' https://static.cloudflareinsights.com",
        "style-src 'self'",
        "img-src 'self' data:",
        "font-src 'self'",
        "connect-src 'self'",
        "frame-ancestors 'none'",
        "base-uri 'none'",
        "form-action 'self'",
    ]
)
WEBAPP_HEADERS = {
    "Content-Security-Policy": WEBAPP_CSP,
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}
# The landing page at / is static: the web app's strict policy, and a page per language.
LANDING_HEADERS = {**WEBAPP_HEADERS, "Cache-Control": "no-cache", "Vary": "Accept-Language"}

# Vite names every file under assets/ by its content's hash, so it never changes.
WEBAPP_ASSETS = "assets/"
IMMUTABLE = "public, max-age=31536000, immutable"

DOCS_HTML = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{TITLE} reference</title>
</head>
<body>
<div id="app"></div>
<script src="/static/scalar/{SCALAR_VERSION}/standalone.js"></script>
<script src="/static/docs.js"></script>
</body>
</html>
"""


class _StaticFiles(StaticFiles):
    """Static files; a versioned Scalar file never changes, so browsers may keep it."""

    def file_response(
        self,
        full_path: PathLike[str] | str,
        stat_result: Any,
        scope: Scope,
        status_code: int = 200,
    ) -> Response:
        response = super().file_response(full_path, stat_result, scope, status_code)
        versioned = Path(full_path).resolve().is_relative_to(STATIC_DIR / "scalar")
        response.headers["Cache-Control"] = (
            "public, max-age=31536000, immutable" if versioned else "no-cache"
        )
        return response


def _html_addresses(guides: Path) -> dict[str, str]:
    """Each built page's `.html` addresses, under `/guides/`, and the address it has now:
    `provenance.html` and `provenance/index.html` are both `provenance/`."""
    moved = {"index.html": ""}
    for page in guides.rglob("index.html"):
        folder = page.parent.relative_to(guides).as_posix()
        if folder != ".":
            moved[f"{folder}.html"] = moved[f"{folder}/index.html"] = f"{folder}/"
    return moved


def _redirect_within_guides(path: str, scope: Scope, status: int) -> RedirectResponse:
    """A redirect to `path` on this host, with the request's query. The address has no host or
    scheme: behind the TLS proxy this app sees `http`, and would send a reader there."""
    query = scope["query_string"].decode("latin-1")
    return RedirectResponse(f"{path}?{query}" if query else path, status, GUIDES_HEADERS)


class _GuideFiles(StaticFiles):
    """The built guides, under the origin-only policy; a missing page is a 404 problem.

    A page's address is its folder, `/guides/provenance/`. The addresses with `.html` that
    the guides had before 2027-01-01 redirect there, so old links keep working.
    """

    def __init__(self, directory: Path) -> None:
        super().__init__(directory=directory, html=True, check_dir=False)
        self.built = (directory / "index.html").is_file()
        self.moved = _html_addresses(directory)

    async def check_config(self) -> None:
        # StaticFiles refuses a missing folder at the first request; without a build,
        # get_response answers the problem instead.
        if self.built:
            await super().check_config()

    async def get_response(self, path: str, scope: Scope) -> StarletteResponse:
        if not self.built:
            raise ProblemError(NOT_FOUND, GUIDES_NOT_BUILT)
        if path in self.moved and scope["method"] in {"GET", "HEAD"}:
            return _redirect_within_guides(f"{scope['root_path']}/{self.moved[path]}", scope, 301)
        try:
            response = await super().get_response(path, scope)
        except StarletteHTTPException as error:
            if error.status_code != NOT_FOUND.status:
                raise
            raise StarletteHTTPException(
                NOT_FOUND.status,
                detail=f"There is no guide page at {scope['path']}. The guides start at "
                "/guides/, and the reference at /docs lists the endpoints.",
            ) from None
        if isinstance(response, RedirectResponse):  # a page's address without its last slash
            return _redirect_within_guides(f"{scope['path']}/", scope, 307)
        response.headers.update(GUIDES_HEADERS)
        return response


class _WebAppFiles(StaticFiles):
    """The built web app. A path that is not a file, outside `assets/` and with no file
    extension, is one of the app's own routes: it gets `index.html`. A missing file is a
    404 problem, and without a build every path is one that says how to build."""

    def __init__(self, directory: Path) -> None:
        super().__init__(directory=directory, html=True, check_dir=False)
        self.index = directory / "index.html"
        self.built = self.index.is_file()

    async def check_config(self) -> None:
        if self.built:
            await super().check_config()

    async def get_response(self, path: str, scope: Scope) -> StarletteResponse:
        relative = "" if path in {"", "."} else path.replace("\\", "/")
        if relative == "api":
            # `/app/api` without its slash: an API path, never one of the app's routes.
            raise ProblemError(
                NOT_FOUND, "/app/api has no endpoint of its own; its paths start /app/api/."
            )
        if not self.built:
            raise ProblemError(NOT_FOUND, WEBAPP_NOT_BUILT)
        try:
            response = await super().get_response(path, scope)
        except StarletteHTTPException as error:
            if error.status_code != NOT_FOUND.status:
                raise
            if relative.startswith(WEBAPP_ASSETS) or "." in relative.rsplit("/", 1)[-1]:
                raise StarletteHTTPException(
                    NOT_FOUND.status, detail=f"The web app has no file at {scope['path']}."
                ) from None
            response = FileResponse(self.index, media_type="text/html")
            relative = ""
        response.headers.update(WEBAPP_HEADERS)
        response.headers["Cache-Control"] = (
            IMMUTABLE if relative.startswith(WEBAPP_ASSETS) else "no-cache"
        )
        return response


class BodyLimit:
    """Refuses a request body over MAX_BODY_BYTES with a 413 problem.

    FastAPI's own `max_body_size` answers in plain text from outside the app's error
    handlers, so the API limits bodies itself: a declared Content-Length over the limit
    is refused before the app runs, and a body that grows past it while being read
    raises a 413 the error handlers turn into a problem.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        declared = Headers(scope=scope).get("content-length", "")
        if declared.isdigit() and int(declared) > MAX_BODY_BYTES:
            await status_problem(Request(scope), 413, TOO_LARGE)(scope, receive, send)
            return
        received = 0

        async def receive_within_limit() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > MAX_BODY_BYTES:
                    raise StarletteHTTPException(413, detail=TOO_LARGE)
            return message

        await self.app(scope, receive_within_limit, send)


def _system_clock() -> datetime:
    return datetime.now(UTC)


def _route_routers() -> list[APIRouter]:
    """The routers of every module in `lawc.api.routes`, in module-name order."""
    found: list[APIRouter] = []
    for module_info in sorted(pkgutil.iter_modules(lawc.api.routes.__path__), key=lambda m: m.name):
        module = importlib.import_module(f"{lawc.api.routes.__name__}.{module_info.name}")
        router = getattr(module, "router", None)
        routers = getattr(module, "routers", ())
        found.extend(r for r in (router, *routers) if isinstance(r, APIRouter))
    return found


def _openapi_schema(app: FastAPI) -> dict[str, Any]:
    """FastAPI's description, with every error described as a problem (RFC 9457)."""
    schema = get_openapi(
        title=app.title,
        version=app.version,
        description=app.description,
        routes=app.routes,
        tags=[
            {"name": "Coverage", "description": f"What {PRODUCT} covers, and how fresh it is."},
            {"name": "Usage", "description": "Your key's quota and usage."},
        ],
    )
    components = schema.setdefault("components", {})
    schemas = components.setdefault("schemas", {})
    schemas.pop("HTTPValidationError", None)
    schemas.pop("ValidationError", None)
    problem = Problem.model_json_schema(ref_template="#/components/schemas/{model}")
    problem["properties"]["errors"] = {
        "type": "array",
        "description": "For `invalid-request`: each invalid parameter and why.",
        "items": {
            "type": "object",
            "properties": {
                "location": {"type": "string", "description": "Such as `query.days`."},
                "message": {"type": "string"},
            },
        },
    }
    problem["properties"]["request_id"] = {
        "type": "string",
        "description": "For `internal-error` and `service-unavailable`: quote it when "
        "reporting the problem.",
    }
    schemas["Problem"] = problem
    for operations in schema.get("paths", {}).values():
        for operation in operations.values():
            invalid = operation.get("responses", {}).get("422")
            if invalid is not None:
                invalid["description"] = "A parameter is invalid (`invalid-request`)."
                invalid["content"] = {
                    PROBLEM_MEDIA_TYPE: {"schema": {"$ref": "#/components/schemas/Problem"}}
                }
    return schema


class LawcApi(FastAPI):
    """FastAPI, with errors described as problems in the OpenAPI description."""

    def openapi(self) -> dict[str, Any]:
        if self.openapi_schema is None:
            self.openapi_schema = _openapi_schema(self)
        return self.openapi_schema


def create_app(
    settings: Settings | None = None,
    *,
    engine: AsyncEngine | None = None,
    registry: Registry | None = None,
    clock: Clock | None = None,
    guides_dir: Path | None = None,
    webapp_dir: Path | None = None,
    readiness: Readiness | None = None,
) -> FastAPI:
    """The API app. Without `engine` it makes one from `settings` and disposes it at exit.

    `guides_dir` is the built guides' folder, `GUIDES_DIR` by default; `webapp_dir` the
    built web app's, `WEBAPP_DIR` by default. `readiness` is what `/readyz` asks, by default
    the engine's database, on a connection of its own.
    """
    settings = settings or get_settings()
    owned_engine = engine is None
    engine = engine or create_engine(settings)
    ready = readiness or Readiness(DatabaseProbe(conninfo_of(engine.url)))

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            ready.close()
            if owned_engine:
                await engine.dispose()

    app = LawcApi(
        title=TITLE,
        version=__version__,
        description=DESCRIPTION,
        openapi_url=OPENAPI_URL,
        docs_url=None,
        redoc_url=None,
        generate_unique_id_function=lambda route: route.name,
        lifespan=lifespan,
    )
    context = ApiContext(
        settings=settings,
        session_factory=create_session_factory(engine),
        registry=registry if registry is not None else Registry.discover(),
        clock=clock or _system_clock,
    )
    app.state.lawc = context
    install_error_handlers(app)
    app.add_middleware(RateLimitHeaders)
    app.add_middleware(BodyLimit)
    # Outside the body limit, so its 413 on /app/api is not cached either.
    app.add_middleware(NoStore, prefix=WEB_API_PREFIX)
    app.add_middleware(Traffic)  # outside them all, so it counts what they answer too
    app.mount("/static", _StaticFiles(directory=STATIC_DIR), name="static")
    app.mount("/guides", _GuideFiles(guides_dir or GUIDES_DIR), name="guides")
    # /app/api first: Starlette tries routes in order, so the API wins over the web app.
    app.mount(WEB_API_PREFIX, create_web_api(context), name="app-api")
    app.mount("/app", _WebAppFiles(webapp_dir or WEBAPP_DIR), name="app")

    # HEAD too: uptime checks and link previews ask with it (the server sends no body).
    @app.api_route("/", methods=["GET", "HEAD"], include_in_schema=False)
    def landing(request: Request) -> HTMLResponse:
        language = choose_language(
            request.query_params.get("lang"), request.headers.get("accept-language")
        )
        return HTMLResponse(
            PAGES[language], headers={**LANDING_HEADERS, "Content-Language": language}
        )

    # The how-it-works page: the landing page's headers and languages (docs/landing-page.md §2).
    @app.api_route(HOW_IT_WORKS_PATH, methods=["GET", "HEAD"], include_in_schema=False)
    def how_it_works(request: Request) -> HTMLResponse:
        language = choose_language(
            request.query_params.get("lang"), request.headers.get("accept-language")
        )
        return HTMLResponse(
            HOW_IT_WORKS_PAGES[language],
            headers={**LANDING_HEADERS, "Content-Language": language},
        )

    # The updates page: the same headers and languages (docs/landing-page.md §7).
    @app.api_route(UPDATES_PATH, methods=["GET", "HEAD"], include_in_schema=False)
    def updates(request: Request) -> HTMLResponse:
        language = choose_language(
            request.query_params.get("lang"), request.headers.get("accept-language")
        )
        return HTMLResponse(
            UPDATES_PAGES[language],
            headers={**LANDING_HEADERS, "Content-Language": language},
        )

    @app.get("/healthz", include_in_schema=False)
    def healthz() -> dict[str, str]:
        return {"status": "ok", "version": __version__}

    # The log has the reason; the body is for anyone (docs/api.md §2).
    @app.api_route("/readyz", methods=["GET", "HEAD"], include_in_schema=False)
    async def readyz() -> JSONResponse:
        ok = await ready.problem() is None
        return JSONResponse(
            {"status": "ok" if ok else "unavailable"},
            status_code=200 if ok else 503,
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/metrics", include_in_schema=False)
    def metrics() -> Response:
        body, content_type = render_metrics()
        return Response(content=body, media_type=content_type)

    @app.get("/docs", include_in_schema=False)
    def docs() -> HTMLResponse:
        return HTMLResponse(
            DOCS_HTML,
            headers={
                "Content-Security-Policy": DOCS_CSP,
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
            },
        )

    @app.get("/problems/{slug}", include_in_schema=False)
    def problem(slug: str) -> HTMLResponse:
        page = problem_page(slug)
        if page is None:
            raise ProblemError(
                NOT_FOUND,
                f"There is no problem type {slug!r}. Each problem's `type` links to its page; "
                "the reference at /docs lists the endpoints.",
            )
        return page

    for router in _route_routers():
        app.include_router(router)
    return app


def export_openapi() -> str:
    """The OpenAPI description as JSON text (what `lawc openapi` writes).

    It is built with the default settings, so it does not depend on the environment, and
    it needs no database: the engine connects only when a request is served.
    """
    app = create_app(Settings(_env_file=None))
    return json.dumps(app.openapi(), indent=2) + "\n"
