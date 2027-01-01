"""The landing page at `/` and the how-it-works page (docs/landing-page.md, plan W33).

Acceptance: `/` answers the page with links to `/docs`, `/guides` and `/app`, in English or
Dutch as §3 says, with the web app's headers and nothing from another host; every other
path answers as it did before the page existed. `/how-it-works` answers the same way, and
the two pages link to each other in the reader's language (section 6). The browser half
(the action's words after the session check, scripts off, axe, phone width) is
`web/e2e/landing.spec.ts`.

None of these tests needs the database: `/` and the paths checked beside it answer
before any query (a request without a cookie or key is refused before one).
"""

import re
import subprocess
import sys
from html.parser import HTMLParser
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from lawc.api.app import DOCS_CSP, GUIDES_CSP, STATIC_DIR, WEBAPP_CSP, create_app
from lawc.api.landing import (
    COPY,
    HOW_IT_WORKS_PAGES,
    LANGUAGES,
    PAGES,
    UPDATES_PAGES,
    choose_language,
)
from lawc.config import Settings

REPO = Path(__file__).resolve().parents[2]
SYSTEM = REPO / "brand" / "design-system"
LANDING_STATIC = STATIC_DIR / "landing"
ABSOLUTE_URL = re.compile(r"(?i)(?:https?:)?//[a-z0-9.-]+")
PROBLEM = "application/problem+json"


class _Page(HTMLParser):
    """The page's `<html lang>`, every URL-bearing attribute, inline scripts and styles,
    and the action link's attributes and text."""

    def __init__(self) -> None:
        super().__init__()
        self.lang: str | None = None
        self.urls: list[str] = []
        self.inline_scripts = 0
        self.inline_styles = 0
        self.action: dict[str, str | None] | None = None
        self.action_text = ""
        self._in_action = False
        self._in_script = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        found = dict(attrs)
        if tag == "html":
            self.lang = found.get("lang")
        if tag == "style" or "style" in found:
            self.inline_styles += 1
        if any(name.startswith("on") for name in found):
            self.inline_scripts += 1
        self._in_script = tag == "script" and "src" not in found
        for name in ("src", "href", "action", "srcset"):
            if found.get(name):
                self.urls.append(str(found[name]))
        if "data-account" in found:
            self.action = found
            self._in_action = True

    def handle_endtag(self, tag: str) -> None:
        self._in_script = False
        if tag == "a":
            self._in_action = False

    def handle_data(self, data: str) -> None:
        if self._in_script and data.strip():
            self.inline_scripts += 1
        if self._in_action:
            self.action_text += data


def _parse(html: str) -> _Page:
    page = _Page()
    page.feed(html)
    return page


@pytest.fixture
def built(tmp_path: Path) -> tuple[Path, Path]:
    """A built guides folder and a built web app, so their paths answer as in the image."""
    guides = tmp_path / "guides"
    guides.mkdir()
    (guides / "index.html").write_text("<!doctype html><title>Guides</title>")
    webapp = tmp_path / "webapp"
    (webapp / "assets").mkdir(parents=True)
    (webapp / "index.html").write_text("<!doctype html><title>App</title>")
    (webapp / "assets" / "app-1a2b.js").write_text("console.log('app')")
    return guides, webapp


@pytest.fixture
def client(built: tuple[Path, Path]) -> TestClient:
    guides, webapp = built
    return TestClient(create_app(Settings(_env_file=None), guides_dir=guides, webapp_dir=webapp))


# --- 1. The page and its links --------------------------------------------------------


def test_root_serves_the_landing_page_with_its_three_links(client: TestClient) -> None:
    response = client.get("/")
    assert response.status_code == 200
    assert response.headers["content-type"] == "text/html; charset=utf-8"
    page = _parse(response.text)
    assert {"/docs", "/guides/", "/app/"} <= set(page.urls)
    assert '<h1 id="hero-h">Dutch and EU law, as data</h1>' in response.text


def test_the_action_reads_sign_in_as_served_and_carries_the_signed_in_words(
    client: TestClient,
) -> None:
    """With scripts off the served words stand: "Sign in", to /app/. The script swaps in
    `data-signed-in` after the session check (the e2e spec covers that half)."""
    page = _parse(client.get("/").text)
    assert page.action is not None
    assert page.action["href"] == "/app/"
    assert page.action_text.strip() == "Sign in"
    assert page.action["data-signed-in"] == "Open your account"


