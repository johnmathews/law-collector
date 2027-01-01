"""The reference at /docs, the OpenAPI description, and the guard on every /v1 route.

Acceptance (W13): `/docs` renders with no external network request; this file checks
the HTML (and the Content-Security-Policy that makes a browser enforce it) for any
host other than the app's own.
"""

import hashlib
import re
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.routing import RouteContext, iter_route_contexts
from fastapi.testclient import TestClient

from lawc.api.app import SCALAR_VERSION, STATIC_DIR, create_app
from lawc.api.auth import require_api_key
from lawc.api.metering import admit
from lawc.config import Settings

CDN_HOSTS = (
    "cdn.jsdelivr.net",
    "unpkg.com",
    "cdnjs.cloudflare.com",
    "fonts.googleapis.com",
    "fonts.gstatic.com",
    "fonts.scalar.com",
    "scalar.com",
    "esm.sh",
    "skypack.dev",
)
ABSOLUTE_URL = re.compile(r"(?i)\b(?:https?:)?//[a-z0-9.-]+")
SCALAR_DIR = STATIC_DIR / "scalar" / SCALAR_VERSION
# Routes outside /v1 that are public on purpose; every other route is under /v1.
PUBLIC = {
    "/",
    "/how-it-works",
    "/updates",
    "/healthz",
    "/readyz",
    "/metrics",
    "/docs",
    "/problems/{slug}",
    "/v1/openapi.json",
}
# /v1 routes that need a key but are not counted (docs/api.md §2).
UNCOUNTED = {"/v1/usage"}


@pytest.fixture
def offline_client() -> TestClient:
    """The app without a database: /docs, the static files and the OpenAPI need none."""
    return TestClient(create_app(Settings(_env_file=None)))


class _Urls(HTMLParser):
    """Every URL-bearing attribute and every inline script of a page."""

    def __init__(self) -> None:
        super().__init__()
        self.urls: list[str] = []
        self.inline_scripts: list[str] = []
        self._in_script = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._in_script = tag == "script"
        for name, value in attrs:
            if name in {"src", "href", "action", "data-url", "srcset", "poster"} and value:
                self.urls.append(value)

    def handle_endtag(self, tag: str) -> None:
        self._in_script = False

    def handle_data(self, data: str) -> None:
        if self._in_script and data.strip():
            self.inline_scripts.append(data)


def test_docs_page_loads_nothing_from_another_host(offline_client: TestClient) -> None:
    response = offline_client.get("/docs")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    html = response.text
    for host in CDN_HOSTS:
        assert host not in html, host
    assert not ABSOLUTE_URL.search(html), ABSOLUTE_URL.search(html)

    parser = _Urls()
    parser.feed(html)
    assert parser.urls, "the page should load its scripts"
    assert parser.inline_scripts == []
    for url in parser.urls:
        assert url.startswith("/") and not url.startswith("//"), url
        assert offline_client.get(url).status_code == 200, url


def test_docs_page_csp_allows_only_its_own_origin(offline_client: TestClient) -> None:
    csp = offline_client.get("/docs").headers["content-security-policy"]
    directives = {
        part.split()[0]: part.split()[1:] for part in (p.strip() for p in csp.split(";")) if part
    }
    for directive in ("default-src", "script-src", "connect-src", "img-src", "font-src"):
        assert "'self'" in directives[directive], directive
    for sources in directives.values():
        for source in sources:
            assert not ABSOLUTE_URL.search(source), source
            assert source not in {"*", "https:", "http:"}, source
    assert directives["frame-ancestors"] == ["'none'"]


def test_the_vendored_scalar_is_the_recorded_release(offline_client: TestClient) -> None:
    bundle = SCALAR_DIR / "standalone.js"
    record = (SCALAR_DIR / "SOURCE").read_text(encoding="utf-8")
    digest = hashlib.sha256(bundle.read_bytes()).hexdigest()
    assert f"sha256: {digest}" in record
    assert f"@scalar/api-reference {SCALAR_VERSION}" in record
    assert (SCALAR_DIR / "LICENSE").read_text(encoding="utf-8").startswith("MIT License")
    assert (SCALAR_DIR / "THIRD_PARTY_NOTICES").is_file()

    response = offline_client.get(f"/static/scalar/{SCALAR_VERSION}/standalone.js")
    assert response.status_code == 200
    assert "javascript" in response.headers["content-type"]
    assert "immutable" in response.headers["cache-control"]
    assert hashlib.sha256(response.content).hexdigest() == digest


