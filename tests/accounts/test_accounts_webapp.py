"""The built web app under `/app`: its files, the SPA fallback, its headers, and no build."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from lawc.api.app import WEBAPP_CSP, WEBAPP_DIR, create_app
from lawc.config import Settings

INDEX = (
    '<!doctype html><html><head><script type="module" src="/app/assets/index-abc123.js">'
    '</script></head><body><div id="app"></div></body></html>'
)


@pytest.fixture
def build(tmp_path: Path) -> Path:
    """A tiny fake build of `web/`: an index page and one hashed asset."""
    (tmp_path / "assets").mkdir()
    (tmp_path / "index.html").write_text(INDEX, encoding="utf-8")
    (tmp_path / "assets" / "index-abc123.js").write_text("console.log(1)", encoding="utf-8")
    (tmp_path / "favicon.svg").write_text("<svg/>", encoding="utf-8")
    return tmp_path


def _client(webapp_dir: Path) -> TestClient:
    return TestClient(create_app(Settings(_env_file=None), webapp_dir=webapp_dir))


def _secure_headers(response: object) -> None:
    headers = response.headers  # type: ignore[attr-defined]
    assert headers["content-security-policy"] == WEBAPP_CSP
    assert headers["x-content-type-options"] == "nosniff"
    assert headers["referrer-policy"] == "no-referrer"


def test_the_index_page_is_served_and_never_cached_stale(build: Path) -> None:
    client = _client(build)
    response = client.get("/app/")
    assert response.status_code == 200
    assert response.text == INDEX
    assert response.headers["content-type"].startswith("text/html")
    assert response.headers["cache-control"] == "no-cache"
    _secure_headers(response)
    redirect = client.get("/app", follow_redirects=False)
    assert redirect.status_code in {307, 308}
    assert redirect.headers["location"].endswith("/app/")


def test_hashed_assets_are_cached_for_good(build: Path) -> None:
    response = _client(build).get("/app/assets/index-abc123.js")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "public, max-age=31536000, immutable"
    _secure_headers(response)
    other = _client(build).get("/app/favicon.svg")
    assert other.status_code == 200 and other.headers["cache-control"] == "no-cache"


@pytest.mark.parametrize("path", ["/app/keys", "/app/keys/abc/usage", "/app/watches"])
def test_an_app_route_falls_back_to_the_index_page(build: Path, path: str) -> None:
    response = _client(build).get(path)
    assert response.status_code == 200
    assert response.text == INDEX
    assert response.headers["cache-control"] == "no-cache"
    _secure_headers(response)


@pytest.mark.parametrize("path", ["/app/assets/missing-1.js", "/app/missing.css"])
def test_a_missing_file_is_a_404_problem_not_the_index_page(build: Path, path: str) -> None:
    response = _client(build).get(path)
    assert response.status_code == 404
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json()["type"] == "/problems/not-found"


def test_the_api_routes_win_over_the_web_app(build: Path) -> None:
    client = _client(build)
    response = client.get("/app/api/session")
    assert response.status_code == 401
    assert response.json()["type"] == "/problems/not-signed-in"
    response = client.get("/app/api/unknown")
    assert response.json()["type"] == "/problems/not-found"


@pytest.mark.parametrize("path", ["/app/api", "/app/api/"])
def test_the_api_root_is_a_404_problem_not_the_web_app(build: Path, path: str) -> None:
    response = _client(build).get(path, follow_redirects=False)
    assert response.status_code == 404
    assert response.headers["content-type"] == "application/problem+json"
    assert response.headers["cache-control"] == "no-store"


def test_without_a_build_the_web_app_is_a_404_problem_saying_how_to_build(
    tmp_path: Path,
) -> None:
    client = _client(tmp_path / "not-built")
    for path in ("/app/", "/app/keys", "/app/assets/x.js"):
        response = client.get(path)
        assert response.status_code == 404, path
        body = response.json()
        assert body["type"] == "/problems/not-found"
        assert "cd web && npm ci && npm run build" in body["detail"]
    # The API under /app/api does not need the build.
    assert client.get("/app/api/session").json()["type"] == "/problems/not-signed-in"


def test_the_web_apps_csp_allows_only_its_own_origin_and_no_inline_code() -> None:
    directives = {
        part.split()[0]: part.split()[1:] for part in (p.strip() for p in WEBAPP_CSP.split(";"))
    }
    # One other host: Cloudflare's Web Analytics beacon, which reports to this origin.
    assert directives["script-src"] == ["'self'", "https://static.cloudflareinsights.com"]
    assert directives["connect-src"] == ["'self'"]
    assert directives["default-src"] == ["'self'"]
    assert directives["style-src"] == ["'self'"]
    assert directives["frame-ancestors"] == ["'none'"]
    assert directives["base-uri"] == ["'none'"]
    for sources in directives.values():
        assert "'unsafe-inline'" not in sources and "'unsafe-eval'" not in sources


def test_the_default_build_folder_is_git_ignored() -> None:
    root = Path(__file__).resolve().parents[2]
    assert root / "src" / "lawc" / "api" / "webapp" == WEBAPP_DIR
    ignored = (root / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "src/lawc/api/webapp/" in ignored