def test_the_dutch_action_has_its_own_words(client: TestClient) -> None:
    page = _parse(client.get("/?lang=nl").text)
    assert page.action is not None
    assert page.action_text.strip() == "Inloggen"
    assert page.action["data-signed-in"] == "Open je account"


# --- 2. The language --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("query", "header", "expected"),
    [
        (None, None, "en"),
        (None, "", "en"),
        (None, "nl", "nl"),
        (None, "nl-NL,nl;q=0.9,en-US;q=0.8,en;q=0.7", "nl"),
        (None, "en-GB,en;q=0.9,nl;q=0.8", "en"),
        (None, "de-DE,de;q=0.9,nl;q=0.5,en;q=0.4", "nl"),
        (None, "de-DE,fr;q=0.8", "en"),
        (None, "*", "en"),
        (None, "en;q=0.2,nl;q=0.7", "nl"),
        (None, "nl;q=0,en;q=0.1", "en"),
        (None, "nl;q=0", "en"),
        (None, "en,nl", "en"),
        (None, "nl,en", "nl"),
        (None, "nl;q=abc", "en"),
        (None, "nl;q=7", "en"),
        (None, ";;;,,,=q", "en"),
        (None, "NL-be", "nl"),
        ("nl", "en-GB,en", "nl"),
        ("en", "nl", "en"),
        ("de", "nl", "nl"),
        ("NL", None, "en"),
        ("<script>", None, "en"),
    ],
)
def test_choose_language(query: str | None, header: str | None, expected: str) -> None:
    assert choose_language(query, header) == expected


@pytest.mark.parametrize(
    ("path", "header", "lang"),
    [
        ("/", None, "en"),
        ("/", "nl-NL,nl;q=0.9", "nl"),
        ("/", "x;;q==", "en"),
        ("/?lang=nl", "en-GB", "nl"),
        ("/?lang=en", "nl", "en"),
        ("/?lang=fr", None, "en"),
    ],
)
def test_every_answer_varies_by_language_and_says_which_it_is(
    client: TestClient, path: str, header: str | None, lang: str
) -> None:
    headers = {"Accept-Language": header} if header is not None else {}
    response = client.get(path, headers=headers)
    assert response.status_code == 200
    assert response.headers["vary"] == "Accept-Language"
    assert response.headers["content-language"] == lang
    assert _parse(response.text).lang == lang


@pytest.mark.parametrize(("path", "header", "lang"), [("/", None, "en"), ("/", "nl", "nl")])
def test_head_answers_like_get_without_a_body(
    client: TestClient, path: str, header: str | None, lang: str
) -> None:
    """Uptime checks and link previews send HEAD: the same status and headers as GET."""
    headers = {"Accept-Language": header} if header is not None else {}
    get = client.get(path, headers=headers)
    head = client.head(path, headers=headers)
    assert head.status_code == 200
    assert head.content == b""
    for name in (
        "content-type",
        "content-length",
        "content-language",
        "vary",
        "cache-control",
        "content-security-policy",
        "x-content-type-options",
        "referrer-policy",
    ):
        assert head.headers.get(name) == get.headers.get(name), name
    assert head.headers["content-language"] == lang


def test_a_visible_link_switches_to_each_language(client: TestClient) -> None:
    for language in LANGUAGES:
        html = client.get("/", headers={"Accept-Language": "de"}).text
        assert f'<a href="/?lang={language}" lang="{language}"' in html
    assert 'href="/?lang=en" lang="en" hreflang="en" aria-current="true"' in client.get("/").text
    nl = client.get("/?lang=nl").text
    assert 'href="/?lang=nl" lang="nl" hreflang="nl" aria-current="true"' in nl


def test_an_unknown_lang_is_never_reflected(client: TestClient) -> None:
    probe = "zz<b>probe</b>\"'"
    response = client.get("/", params={"lang": probe})
    assert response.status_code == 200
    assert "probe" not in response.text
    assert response.text == PAGES["en"]


def test_both_languages_have_the_same_words_to_fill(client: TestClient) -> None:
    assert COPY["en"].keys() == COPY["nl"].keys()
    for language in LANGUAGES:
        assert "$" not in PAGES[language], language