def test_the_page_turns_off_scalar_calls_home(offline_client: TestClient) -> None:
    script = offline_client.get("/static/docs.js").text
    for setting in (
        "telemetry: false",
        "agent: { disabled: true }",
        "mcp: { disabled: true }",
        "showDeveloperTools: 'never'",
        "url: '/v1/openapi.json'",
    ):
        assert setting in script, setting
    assert not ABSOLUTE_URL.search(script)


def test_static_files_are_in_the_package() -> None:
    # uv_build ships every file under src/lawc; this fails if a build rule drops them.
    package = Path(__file__).resolve().parents[2] / "src" / "lawc" / "api" / "static"
    assert STATIC_DIR.resolve() == package.resolve()
    assert (STATIC_DIR / "docs.js").is_file()


def test_the_app_disposes_the_engine_it_made_at_shutdown() -> None:
    # Entering the client runs the lifespan, which passes through both middlewares.
    with TestClient(create_app(Settings(_env_file=None))) as client:
        assert client.get("/healthz").status_code == 200


# --- OpenAPI ----------------------------------------------------------------------- #


def test_openapi_is_public_and_describes_the_v1_endpoints(offline_client: TestClient) -> None:
    assert offline_client.get("/openapi.json").status_code == 404
    response = offline_client.get("/v1/openapi.json")
    assert response.status_code == 200
    spec = response.json()
    assert spec["openapi"].startswith("3.1")
    assert set(spec["paths"]) >= {
        "/v1/jurisdictions",
        "/v1/sources",
        "/v1/sources/{key}/status",
        "/v1/usage",
    }
    scheme = spec["components"]["securitySchemes"]["apiKey"]
    assert scheme == {
        "type": "http",
        "scheme": "bearer",
        "bearerFormat": "lawc_<prefix>_<secret>",
        "description": scheme["description"],
    }
    assert "Problem" in spec["components"]["schemas"]
    assert "HTTPValidationError" not in spec["components"]["schemas"]
    for path, operations in spec["paths"].items():
        for method, operation in operations.items():
            assert operation["security"] == [{"apiKey": []}], (method, path)
            for status in ("401", "422", "429", "503"):
                if status == "429" and path in UNCOUNTED:
                    continue
                if status == "422" and status not in operation["responses"]:
                    continue
                content = operation["responses"][status]["content"]
                assert list(content) == ["application/problem+json"], (path, status)
            assert operation["operationId"] == operation["operationId"].lower()


def _dependencies(route: RouteContext) -> set[Any]:
    found: set[Any] = set()
    pending = [route.dependant]
    while pending:
        dependant = pending.pop()
        if dependant.call is not None:
            found.add(dependant.call)
        pending.extend(dependant.dependencies)
    return found


def _routes(app: FastAPI) -> list[RouteContext]:
    """Every endpoint route. FastAPI keeps an included router as one entry in `app.routes`;
    `iter_route_contexts` yields its routes with the router's prefix and dependencies."""
    return [
        route
        for route in iter_route_contexts(app.routes)
        if getattr(route, "dependant", None) is not None
    ]


def test_every_v1_route_needs_a_key_and_every_one_but_usage_is_counted() -> None:
    app = create_app(Settings(_env_file=None))
    routes = _routes(app)
    assert {route.path for route in routes} >= {"/v1/sources", "/v1/usage"}
    for route in routes:
        path = str(route.path)
        if path in PUBLIC:
            continue
        assert path.startswith("/v1/"), path
        calls = _dependencies(route)
        assert require_api_key in calls, path
        assert (admit in calls) == (path not in UNCOUNTED), path


def test_operation_ids_are_unique_function_names() -> None:
    app = create_app(Settings(_env_file=None))
    names = [str(route.name) for route in _routes(app) if route.include_in_schema]
    assert len(names) == len(set(names))
    spec = app.openapi()
    ids = [op["operationId"] for ops in spec["paths"].values() for op in ops.values()]
    assert sorted(ids) == sorted(names)
