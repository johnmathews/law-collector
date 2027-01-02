"""The API guides (W16): the built site, its coverage pages, its webhooks sample and /guides.

Acceptance (W16):

- every M1 source has a coverage page that names its licence and attribution text: the
  site is built from the real registry, and `check_coverage` reads the built HTML;
- the webhooks guide contains a code sample that verifies a real signature from W15's
  test vectors: the sample file runs against the Standard Webhooks spec's worked example,
  the vector `tests/webhooks/test_signing.py` signs to;
- the guides build: these tests build the real site with Zensical (`docs-site/build.py`),
  as `.github/workflows/docs-site.yml` and the image do.

The site builds in well under a second, so each xdist worker builds its own copy once.
"""

import ast
import html
import importlib.util
import re
import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import replace
from html.parser import HTMLParser
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from fastapi.testclient import TestClient

from lawc.api.app import GUIDES_CSP, GUIDES_DIR, create_app
from lawc.api.landing.coverage import FIGURES, number, portals_chart
from lawc.collectors.registry import Registry, load_source_package
from lawc.config import Settings
from lawc.db.models import ChangeKind
from lawc.vocabulary import DocumentClass, ProvisionKind, ProvisionState, VersionState

ROOT = Path(__file__).resolve().parents[2]
SITE_SOURCE = ROOT / "docs-site"
SAMPLE = SITE_SOURCE / "examples" / "verify_webhook.py"
W15_VECTORS = ROOT / "tests" / "webhooks" / "test_signing.py"
TOY_SOURCE = ROOT / "tests" / "collectors" / "toy_source"
# The M1 sources. A source added later gets its page from its source.toml with no edit
# here (test_a_source_added_later_gets_a_page).
M1_SOURCES_HERE = {"nl_bwb", "nl_op", "eu_cellar"}
CDN_HOSTS = (
    "cdn.jsdelivr.net",
    "unpkg.com",
    "cdnjs.cloudflare.com",
    "fonts.googleapis.com",
    "fonts.gstatic.com",
    "esm.sh",
    "skypack.dev",
)
GUIDE_PAGES = (
    "index.html",
    "getting-started/index.html",
    "authentication/index.html",
    "versions/index.html",
    "changes/index.html",
    "webhooks/index.html",
    "provenance/index.html",
    "coverage/index.html",
)