# --- 3. Headers and hosts ---------------------------------------------------------------


def test_root_sends_the_web_apps_headers(client: TestClient) -> None:
    headers = client.get("/").headers
    assert headers["content-security-policy"] == WEBAPP_CSP
    assert (
        "script-src 'self' https://static.cloudflareinsights.com;"
        in headers["content-security-policy"]
    )
    assert headers["x-content-type-options"] == "nosniff"
    assert headers["referrer-policy"] == "no-referrer"
    assert headers["cache-control"] == "no-cache"


def test_the_page_runs_no_inline_script_or_style(client: TestClient) -> None:
    for language in LANGUAGES:
        response = client.get(f"/?lang={language}")
        assert response.status_code == 200
        page = _parse(response.text)
        assert page.lang == language
        assert page.inline_scripts == 0, language
        assert page.inline_styles == 0, language


def test_the_page_and_its_files_load_nothing_from_another_host(client: TestClient) -> None:
    for language in LANGUAGES:
        page = _parse(client.get(f"/?lang={language}").text)
        # Two links leave the site: the example's official page and its licence. A link loads
        # nothing.
        outside = {COPY[language][key] for key in ("example_link", "example_licence_link")}
        assert outside <= set(page.urls)
        for url in set(page.urls) - outside:
            assert url.startswith(("/", "#")) and not url.startswith("//"), url
    texts = {
        name: (LANDING_STATIC / name).read_text(encoding="utf-8")
        for name in ("landing.css", "landing.js", "coverage.css", "coverage.js", "tokens.css")
    }
    for name, text in texts.items():
        assert not ABSOLUTE_URL.search(text), (name, ABSOLUTE_URL.search(text))


def test_every_file_the_page_names_is_served(client: TestClient) -> None:
    page = _parse(client.get("/").text)
    files = [url for url in page.urls if url.startswith("/static/")]
    assert len(files) == 3
    fonts = re.findall(r'url\("([^"]+)"\)', (LANDING_STATIC / "tokens.css").read_text())
    files += [f"/static/landing/{font}" for font in fonts]
    assert len(fonts) == 4
    for url in files:
        assert client.get(url).status_code == 200, url


def test_the_script_asks_only_the_existing_session_endpoint() -> None:
    script = (LANDING_STATIC / "landing.js").read_text()
    assert re.findall(r"fetch\(\s*'([^']+)'", script) == ["/app/api/session"]
    assert "csrf" not in script.lower()
    assert "localStorage" not in script and "cookie" not in script


# --- 4. The copies of the design system are current ------------------------------------


def test_the_token_copy_is_what_the_design_system_generates(tmp_path: Path) -> None:
    out = tmp_path / "tokens.css"
    subprocess.run(  # noqa: S603 - fixed arguments: this repository's own script
        [
            sys.executable,
            str(REPO / "scripts" / "design_preview.py"),
            str(SYSTEM),
            "--tokens-css",
            str(out),
            "--font-base",
            "fonts",
        ],
        check=True,
        capture_output=True,
    )
    assert (LANDING_STATIC / "tokens.css").read_text() == out.read_text(), (
        "Regenerate it: docs/landing-page.md §5"
    )


@pytest.mark.parametrize(("folder", "pattern"), [("fonts", "*.woff2"), ("licenses", "*-OFL.txt")])
def test_the_font_and_licence_copies_match_the_design_systems(folder: str, pattern: str) -> None:
    """The fonts, and the SIL Open Font License texts that must go with every copy of them
    (OFL 1.1 condition 2), both served from static/landing/fonts/."""
    source = sorted((SYSTEM / "project" / folder).glob(pattern))
    copied = sorted((LANDING_STATIC / "fonts").glob(pattern))
    assert source
    assert [f.name for f in copied] == [f.name for f in source]
    for original, copy in zip(source, copied, strict=True):
        assert copy.read_bytes() == original.read_bytes(), copy.name


def test_the_licences_are_served_beside_the_fonts(client: TestClient) -> None:
    for licence in sorted((SYSTEM / "project" / "licenses").glob("*-OFL.txt")):
        response = client.get(f"/static/landing/fonts/{licence.name}")
        assert response.status_code == 200, licence.name
        assert "SIL OPEN FONT LICENSE" in response.text.upper(), licence.name


