"""The landing page at `/`, the how-it-works page at `/how-it-works` and the updates page at
`/updates` (docs/landing-page.md).

Static pages in English or Dutch. `choose_language` picks the language from `?lang=`,
then from the browser's `Accept-Language`, and falls back to English. `PAGES` holds the
landing page, `HOW_IT_WORKS_PAGES` the how-it-works page and `UPDATES_PAGES` the updates page,
each rendered once per language from its template (`page.html`, `how.html`, `updates.html`,
which share `top.html` and `foot.html`) and the words in `copy.py`. The routes, with their
headers, are in `lawc.api.app`.
"""

from pathlib import Path
from string import Template
from typing import Final

from lawc.api.landing.copy import COPY, LANGUAGES, Language
from lawc.api.landing.coverage import render_coverage
from lawc.product import PRODUCT

__all__ = [
    "COPY",
    "HOW_IT_WORKS_PAGES",
    "HOW_IT_WORKS_PATH",
    "LANGUAGES",
    "PAGES",
    "UPDATES_PAGES",
    "UPDATES_PATH",
    "Language",
    "choose_language",
    "render",
]

DEFAULT_LANGUAGE: Final[Language] = "en"
HOW_IT_WORKS_PATH: Final = "/how-it-works"
UPDATES_PATH: Final = "/updates"
_HERE = Path(__file__).resolve().parent


def _template(name: str) -> Template:
    return Template((_HERE / name).read_text(encoding="utf-8"))


_LANDING = _template("page.html")
_HOW_IT_WORKS = _template("how.html")
_UPDATES = _template("updates.html")
_TOP = _template("top.html")
_FOOT = _template("foot.html")
_ARROW = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M5 12h14M13 6l6 6-6 6"/></svg>'
_NAMES: Final[dict[Language, str]] = {"en": "English", "nl": "Nederlands"}
# A browser sends a handful of entries; past this many, the rest are not read.
_MAX_ENTRIES = 32


def _as_language(value: str) -> Language | None:
    """`value` as one of the page's languages, or None. (`Language` is a closed set.)"""
    for language in LANGUAGES:
        if value == language:
            return language
    return None


def _quality(parameters: str) -> float | None:
    """The `q` of one Accept-Language entry: 1 when absent, None when malformed."""
    for parameter in parameters.split(";"):
        name, _, value = parameter.strip().partition("=")
        if name.strip().lower() == "q":
            try:
                quality = float(value.strip())
            except ValueError:
                return None
            return quality if 0 <= quality <= 1 else None
    return 1.0


def choose_language(query: str | None, accept_language: str | None) -> Language:
    """The language to serve: `?lang=` when it names one, else the first of English and
    Dutch by the header's `q` values (earlier wins a tie), else English.

    An entry with `q=0`, a malformed `q`, or a tag naming neither language is skipped, so
    a missing, malformed or unrelated header gives English.
    """
    chosen = _as_language(query or "")
    if chosen is not None:
        return chosen
    best: Language = DEFAULT_LANGUAGE
    best_quality = 0.0
    for entry in (accept_language or "").split(",")[:_MAX_ENTRIES]:
        tag, _, parameters = entry.strip().partition(";")
        language = _as_language(tag.strip().lower().split("-", 1)[0])
        quality = _quality(parameters)
        if language is not None and quality is not None and quality > best_quality:
            best, best_quality = language, quality
    return best


def _switch(language: Language, path: str) -> str:
    """The language switch: two plain links to `path`, the current one marked."""
    links = []
    for other in LANGUAGES:
        current = ' aria-current="true"' if other == language else ""
        links.append(
            f'<a href="{path}?lang={other}" lang="{other}" hreflang="{other}"{current}>'
            f'<span aria-hidden="true">{other.upper()}</span>'
            f'<span class="lp-sr">{_NAMES[other]}</span></a>'
        )
    return "".join(links)


def render(language: Language, path: str = "/") -> str:
    """The page at `path` (`/`, `HOW_IT_WORKS_PATH` or `UPDATES_PATH`) in `language`. Every
    value comes from `copy.py` and the counted figures, never from the request."""
    words = COPY[language]
    current = ' aria-current="page"'
    top = _TOP.substitute(
        words,
        name=PRODUCT,
        lang=language,
        switch=_switch(language, path),
        how_current=current if path == HOW_IT_WORKS_PATH else "",
        updates_current=current if path == UPDATES_PATH else "",
    )
    foot = _FOOT.substitute(words)
    if path == HOW_IT_WORKS_PATH:
        return _HOW_IT_WORKS.substitute(words, lang=language, arrow=_ARROW, top=top, foot=foot)
    if path == UPDATES_PATH:
        coverage = render_coverage(language)
        return _UPDATES.substitute(words, lang=language, top=top, foot=foot, coverage=coverage)
    return _LANDING.substitute(words, lang=language, arrow=_ARROW, top=top, foot=foot)


PAGES: Final[dict[Language, str]] = {language: render(language) for language in LANGUAGES}
HOW_IT_WORKS_PAGES: Final[dict[Language, str]] = {
    language: render(language, HOW_IT_WORKS_PATH) for language in LANGUAGES
}
UPDATES_PAGES: Final[dict[Language, str]] = {
    language: render(language, UPDATES_PATH) for language in LANGUAGES
}
