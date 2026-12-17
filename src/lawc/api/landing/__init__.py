"""The landing page at `/` (docs/landing-page.md).

A static page in English or Dutch. `choose_language` picks the language from `?lang=`,
then from the browser's `Accept-Language`, and falls back to English. `PAGES` holds the
page rendered once per language from `page.html` and the words in `copy.py`. The route
itself, with its headers, is in `lawc.api.app`.
"""

from pathlib import Path
from string import Template
from typing import Final

from lawc.api.landing.copy import COPY, LANGUAGES, Language

__all__ = ["COPY", "LANGUAGES", "PAGES", "Language", "choose_language", "render"]

DEFAULT_LANGUAGE: Final[Language] = "en"
_TEMPLATE = Template((Path(__file__).resolve().parent / "page.html").read_text(encoding="utf-8"))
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


def _switch(language: Language) -> str:
    """The language switch: two plain links, the current one marked."""
    links = []
    for other in LANGUAGES:
        current = ' aria-current="true"' if other == language else ""
        links.append(
            f'<a href="/?lang={other}" lang="{other}" hreflang="{other}"{current}>'
            f'<span aria-hidden="true">{other.upper()}</span>'
            f'<span class="lp-sr">{_NAMES[other]}</span></a>'
        )
    return "".join(links)


def render(language: Language) -> str:
    """The page in `language`. Every value comes from `copy.py`, never from the request."""
    return _TEMPLATE.substitute(
        COPY[language], lang=language, arrow=_ARROW, switch=_switch(language)
    )


PAGES: Final[dict[Language, str]] = {language: render(language) for language in LANGUAGES}