# --- 5. Every other path answers as before ---------------------------------------------


@pytest.mark.parametrize(
    ("path", "status", "content_type", "csp"),
    [
        ("/docs", 200, "text/html; charset=utf-8", DOCS_CSP),
        ("/guides/", 200, "text/html; charset=utf-8", GUIDES_CSP),
        ("/app/", 200, "text/html; charset=utf-8", WEBAPP_CSP),
        ("/app/keys", 200, "text/html; charset=utf-8", WEBAPP_CSP),
        ("/app/assets/app-1a2b.js", 200, "text/javascript; charset=utf-8", WEBAPP_CSP),
        ("/app/api/session", 401, PROBLEM, None),
        ("/app/api", 404, PROBLEM, None),
        ("/v1/sources", 401, PROBLEM, None),
        ("/v1/openapi.json", 200, "application/json", None),
        ("/healthz", 200, "application/json", None),
        ("/metrics", 200, "text/plain; version=1.0.0; charset=utf-8", None),
        ("/problems/not-found", 200, "text/html; charset=utf-8", None),
        ("/static/docs.js", 200, "text/javascript; charset=utf-8", None),
        ("/no-such-page", 404, PROBLEM, None),
        ("/index.html", 404, PROBLEM, None),
    ],
)
def test_other_paths_answer_as_before(
    client: TestClient, path: str, status: int, content_type: str, csp: str | None
) -> None:
    response = client.get(path)
    assert response.status_code == status, path
    assert response.headers["content-type"] == content_type, path
    assert response.headers.get("content-security-policy") == csp, path
    assert "Dutch and EU law, as data" not in response.text, path


def test_an_unknown_path_still_gets_the_not_found_problem(client: TestClient) -> None:
    body = client.get("/no-such-page").json()
    assert body["type"].endswith("/problems/not-found")
    assert body["status"] == 404


def test_the_session_endpoint_still_refuses_without_a_session(client: TestClient) -> None:
    response = client.get("/app/api/session")
    assert response.json()["type"].endswith("/problems/not-signed-in")
    assert response.headers["cache-control"] == "no-store"


# --- 6. The how-it-works page -------------------------------------------------------------

HOW = "/how-it-works"


@pytest.mark.parametrize(
    ("language", "headline"),
    [
        ("en", "Official law, checked and kept current for you"),
        ("nl", "Officieel recht, gecontroleerd en actueel voor je"),
    ],
)
def test_the_how_it_works_page_answers_in_each_language(
    client: TestClient, language: str, headline: str
) -> None:
    response = client.get(HOW, params={"lang": language})
    assert response.status_code == 200
    assert response.headers["content-type"] == "text/html; charset=utf-8"
    assert response.headers["content-language"] == language
    assert response.headers["vary"] == "Accept-Language"
    assert f'<h1 id="hero-h">{headline}</h1>' in response.text
    page = _parse(response.text)
    assert page.lang == language
    assert {"/docs", "/guides/", "/app/"} <= set(page.urls)
    assert page.action is not None
    assert page.action["href"] == "/app/"


def test_the_how_it_works_page_follows_the_browser_and_never_reflects_lang(
    client: TestClient,
) -> None:
    assert (
        client.get(HOW, headers={"Accept-Language": "nl-NL,nl;q=0.9"}).text
        == (HOW_IT_WORKS_PAGES["nl"])
    )
    response = client.get(HOW, params={"lang": "zz<b>probe</b>"})
    assert "probe" not in response.text
    assert response.text == HOW_IT_WORKS_PAGES["en"]


def test_the_how_it_works_page_sends_the_landing_pages_headers(client: TestClient) -> None:
    get = client.get(HOW)
    head = client.head(HOW)
    assert head.status_code == 200
    assert head.content == b""
    assert get.headers["content-security-policy"] == WEBAPP_CSP
    assert get.headers["cache-control"] == "no-cache"
    for name in ("content-type", "content-length", "content-language", "vary", "cache-control"):
        assert head.headers.get(name) == get.headers.get(name), name


def test_the_how_it_works_page_runs_nothing_inline_and_loads_nothing_from_elsewhere(
    client: TestClient,
) -> None:
    for language in LANGUAGES:
        page = _parse(client.get(HOW, params={"lang": language}).text)
        assert page.inline_scripts == 0, language
        assert page.inline_styles == 0, language
        for url in page.urls:
            assert url.startswith(("/", "#")) and not url.startswith("//"), url
        for url in (u for u in page.urls if u.startswith("/static/")):
            assert client.get(url).status_code == 200, url