def _load(path: Path, name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def build() -> ModuleType:
    """`docs-site/build.py`, the site's build and its checks."""
    return _load(SITE_SOURCE / "build.py", "lawc_docs_site_build")


@pytest.fixture(scope="module")
def sample() -> ModuleType:
    """`docs-site/examples/verify_webhook.py`, the webhooks guide's sample."""
    return _load(SAMPLE, "lawc_docs_site_verify_webhook")


@pytest.fixture(scope="module")
def site(build: ModuleType, tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The real guides, built from the real registry into a folder of this worker's."""
    out = tmp_path_factory.mktemp("guides") / "site"
    build.build_site(out, registry=Registry.discover())
    return out


@pytest.fixture
def site_copy(site: Path, tmp_path: Path) -> Path:
    """A copy of the built site that a test may damage."""
    copy = tmp_path / "site"
    shutil.copytree(site, copy)
    return copy


# --- The site builds, and every guide is in it ---------------------------------------- #


def test_the_guides_build_with_every_page(site: Path) -> None:
    for page in GUIDE_PAGES:
        assert (site / page).is_file(), page
    assert (site / "search.json").is_file(), "the offline search index"
    # The build drops the generator's 404 page: its links are root-relative, so they break
    # under /guides; the API answers a missing guide with a problem instead.
    assert not (site / "404.html").exists()


def test_the_api_reference_is_in_the_navigation(site: Path) -> None:
    page = (site / "index.html").read_text(encoding="utf-8")
    assert 'href="/docs"' in page


# --- Coverage pages -------------------------------------------------------------------- #


def test_every_registered_source_has_a_coverage_page_with_its_licence_and_attribution(
    build: ModuleType, site: Path
) -> None:
    """Acceptance (W16): every M1 source has a coverage page naming licence and attribution."""
    registry = Registry.discover().public()
    assert set(registry.keys()) >= M1_SOURCES_HERE
    assert build.check_coverage(site, registry) == []
    for source in registry:
        page = (site / "coverage" / source.key / "index.html").read_text(encoding="utf-8")
        licence = source.config.licence
        for text in (licence.name, licence.attribution):
            assert html.escape(text, quote=False) in page, (source.key, text)
        # The takedown note is for the operator (module names, internal mechanics): the
        # public page says what a client sees instead.
        assert html.escape(licence.takedown, quote=False) not in page, source.key
        assert "withdrawn" in page, source.key
        assert f'href="{html.escape(licence.url)}"' in page, source.key
        assert html.escape(source.config.name, quote=False) in page
    index = (site / "coverage" / "index.html").read_text(encoding="utf-8")
    for source in registry:
        assert f'href="{source.key}/"' in index, source.key


def test_the_coverage_guide_shows_the_landing_pages_figures_and_chart(
    build: ModuleType, site: Path
) -> None:
    """One file of figures, two pages: what the landing page says is what the guide says."""
    page = (site / "coverage" / "index.html").read_text(encoding="utf-8")
    today = FIGURES.today
    for value in (today.documents, sum(FIGURES.texts.values()), today.tests, today.updates):
        assert number(value) in page, value
    for key in FIGURES.live:
        assert f"<td>{number(today.by_source[key])}</td>" in page, key
    assert portals_chart(FIGURES) in page, "the chart reaches the page as it was drawn"


def test_the_coverage_guide_keeps_the_documents_of_a_portal_that_is_switched_off(
    build: ModuleType,
) -> None:
    """They can still be read, so the totals and the rows agree. Only the day is left out."""
    live = {key: day for key, day in FIGURES.live.items() if key != "nl_op"}
    stopped = replace(FIGURES, live=live)
    assert build._totals(stopped) == build._totals(FIGURES)
    rows, before = (
        build._holdings(figures, Registry.discover()).splitlines() for figures in (stopped, FIGURES)
    )
    [(row, was)] = [pair for pair in zip(rows, before, strict=True) if pair[0] != pair[1]]
    assert "(nl_op.md)" in row
    assert row == was.replace("24&nbsp;December 2026", "")


def test_the_coverage_guide_has_the_charts_styles_in_the_light_theme(site: Path) -> None:
    page = (site / "coverage" / "index.html").read_text(encoding="utf-8")
    assert 'href="../assets/coverage.css"' in page
    styles = (site / "assets" / "coverage.css").read_text(encoding="utf-8")
    assert "--chart-bar: #" in styles and "--space-6:" in styles
    assert ".cov-stairs" in styles
    assert "\n.dark {" not in styles and "@font-face" not in styles


def test_the_coverage_check_fails_when_a_page_is_missing(
    build: ModuleType, site_copy: Path
) -> None:
    (site_copy / "coverage" / "nl_op" / "index.html").unlink()
    problems = build.check_coverage(site_copy, Registry.discover())
    assert any("nl_op" in problem and "no coverage page" in problem for problem in problems)


def test_the_coverage_check_fails_when_a_page_lacks_the_attribution_or_licence(
    build: ModuleType, site_copy: Path
) -> None:
    registry = Registry.discover()
    licence = registry.get("nl_bwb").config.licence
    page = site_copy / "coverage" / "nl_bwb" / "index.html"
    text = page.read_text(encoding="utf-8")
    page.write_text(text.replace(html.escape(licence.attribution, quote=False), "Bron: ?"))
    problems = build.check_coverage(site_copy, registry)
    assert any("nl_bwb" in p and "attribution" in p for p in problems), problems

    page.write_text(text.replace(html.escape(licence.name, quote=False), "some licence"))
    problems = build.check_coverage(site_copy, registry)
    assert any("nl_bwb" in p and "licence" in p for p in problems), problems


def test_a_source_added_later_gets_a_page(build: ModuleType, tmp_path: Path) -> None:
    """A new source.toml is enough: the page comes from the registry, not from the guides."""
    toy = load_source_package(TOY_SOURCE)
    registry = Registry([*Registry.discover(), toy])
    out = tmp_path / "site"
    build.build_site(out, registry=registry)
    assert build.check_coverage(out, registry) == []
    page = (out / "coverage" / toy.key / "index.html").read_text(encoding="utf-8")
    assert "Toy data, no attribution needed." in page


def test_a_source_that_only_keeps_copies_has_no_page(build: ModuleType, tmp_path: Path) -> None:
    """It publishes nothing, so a page about it would promise what nobody can get."""
    toy = load_source_package(TOY_SOURCE)
    hidden = replace(toy, config=toy.config.model_copy(update={"collect_only": True}))
    registry = Registry([*Registry.discover(), hidden])
    out = tmp_path / "site"
    build.build_site(out, registry=registry)
    pages = [path for path in out.rglob("*.html") if toy.key in path.read_text(encoding="utf-8")]
    assert pages == []
    page = out / "coverage" / toy.key / "index.html"
    assert not page.parent.exists()
    page.parent.mkdir()
    page.write_text("left over", encoding="utf-8")
    [problem] = build.check_coverage(out, registry)
    assert f"{toy.key} only keeps daily copies" in problem

    read = replace(hidden, config=hidden.config.model_copy(update={"read_copies": True}))
    registry = Registry([*Registry.discover(), read])
    shown = tmp_path / "shown"
    build.build_site(shown, registry=registry)
    assert build.check_coverage(shown, registry) == []
    assert (shown / "coverage" / toy.key / "index.html").exists()


def test_the_build_fails_when_the_check_fails(
    build: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = build.coverage_pages
    attribution = Registry.discover().get("nl_op").config.licence.attribution

    def broken_pages(registry: Registry) -> dict[str, str]:
        pages: dict[str, str] = original(registry)
        page = pages["docs/coverage/nl_op.md"]
        pages["docs/coverage/nl_op.md"] = page.replace(build._md(attribution), "Bron: ?")
        return pages

    monkeypatch.setattr(build, "coverage_pages", broken_pages)
    with pytest.raises(
        build.SiteCheckError, match=r"nl_op/index\.html: the page lacks the attribution"
    ):
        build.build_site(tmp_path / "site", registry=Registry.discover())
    assert not (tmp_path / "site").exists(), "a site that fails a check is not written"


def test_a_source_without_its_page_fails_the_build(
    build: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = build.coverage_pages

    def without_a_page(registry: Registry) -> dict[str, str]:
        pages: dict[str, str] = original(registry)
        del pages["docs/coverage/nl_op.md"]
        return pages

    monkeypatch.setattr(build, "coverage_pages", without_a_page)
    with pytest.raises(build.SiteCheckError, match="no coverage page for source nl_op"):
        build.build_site(tmp_path / "site", registry=Registry.discover())


def test_a_guide_linking_to_a_missing_page_fails_the_build(
    build: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "docs-site"
    shutil.copytree(SITE_SOURCE, source, ignore=shutil.ignore_patterns("site"))
    page = source / "docs" / "changes.md"
    page.write_text(page.read_text(encoding="utf-8") + "\n[gone](no-such-page.md)\n")
    monkeypatch.setattr(build, "SITE_SOURCE", source)
    # Zensical's strict mode stops on the warning about the link.
    with pytest.raises(subprocess.CalledProcessError):
        build.build_site(tmp_path / "site", registry=Registry.discover())


# --- Nothing from another host --------------------------------------------------------- #


class _Resources(HTMLParser):
    """The URLs a page loads by itself (not the links a reader may follow)."""

    def __init__(self) -> None:
        super().__init__()
        self.loaded: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if tag == "a":
            return
        for name in ("src", "href", "srcset", "poster", "data", "action"):
            value = values.get(name)
            if value:
                self.loaded.append(value)


def _pages(site: Path) -> list[Path]:
    return sorted(site.rglob("*.html"))


def test_no_guide_page_loads_anything_from_another_host(build: ModuleType, site: Path) -> None:
    assert build.check_no_external_resources(site) == []
    for page in _pages(site):
        text = page.read_text(encoding="utf-8")
        parser = _Resources()
        parser.feed(text)
        for url in parser.loaded:
            assert not re.match(r"(?i)^(?:[a-z]+:)?//", url), (page.name, url)
        for host in CDN_HOSTS:
            assert host not in "".join(parser.loaded), (page.name, host)


def test_the_external_resource_check_catches_a_cdn_script_and_a_web_font(
    build: ModuleType, site_copy: Path
) -> None:
    page = site_copy / "changes/index.html"
    page.write_text(
        page.read_text(encoding="utf-8").replace(
            "</head>",
            '<script src="https://unpkg.com/mermaid@12/dist/mermaid.min.js"></script></head>',
        )
    )
    css = next(site_copy.rglob("*.css"))
    css.write_text(
        css.read_text(encoding="utf-8")
        + '@import url("https://fonts.googleapis.com/css?family=Inter");'
    )
    problems = build.check_no_external_resources(site_copy)
    assert any("changes/index.html" in p and "unpkg.com" in p for p in problems), problems
    assert any(css.name in p and "fonts.googleapis.com" in p for p in problems), problems


# --- No inline script (issue #37) ------------------------------------------------------ #


class _Scripts(HTMLParser):
    """Each <script>'s attributes and body."""

    def __init__(self) -> None:
        super().__init__()
        self.scripts: list[tuple[dict[str, str | None], str]] = []
        self._open = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "script":
            self.scripts.append((dict(attrs), ""))
            self._open = True

    def handle_endtag(self, tag: str) -> None:
        if tag == "script":
            self._open = False

    def handle_data(self, data: str) -> None:
        if self._open:
            attrs, body = self.scripts[-1]
            self.scripts[-1] = (attrs, body + data)


def _scripts(page: Path) -> list[tuple[dict[str, str | None], str]]:
    parser = _Scripts()
    parser.feed(page.read_text(encoding="utf-8"))
    return parser.scripts


def test_no_guide_page_runs_an_inline_script(build: ModuleType, site: Path) -> None:
    assert build.check_no_inline_script(site) == []
    moved = sorted((site / build.INLINE_SCRIPTS).glob("*.js"))
    assert moved, "the theme's inline scripts are files of the site"
    for page in _pages(site):
        for attrs, body in _scripts(page):
            if attrs.get("type") == "application/json":
                continue  # the theme's configuration: data, which no browser runs
            assert attrs.get("src"), (page.name, body[:60])
            assert not body.strip(), page.name


def test_a_moved_script_keeps_its_text_and_place(build: ModuleType, site: Path) -> None:
    """Each page loads the theme's scripts from files, at the place the inline ones were,
    and a page in a folder reaches the same files by a relative path."""
    top = [src for a, _ in _scripts(site / "index.html") if (src := a.get("src"))]
    nested = [src for a, _ in _scripts(site / "coverage" / "index.html") if (src := a.get("src"))]
    assert [src for src in top if src.startswith(build.INLINE_SCRIPTS)], top
    assert [src for src in nested if src.startswith(f"../{build.INLINE_SCRIPTS}")], nested
    # The theme's palette script is the same on every page: one file serves them all.
    assert top[1] == nested[1].removeprefix("../")
    palette = (site / top[1]).read_text(encoding="utf-8")
    assert palette.startswith('var palette=__md_get("__palette")')
    # Still a classic, blocking script, so it runs before the page paints.
    for attrs, _ in _scripts(site / "index.html"):
        assert "async" not in attrs and "defer" not in attrs


def _inject(page: Path, html_text: str) -> None:
    page.write_text(page.read_text(encoding="utf-8").replace("</body>", f"{html_text}</body>"))


@pytest.mark.parametrize(
    ("injected", "problem"),
    [
        ("<script>fetch('/app/api/session')</script>", "an inline script"),
        ('<script type="module">import("/x.js")</script>', "an inline script"),
        ('<script type="importmap">{"imports": {}}</script>', "an inline script"),
        ("<button onclick=\"fetch('/app/api/keys')\">Go</button>", "event-handler attribute"),
        ('<body onload="go()">', "event-handler attribute"),
        ('<a href=" javascript:go()">Go</a>', "a javascript: URL"),
        ('<a href="java&#9;script:go()">Go</a>', "a javascript: URL"),
    ],
)
def test_the_inline_script_check_catches_what_the_policy_would_block(
    build: ModuleType, site_copy: Path, injected: str, problem: str
) -> None:
    _inject(site_copy / "changes/index.html", injected)
    problems = build.check_no_inline_script(site_copy)
    assert any("changes/index.html" in p and problem in p for p in problems), problems
    assert build.check_site(site_copy, Registry.discover()) != []


def test_the_inline_script_check_lets_data_blocks_and_empty_scripts_be(
    build: ModuleType, site_copy: Path
) -> None:
    _inject(
        site_copy / "changes/index.html",
        '<script type="application/ld+json">{"@type": "WebPage"}</script><script> </script>',
    )
    assert build.check_no_inline_script(site_copy) == []


def test_an_inline_script_a_theme_upgrade_adds_is_moved_into_a_file(
    build: ModuleType, site_copy: Path
) -> None:
    script = "document.body.dataset.upgraded = 'yes'"
    _inject(site_copy / "coverage" / "nl_op" / "index.html", f"<script>{script}</script>")
    _inject(site_copy / "changes/index.html", f'<script type="module">{script}</script>')
    assert build.check_no_inline_script(site_copy) != []

    assert build.move_inline_scripts(site_copy) == 2
    assert build.check_no_inline_script(site_copy) == []
    files = [p for p in (site_copy / build.INLINE_SCRIPTS).glob("*.js") if p.read_text() == script]
    assert len(files) == 1, "a script repeated on several pages is one file"
    name = files[0].name
    nl_op = (site_copy / "coverage" / "nl_op" / "index.html").read_text(encoding="utf-8")
    assert f'<script src="../../{build.INLINE_SCRIPTS}/{name}"></script>' in nl_op
    changes = (site_copy / "changes/index.html").read_text(encoding="utf-8")
    assert f'<script type="module" src="../{build.INLINE_SCRIPTS}/{name}"></script>' in changes
    # A second pass finds nothing left to move.
    assert build.move_inline_scripts(site_copy) == 0


def test_a_custom_element_named_like_script_is_left_in_the_page(
    build: ModuleType, site_copy: Path
) -> None:
    # `<script-x>` is not a script: the rewrite must not take it for one and carry the
    # page's HTML from there to the next real script off into a .js file.
    page = site_copy / "changes/index.html"
    _inject(page, "<script-x>kept</script-x><p>still here</p><script>var moved = 1</script>")
    build.move_inline_scripts(site_copy)
    text = page.read_text(encoding="utf-8")
    assert "<script-x>kept</script-x><p>still here</p>" in text
    assert build.check_no_inline_script(site_copy) == []


@pytest.mark.parametrize("flag", ["defer", "async"])
def test_a_classic_script_marked_defer_or_async_stays_inline_and_fails_the_check(
    build: ModuleType, site_copy: Path, flag: str
) -> None:
    # Inline, `defer` and `async` do nothing; on a moved script they would change when it
    # runs. So the build leaves it inline, and the check stops the build.
    page = site_copy / "changes/index.html"
    _inject(page, f"<script {flag}>var late = 1</script>")
    build.move_inline_scripts(site_copy)
    assert f"<script {flag}>var late = 1</script>" in page.read_text(encoding="utf-8")
    problems = build.check_no_inline_script(site_copy)
    assert any("changes/index.html" in p and "an inline script" in p for p in problems), problems


def test_a_script_the_build_cannot_move_fails_the_build(
    build: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An event handler written into a guide (or added by a theme) stops the build."""
    source = tmp_path / "docs-site"
    shutil.copytree(SITE_SOURCE, source, ignore=shutil.ignore_patterns("site", "__pycache__"))
    page = source / "docs" / "changes.md"
    page.write_text(
        page.read_text(encoding="utf-8") + '\n<button onclick="go()">Go</button>\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(build, "SITE_SOURCE", source)
    with pytest.raises(
        build.SiteCheckError, match=r"changes/index\.html: an event-handler attribute"
    ):
        build.build_site(tmp_path / "site", registry=Registry.discover())
    assert not (tmp_path / "site").exists()


def test_check_mode_fails_on_an_inline_script(
    build: ModuleType, site_copy: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`build.py --check` only checks: it moves nothing, so an inline script fails it."""
    assert build.main(["--check", str(site_copy)]) == 0
    _inject(site_copy / "changes/index.html", "<script>go()</script>")
    assert build.main(["--check", str(site_copy)]) == 1
    assert "an inline script" in capsys.readouterr().err


# --- The webhooks sample against W15's vector ------------------------------------------ #


def _w15_vector() -> dict[str, Any]:
    """The SPEC_* constants of W15's signing tests, read without importing them."""
    tree = ast.parse(W15_VECTORS.read_text(encoding="utf-8"))
    found: dict[str, Any] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
            if isinstance(target, ast.Name) and target.id.startswith("SPEC_"):
                found[target.id] = ast.literal_eval(node.value)
    return found


def test_the_sample_uses_w15s_test_vector(sample: ModuleType) -> None:
    vector = _w15_vector()
    example = sample.SPEC_EXAMPLE
    assert example.endpoint_id == vector["SPEC_ENDPOINT_ID"]
    assert example.public_key == vector["SPEC_PUBLIC_KEY"]
    assert example.headers == {
        "webhook-id": vector["SPEC_MESSAGE_ID"],
        "webhook-timestamp": str(vector["SPEC_TIMESTAMP"]),
        "webhook-signature": vector["SPEC_SIGNATURE"],
    }
    assert example.body == vector["SPEC_PAYLOAD"]


def test_the_sample_verifies_the_real_signature(sample: ModuleType) -> None:
    """Acceptance (W16): the guide's sample verifies a real signature from W15's vectors."""
    event = sample.check_spec_example()
    assert event == {
        "type": "contact.created",
        "timestamp": "2022-11-03T20:26:10.344522Z",
        "data": {"id": "1f81eb52-5198-4599-803e-771906343485"},
    }


def test_the_sample_refuses_a_tampered_body_another_endpoint_and_a_stale_delivery(
    sample: ModuleType,
) -> None:
    from standardwebhooks.webhooks import WebhookVerificationError

    example = sample.SPEC_EXAMPLE
    at_example_time: Callable[[Callable[[], Any]], Any] = sample.at_the_examples_time
    with pytest.raises(WebhookVerificationError):
        at_example_time(
            lambda: sample.verify_delivery(
                example.body.replace(b"contact", b"kontact"),
                example.headers,
                endpoint_id=example.endpoint_id,
                public_key=example.public_key,
            )
        )
    with pytest.raises(WebhookVerificationError):
        at_example_time(
            lambda: sample.verify_delivery(
                example.body,
                example.headers,
                endpoint_id="ep_someone_elses_watch",
                public_key=example.public_key,
            )
        )
    # Without the frozen clock the example is years old: the library refuses it.
    with pytest.raises(WebhookVerificationError, match="too old"):
        sample.verify_delivery(
            example.body,
            example.headers,
            endpoint_id=example.endpoint_id,
            public_key=example.public_key,
        )


def test_the_sample_runs_as_written() -> None:
    result = subprocess.run(  # noqa: S603  (the repository's own sample, by path)
        [sys.executable, str(SAMPLE)], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    assert "verified contact.created" in result.stdout
    assert "refused for another endpoint id" in result.stdout


def test_the_webhooks_guide_shows_the_sample_from_its_file(site: Path) -> None:
    page = (site / "webhooks/index.html").read_text(encoding="utf-8")
    text = html.unescape(re.sub(r"<[^>]+>", "", page))
    assert "def verify_delivery(" in text
    # The spec example comes from the sample file's own include, not the page's table.
    assert "def check_spec_example(" in text
    assert "WebhookAsymmetric(endpoint_id, [public_key])" in text
    vector = _w15_vector()
    assert vector["SPEC_SIGNATURE"] in text
    assert vector["SPEC_ENDPOINT_ID"] in text


# --- Served under /guides --------------------------------------------------------------- #


def _client(guides_dir: Path) -> TestClient:
    return TestClient(create_app(Settings(_env_file=None), guides_dir=guides_dir))


@pytest.mark.parametrize(
    ("page", "words"),
    [
        ("docs-site/docs/changes.md", [*ChangeKind]),
        ("docs-site/docs/webhooks.md", [*ChangeKind, *DocumentClass]),
        ("docs-site/docs/versions.md", [*DocumentClass, *ProvisionKind, *VersionState]),
        ("docs-site/docs/versions.md", [*ProvisionState]),
        ("docs/api.md", [*ChangeKind, *DocumentClass, *ProvisionKind, *VersionState]),
        ("docs/webhooks.md", [*ChangeKind, *DocumentClass]),
    ],
)
def test_the_guides_name_every_value_a_client_can_meet(page: str, words: list[str]) -> None:
    text = (ROOT / page).read_text("utf-8")
    assert [word for word in words if f"`{word}`" not in text] == []


def test_the_guides_say_what_to_do_with_a_new_kind_and_that_a_class_can_change() -> None:
    changes, webhooks = (
        " ".join((ROOT / "docs-site" / "docs" / page).read_text("utf-8").split())
        for page in ("changes.md", "webhooks.md")
    )
    for text in (changes, webhooks):
        assert "New kinds can be added" in text
        assert "can start or stop matching it" in text


def test_the_guide_has_the_three_sentences_about_a_source_with_only_its_current_text() -> None:
    """As the accepted note has them (docs/specs/270101-law-rules-and-guidance.md, answer 4)."""
    said = (
        "This source publishes its current text. `valid_from` is the day Constanto first read "
        "this version. `source_changed_on` is the day the source last changed it."
    )
    for page in ("docs-site/docs/versions.md", "docs/api.md"):
        assert said in " ".join((ROOT / page).read_text("utf-8").split()), page


def test_the_api_serves_the_guides(site: Path) -> None:
    client = _client(site)
    response = client.get("/guides", follow_redirects=False)
    assert response.status_code in {307, 308}
    assert response.headers["location"].endswith("/guides/")

    response = client.get("/guides/")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert response.headers["content-security-policy"] == GUIDES_CSP
    assert response.headers["x-content-type-options"] == "nosniff"
    for page in GUIDE_PAGES:
        assert client.get(f"/guides/{page}").status_code == 200, page


def test_a_guides_address_has_no_html_and_the_old_one_redirects(site: Path) -> None:
    """The owner's rule (2027-01-01): no `.html` in an address. Links made before then, in
    a bookmark or a client's own docs, still open the page."""
    client = _client(site)
    for page in GUIDE_PAGES:
        folder = page.removesuffix("index.html")
        assert client.get(f"/guides/{folder}", follow_redirects=False).status_code == 200, page
        olds = [page, f"{folder.removesuffix('/')}.html"] if folder else [page]
        for old in olds:
            response = client.get(f"/guides/{old}?h=x", follow_redirects=False)
            assert response.status_code == 301, old
            # No host or scheme: behind the TLS proxy the app would name `http`.
            assert response.headers["location"] == f"/guides/{folder}?h=x"
    for path in _pages(site):
        for link in re.findall(r'<a [^>]*href="([^"]*)"', path.read_text(encoding="utf-8")):
            assert ".html" not in link, (path, link)


def test_a_guides_address_without_its_last_slash_redirects(site: Path) -> None:
    response = _client(site).get("/guides/coverage/nl_bwb?h=x", follow_redirects=False)
    assert response.status_code == 307
    assert response.headers["location"] == "/guides/coverage/nl_bwb/?h=x"


def test_every_link_to_a_guide_in_the_product_opens_without_a_redirect(site: Path) -> None:
    """The landing pages and the web app link into the guides; the web app's link to the
    webhooks guide was a 404 until 2027-01-01."""
    files = [*(ROOT / "web" / "src").rglob("*.vue"), *(ROOT / "web" / "src").rglob("*.ts")]
    files += (ROOT / "src" / "lawc" / "api" / "landing").glob("*")
    links = {
        link
        for file in files
        if file.is_file()
        for link in re.findall(r"""["'](/guides/[^"'#?]*)""", file.read_text(encoding="utf-8"))
    }
    assert {"/guides/", "/guides/webhooks/", "/guides/provenance/"} <= links
    client = _client(site)
    for link in sorted(links):
        assert client.get(link, follow_redirects=False).status_code == 200, link


def test_every_resource_a_guide_page_loads_is_served(site: Path) -> None:
    client = _client(site)
    for page in _pages(site):
        relative = page.relative_to(site).as_posix()
        parser = _Resources()
        parser.feed(client.get(f"/guides/{relative}").text)
        base = f"/guides/{relative}"
        for url in parser.loaded:
            if url.startswith(("#", "data:")):
                continue
            target = client.build_request("GET", base).url.join(url)
            assert client.get(target.path).status_code == 200, (relative, url)


def _directives(csp: str) -> dict[str, list[str]]:
    return {part.split()[0]: part.split()[1:] for part in (p.strip() for p in csp.split(";"))}


def test_the_menus_current_page_is_readable_on_its_background(site: Path) -> None:
    """`assets/guides.css` gives the menu the theme's link blue, as its accent blue is too
    light. Read from the built styles, so a new version of the theme is measured too."""
    css = "".join(path.read_text("utf-8") for path in site.rglob("main.*.css"))
    values = dict(re.findall(r"(--md-[\w-]+):\s*(#[0-9a-f]{3,8}|var\(--md-[\w-]+\))", css))
    assert ".md-nav { --md-accent-fg-color: var(--md-typeset-a-color); }" in (
        site / "assets" / "guides.css"
    ).read_text("utf-8")
    for page in (site / "index.html", site / "authentication" / "index.html"):
        assert "assets/guides.css" in page.read_text("utf-8")

    def rgba(name: str) -> tuple[float, ...]:
        value = values[name]
        if value.startswith("var("):
            return rgba(value[4:-1])
        digits = value[1:] if len(value) > 5 else "".join(2 * digit for digit in value[1:])
        return tuple(int(digits[i : i + 2], 16) / 255 for i in range(0, len(digits), 2))

    def luminance(colour: tuple[float, ...]) -> float:
        linear = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in colour]
        return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]

    *tint, alpha = rgba("--md-accent-fg-color--transparent")
    behind = luminance(tuple(c * alpha + 1 - alpha for c in tint))
    text = luminance(rgba("--md-typeset-a-color")[:3])
    assert (behind + 0.05) / (text + 0.05) >= 4.5


def test_the_guides_run_no_inline_script(site: Path) -> None:
    """Issue #37: /guides shares an origin with /app, whose API a script could call with the
    subscriber's session; so the guides' policy runs no inline script of any kind."""
    response = _client(site).get("/guides/")
    csp = response.headers["content-security-policy"]
    directives = _directives(csp)
    assert directives["script-src"] == ["'self'"]
    # No directive that would let script run by another way (styles may be inline).
    assert not {"script-src-elem", "script-src-attr"} & directives.keys()
    for source in ("'unsafe-hashes'", "'unsafe-eval'", "'strict-dynamic'"):
        assert source not in csp, source


def test_the_guides_csp_allows_only_the_apis_own_origin() -> None:
    directives = _directives(GUIDES_CSP)
    for directive in ("default-src", "script-src", "style-src", "connect-src", "img-src"):
        assert "'self'" in directives[directive], directive
    for sources in directives.values():
        for source in sources:
            assert not re.search(r"(?i)//|^https?:$|^\*$", source), source
    assert directives["frame-ancestors"] == ["'none'"]


def test_a_missing_guide_page_is_a_404_problem(site: Path) -> None:
    response = _client(site).get("/guides/no-such-page.html")
    assert response.status_code == 404
    assert response.headers["content-type"] == "application/problem+json"
    body = response.json()
    assert body["type"] == "/problems/not-found"
    assert "/guides/" in body["detail"]


def test_without_a_build_the_app_starts_and_guides_say_how_to_build(tmp_path: Path) -> None:
    with _client(tmp_path / "not-built") as client:
        assert client.get("/healthz").status_code == 200
        for path in ("/guides", "/guides/", "/guides/index.html"):
            response = client.get(path)
            assert response.status_code == 404, path
            assert response.headers["content-type"] == "application/problem+json"
            assert "docs-site/build.py" in response.json()["detail"]


def test_the_default_guides_folder_is_in_the_package() -> None:
    package = ROOT / "src" / "lawc" / "api" / "guides"
    assert GUIDES_DIR.resolve() == package.resolve()


def test_a_guide_page_answers_only_get_and_head(site: Path) -> None:
    client = _client(site)
    assert client.head("/guides/").status_code == 200
    assert client.head("/guides/index.html", follow_redirects=False).status_code == 301
    for path in ("/guides/", "/guides/index.html"):
        assert client.post(path).status_code == 405, path
    response = client.post("/guides/provenance.html")
    assert response.json()["type"] == "/problems/method-not-allowed"


GUIDES_SOURCE = ROOT / "docs-site" / "docs"


def _guide(name: str) -> str:
    """A guide as one line of text, so that a line break is no difference."""
    return " ".join((GUIDES_SOURCE / name).read_text(encoding="utf-8").split())


def test_the_guides_say_some_sources_only_of_what_a_live_source_does() -> None:
    """Of anything else they say what a source can do: a reader would look for it in vain."""
    said = [
        found
        for path in sorted(GUIDES_SOURCE.glob("*.md"))
        for found in re.findall(r"[Ss]ome sources (?:\w+ ?){4}", _guide(path.name))
    ]
    assert said == ["Some sources publish a hash of ", "Some sources publish the last day "]


def test_the_guide_says_what_the_dates_of_a_source_without_versions_mean() -> None:
    assert (
        "For such a source: This source publishes its current text. `valid_from` is the day "
        "Constanto first read this version. `source_changed_on` is the day the source last "
        "changed it."
    ) in _guide("versions.md")


def test_the_guide_on_extent_holds_for_a_source_that_gives_none() -> None:
    assert "Each source has its own list" not in _guide("versions.md")
