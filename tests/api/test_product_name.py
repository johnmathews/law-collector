"""The product's name in everything a visitor, a subscriber or an API client reads.

`lawc.product.PRODUCT` holds the name. These tests fail when a text still shows a
former name, and when a copy that code cannot fill in (the web app, the design system, the
guides' prose) differs from the constant.

What is read comes from the app itself: every public GET route, every mount, every problem
type and the OpenAPI description, so a new page is covered without an edit here. A new kind
of path parameter or a new mount fails until this file knows how to read it. Texts made at
request time (error details, webhook refusals, stored delivery errors) are read as string
literals in the source. The web app's own strings are also checked, rendered, in
`web/src/__tests__/product-name.spec.ts`.

Identifiers keep the old name, because machines and other people's configurations depend on
them. They are the only exceptions: `VISIBLE_IDENTIFIERS` and `IDENTIFIER_CONSTANTS`.

After a rename, add the name that went to `FORMER_NAME`.
"""

import ast
import html
import importlib.util
import json
import re
import sys
import tomllib
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.routing import iter_route_contexts
from fastapi.testclient import TestClient
from starlette.routing import Mount

import lawc.api
import lawc.webhooks
from lawc.api.app import OPENAPI_URL, STATIC_DIR, create_app
from lawc.api.auth import REALM
from lawc.api.errors import PROBLEM_TYPES
from lawc.api.landing import LANGUAGES
from lawc.api.readiness import Readiness
from lawc.collectors.registry import Registry
from lawc.config import Settings
from lawc.fetch.fetcher import PROJECT_URL
from lawc.product import PRODUCT
from lawc.webhooks.delivery import USER_AGENT

ROOT = Path(__file__).resolve().parents[2]
GUIDES = ROOT / "docs-site"
SYSTEM = ROOT / "brand" / "design-system" / "project"

FORMER_NAME = re.compile(r"law[-_ ]?collector", re.IGNORECASE)
# Identifiers a page may show: what the API really sends, and the public repository.
VISIBLE_IDENTIFIERS = (f'realm="{REALM}"', USER_AGENT.partition("/")[0] + "/", PROJECT_URL)
# The constants in `lawc.api` and `lawc.webhooks` that hold an identifier.
IDENTIFIER_CONSTANTS = {"REALM", "USER_AGENT"}
MOUNTS = {"/static", "/guides", "/app/api", "/app"}
TEXT_FILES = {".html", ".js", ".css", ".json", ".xml", ".txt"}


def former_names(text: str) -> list[str]:
    """Each place `text` shows a former name, with some words around it."""
    text = html.unescape(text)
    for identifier in VISIBLE_IDENTIFIERS:
        text = text.replace(identifier, "")
    return [text[max(0, m.start() - 40) : m.end() + 40] for m in FORMER_NAME.finditer(text)]