@pytest.mark.parametrize("language", LANGUAGES)
def test_the_pages_link_to_each_other_in_the_readers_language(
    client: TestClient, language: str
) -> None:
    """The landing page links to the new page twice (the top row, and under the hero's
    paragraph, which is the one phones see); the new page marks its own link as current,
    and its language switch stays on the page."""
    landing = client.get("/", params={"lang": language}).text
    assert landing.count(f'href="{HOW}?lang={language}"') == 2
    assert 'aria-current="page"' not in landing
    how = client.get(HOW, params={"lang": language}).text
    assert f'<a href="{HOW}?lang={language}" aria-current="page">' in how
    assert f'<a class="lp-name" href="/?lang={language}">' in how
    for other in LANGUAGES:
        assert f'<a href="{HOW}?lang={other}" lang="{other}"' in how


def test_the_how_it_works_page_has_every_word_and_does_not_name_ai() -> None:
    """The owner approved the words without naming AI (mockup 261221-how-it-works-page)."""
    for language in LANGUAGES:
        html = HOW_IT_WORKS_PAGES[language]
        assert "$" not in html, language
        text = re.sub(r"<[^>]+>", " ", html)
        assert not re.search(r"\bAI\b|\bKI\b|artificial|kunstmatig", text), language


# --- 7. The updates page --------------------------------------------------------------------

UPDATES = "/updates"


@pytest.mark.parametrize(
    ("language", "headline"),
    [
        ("en", "Dutch and EU law, and growing fast"),
        ("nl", "Nederlands en Europees recht, en het groeit snel"),
    ],
)
def test_the_updates_page_answers_in_each_language(
    client: TestClient, language: str, headline: str
) -> None:
    response = client.get(UPDATES, params={"lang": language})
    assert response.status_code == 200
    assert response.headers["content-type"] == "text/html; charset=utf-8"
    assert response.headers["content-language"] == language
    assert response.headers["vary"] == "Accept-Language"
    assert f'<h1 id="hero-h">{headline}</h1>' in response.text
    page = _parse(response.text)
    assert page.lang == language
    assert page.action is not None
    assert page.action["href"] == "/app/"
    assert page.inline_scripts == 0
    assert page.inline_styles == 0
    for url in page.urls:
        assert url.startswith(("/", "#")) and not url.startswith("//"), url
    files = [url for url in page.urls if url.startswith("/static/")]
    assert len(files) == 5
    for url in files:
        assert client.get(url).status_code == 200, url


def test_the_updates_page_follows_the_browser_and_never_reflects_lang(client: TestClient) -> None:
    dutch = client.get(UPDATES, headers={"Accept-Language": "nl-NL,nl;q=0.9"})
    assert dutch.text == UPDATES_PAGES["nl"]
    response = client.get(UPDATES, params={"lang": "zz<b>probe</b>"})
    assert response.text == UPDATES_PAGES["en"]


def test_the_updates_page_sends_the_landing_pages_headers(client: TestClient) -> None:
    get = client.get(UPDATES)
    head = client.head(UPDATES)
    assert head.status_code == 200
    assert head.content == b""
    assert get.headers["content-security-policy"] == WEBAPP_CSP
    assert get.headers["cache-control"] == "no-cache"
    for name in ("content-type", "content-length", "content-language", "vary", "cache-control"):
        assert head.headers.get(name) == get.headers.get(name), name


@pytest.mark.parametrize("language", LANGUAGES)
def test_the_updates_page_is_linked_from_the_others(client: TestClient, language: str) -> None:
    """The landing page links to it twice: the top row, and under "What we cover", which is
    the one phones see. The page marks its own link, and its switch stays on the page."""
    link = f'href="{UPDATES}?lang={language}"'
    assert client.get("/", params={"lang": language}).text.count(link) == 2
    assert client.get(HOW, params={"lang": language}).text.count(link) == 1
    updates = client.get(UPDATES, params={"lang": language}).text
    assert f'<a {link} aria-current="page">' in updates
    assert updates.count('aria-current="page"') == 1
    for other in LANGUAGES:
        assert f'<a href="{UPDATES}?lang={other}" lang="{other}"' in updates


# --- 8. The four sections at the bottom of the landing page -------------------------------------

FCA_NEW = (
    "Subject to compliance with Article 2, payment service providers shall be allowed not to "
    "apply strong customer authentication where the payer initiates a contactless electronic "
    "payment transaction identified by the payment service provider as posing a low level of risk."
)
FCA_OLD = (
    "payment service providers shall be allowed not to apply strong customer authentication, "
    "subject to compliance with the requirements laid down in Article 2, where the payer "
    "initiates a contactless electronic payment transaction provided that the following "
    "conditions are met: (a) the individual amount of the contactless electronic payment "
    "transaction does not exceed £100; and …"
)


def _without(html: str, tag: str) -> str:
    return re.sub(rf"<{tag}>.*?</{tag}>", "", html)


def _words(html: str) -> str:
    """The text a sighted reader sees: no hidden words, no tags, single spaces."""
    seen = re.sub(r'<span class="lp-sr">.*?</span>', "", html)
    return " ".join(re.sub(r"<[^>]+>", "", seen).split())


@pytest.mark.parametrize(
    ("language", "headings"),
    [
        (
            "en",
            [
                "Start here",
                "What you get",
                "What we cover",
                "What you can count on",
                "What the data looks like",
                "Who it's for",
                "What a change looks like",
            ],
        ),
        (
            "nl",
            [
                "Begin hier",
                "Wat je krijgt",
                "Wat we verzamelen",
                "Waar je op kunt rekenen",
                "Hoe de data eruitziet",
                "Voor wie",
                "Hoe een wijziging eruitziet",
            ],
        ),
    ],
)
def test_the_sections_stand_in_the_owners_order(
    client: TestClient, language: str, headings: list[str]
) -> None:
    html = client.get("/", params={"lang": language}).text
    assert re.findall(r"<h2 id=[^>]+>([^<]+)</h2>", html) == headings


@pytest.mark.parametrize(
    ("language", "names"),
    [
        ("en", {"ins": "Added", "del": "Removed", "mark": "Changed"}),
        ("nl", {"ins": "Toegevoegd", "del": "Vervallen", "mark": "Gewijzigd"}),
    ],
)
def test_the_example_shows_and_names_all_three_kinds_of_change(
    client: TestClient, language: str, names: dict[str, str]
) -> None:
    """The colours are not the only sign: each run opens with a hidden word for its kind."""
    html = client.get("/", params={"lang": language}).text
    for tag, name in names.items():
        runs = re.findall(rf"<{tag}>(.*?)</{tag}>", html)
        assert runs, tag
        assert all(run.startswith(f'<span class="lp-sr">{name}: </span>') for run in runs), tag


def test_the_english_example_holds_the_fcas_old_and_new_words() -> None:
    """FCA 2025/62, page 4. Without the removed words the text is the new article; with the
    old words in place of the added and replaced ones, it is the start of the old article."""
    example = COPY["en"]["example_text"]
    before = re.search(r"<q>(.*)</q>", COPY["en"]["example_before"])
    assert before is not None
    assert _words(_without(example, "del")) == FCA_NEW
    old = re.sub(r"<mark>.*?</mark>", before[1], _without(example, "ins"))
    assert _words(old) == FCA_OLD


@pytest.mark.parametrize(
    ("language", "source", "licence", "host"),
    [
        (
            "en",
            "Financial Conduct Authority (FCA)",
            "Open Government Licence v3.0",
            "https://api-handbook.fca.org.uk/",
        ),
        ("nl", "Nederlandse wetgeving (BWB)", "CC0 1.0", "https://wetten.overheid.nl/"),
    ],
)
def test_the_example_names_its_source_and_licence_and_links_to_the_official_page(
    client: TestClient, language: str, source: str, licence: str, host: str
) -> None:
    """The FCA's terms ask every copy to name it as the source (docs/landing-page.md §2.1)."""
    html = client.get("/", params={"lang": language}).text
    assert f"<dd>{source}</dd>" in html
    assert re.search(rf'<dd><a href="https://[^"]+">{re.escape(licence)}</a></dd>', html)
    assert re.search(rf'<dd><a href="{re.escape(host)}[^"]+">[^<]+</a></dd>', html)