@pytest.fixture(scope="module")
def guides(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The real guides, built as the image builds them (well under a second)."""
    spec = importlib.util.spec_from_file_location("lawc_guides_build", GUIDES / "build.py")
    assert spec is not None and spec.loader is not None
    build = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = build
    spec.loader.exec_module(build)
    out = tmp_path_factory.mktemp("guides") / "site"
    build.build_site(out, registry=Registry.discover())
    return out


@pytest.fixture(scope="module")
def app(guides: Path) -> FastAPI:
    """The app with the real guides and the web app's real shell (`web/index.html`)."""
    return create_app(
        Settings(_env_file=None),
        guides_dir=guides,
        webapp_dir=ROOT / "web",
        readiness=Readiness(lambda: None),
    )


@pytest.fixture(scope="module")
def client(app: FastAPI) -> TestClient:
    return TestClient(app)


def _public_pages(app: FastAPI) -> Iterator[str]:
    """The URL of every GET route outside `/v1`, in each language, and the OpenAPI text.

    The `/v1` endpoints need a key; what they say is in the OpenAPI description and in the
    string literals.
    """
    for route in iter_route_contexts(app.routes):
        path = route.path
        if path is None or "GET" not in (route.methods or set()):
            continue
        if path.startswith("/v1/") and path != OPENAPI_URL:
            continue
        if path == "/problems/{slug}":
            yield from (path.format(slug=slug) for slug in PROBLEM_TYPES)
            continue
        assert "{" not in path, f"say here which values to read {path} with"
        yield from (f"{path}?lang={language}" for language in LANGUAGES)


def test_no_public_page_shows_a_former_name(app: FastAPI, client: TestClient) -> None:
    pages = list(_public_pages(app))
    assert {"/?lang=nl", "/how-it-works?lang=en", "/docs?lang=en"} <= set(pages)
    assert f"{OPENAPI_URL}?lang=en" in pages
    assert "/problems/internal-error" in pages
    found = {}
    for page in pages:
        response = client.get(page)
        assert response.status_code == 200, page
        if shown := former_names(response.text):
            found[page] = shown
    assert found == {}


def test_no_served_file_shows_a_former_name(app: FastAPI, client: TestClient, guides: Path) -> None:
    """Every text file under the mounts: `/static` (without the vendored Scalar), the
    guides with their search index, and the web app's shell."""
    mounts = {route.path for route in app.routes if isinstance(route, Mount)}
    assert mounts == MOUNTS, "say here how to read the new mount"
    own_static = (p for p in STATIC_DIR.rglob("*") if "scalar" not in p.parts)
    files = [f"/static/{p.relative_to(STATIC_DIR)}" for p in own_static if p.suffix in TEXT_FILES]
    files += [
        f"/guides/{p.relative_to(guides)}" for p in guides.rglob("*") if p.suffix in TEXT_FILES
    ]
    assert {"/static/docs.js", "/guides/webhooks/index.html", "/guides/search.json"} <= set(files)
    found = {}
    for path in [*files, "/app/", "/app/sign-in"]:
        response = client.get(path)
        assert response.status_code == 200, path
        text = response.text
        if path.endswith(".json"):  # the quotes of realm="..." are escaped in JSON
            text = "\n".join(_strings(response.json()))
        if shown := former_names(text):
            found[path] = shown
    assert found == {}


def _strings(value: object) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _literals(tree: ast.AST) -> Iterator[ast.Constant]:
    """The string literals of a module, without docstrings (FastAPI puts the visible ones
    in the OpenAPI description) and without the constants that hold an identifier."""
    if isinstance(tree, ast.Expr) and isinstance(tree.value, ast.Constant):
        return
    if isinstance(tree, ast.Assign) and any(
        isinstance(target, ast.Name) and target.id in IDENTIFIER_CONSTANTS
        for target in tree.targets
    ):
        return
    if isinstance(tree, ast.Constant) and isinstance(tree.value, str):
        yield tree
    for child in ast.iter_child_nodes(tree):
        yield from _literals(child)


def test_no_text_made_at_request_time_shows_a_former_name() -> None:
    """Problem details, webhook refusals and the errors stored with a delivery."""
    found = []
    for package in (lawc.api, lawc.webhooks):
        folder = Path(package.__path__[0])
        modules = sorted(folder.rglob("*.py"))
        assert len(modules) > 5, folder
        for module in modules:
            for literal in _literals(ast.parse(module.read_text(encoding="utf-8"))):
                if FORMER_NAME.search(str(literal.value)):
                    found.append(f"{module.relative_to(ROOT)}:{literal.lineno}")
    assert found == []


def test_the_api_names_the_product_and_keeps_its_realm(client: TestClient) -> None:
    for page in (
        "/",
        "/how-it-works",
        "/updates",
        "/docs",
        "/problems/internal-error",
        OPENAPI_URL,
    ):
        assert PRODUCT in client.get(page).text, page
    assert client.get(OPENAPI_URL).json()["info"]["title"] == f"{PRODUCT} API"
    refused = client.get("/v1/sources")
    assert refused.status_code == 401
    assert f"so {PRODUCT} cannot tell who is calling" in refused.json()["detail"]
    assert refused.headers["www-authenticate"] == 'Bearer realm="law-collector"'


def test_every_copy_of_the_name_is_the_same(guides: Path) -> None:
    """The copies that code cannot fill in. A rename that forgets one fails here."""
    tokens = json.loads((SYSTEM / "tokens.json").read_text(encoding="utf-8"))
    system = json.loads((SYSTEM / "design-system.json").read_text(encoding="utf-8"))
    messages = (ROOT / "web" / "src" / "i18n" / "en.ts").read_text(encoding="utf-8")
    shell = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    config = tomllib.loads((GUIDES / "zensical.toml").read_text(encoding="utf-8"))["project"]
    in_app = re.search(r"\bapp: \{[^}]*?\bname: '([^']+)'", messages)
    assert in_app is not None
    copies = {
        "tokens.json name": tokens["name"],
        "tokens.json meta.productName": tokens["meta"]["productName"],
        "design-system.json title": system["title"],
        "the web app's app.name": in_app[1],
        "web/index.html": shell.partition("<title>")[2].partition("</title>")[0],
        "the guides' name": config["site_name"].removesuffix(" API guides"),
    }
    assert copies == dict.fromkeys(copies, PRODUCT)
    assert f"the {PRODUCT} API" in config["site_description"]
    # Every guide that names the product uses this name; the index and provenance always do.
    for page in ("index", "provenance", "webhooks", "changes", "versions", "authentication"):
        assert PRODUCT in (GUIDES / "docs" / f"{page}.md").read_text(encoding="utf-8"), page


def test_the_design_system_previews_show_no_former_name() -> None:
    previews = sorted((SYSTEM / "components").rglob("*.*"))
    assert len(previews) > 10
    found = {
        str(path.relative_to(SYSTEM)): shown
        for path in previews
        # `window.LawCollector` is the artifact's namespace, an identifier no page shows.
        if path.suffix in {".html", ".md"}
        and (shown := former_names(path.read_text(encoding="utf-8")))
    }
    assert found == {}


def test_the_guard_sees_a_former_name_and_lets_identifiers_pass() -> None:
    for shown in ("law-collector", "Law Collector", "law_collector's", "<b>LawCollector</b>"):
        assert former_names(shown), shown
    for identifier in (
        'WWW-Authenticate: Bearer realm="law-collector"',
        "realm=&quot;law-collector&quot;",
        "https://github.com/johnmathews/law-collector/issues",
        USER_AGENT,
        "python -m lawc api",
    ):
        assert former_names(identifier) == [], identifier
    visible = ast.parse('ERROR = "law-" "collector is down"\n')
    assert [literal.value for literal in _literals(visible)] == ["law-collector is down"]
    hidden = ast.parse('"""law-collector"""\nREALM = "law-collector"\n')
    assert list(_literals(hidden)) == []
