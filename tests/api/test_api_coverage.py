"""The figures and charts of the updates page (docs/landing-page.md §7).

The figures are held against the registry and against themselves; the drawing against the
figures, so no number on the page is typed by hand. What a browser adds (the reading under
the pointer, axe, phone width) is in `web/e2e/landing.spec.ts`.
"""

import json
import re
from dataclasses import replace
from datetime import timedelta
from itertools import pairwise
from pathlib import Path
from typing import Final

import pytest

from lawc.api.landing import COPY, LANGUAGES, PAGES, UPDATES_PAGES, Language, coverage
from lawc.api.landing.coverage import (
    FIGURES,
    Day,
    Figures,
    _axis,
    long_date,
    number,
    portals_chart,
    render_coverage,
)
from lawc.collectors.registry import Registry

TEXT: Final = re.compile(r"<[^>]+>")


def _text(html: str) -> str:
    return " ".join(TEXT.sub(" ", html).replace("&nbsp;", " ").split())


# --- The figures ------------------------------------------------------------------------- #


def test_every_portal_that_the_page_calls_live_is_a_source_and_not_the_planned_one() -> None:
    """Not that it is switched on: that would hold up the pull request that switches a
    source off (docs/operations.md §6). The next recount takes it off the page."""
    registry = Registry.discover()
    countries = set()
    for key in FIGURES.live:
        config = registry.get(key).config
        assert not config.collect_only, f"{key} only keeps copies"
        countries.add(config.about.country)
    assert COPY["en"]["coverage_planned_country"] not in countries


def test_the_days_run_without_a_gap_to_the_day_of_the_count() -> None:
    days = [day.day for day in FIGURES.days]
    assert all(after - before == timedelta(days=1) for before, after in pairwise(days))
    assert days[-1] == FIGURES.counted


def test_each_portal_on_the_page_has_documents_texts_kinds_and_its_words() -> None:
    for key in FIGURES.held:
        assert FIGURES.today.by_source[key] > 0, key
        assert FIGURES.texts[key] >= FIGURES.today.by_source[key], key
        assert FIGURES.kinds[key] > 0, key
        for language in LANGUAGES:
            assert {f"portal_{key}", f"portal_{key}_short"} <= COPY[language].keys(), key


def test_the_languages_on_the_page_are_the_sources_languages() -> None:
    registry = Registry.discover()
    held = {name for key in FIGURES.held for name in registry.get(key).config.about.languages}
    assert COPY["en"]["coverage_languages"] == f"{len(held)} languages"
    assert COPY["nl"]["coverage_languages"] == f"{len(held)} talen"
    for name in held:
        assert name in COPY["en"]["coverage_languages_text"], name


# --- The page ------------------------------------------------------------------------- #


@pytest.mark.parametrize("language", LANGUAGES)
def test_the_figures_are_on_the_updates_page_and_not_on_the_landing_page(
    language: Language,
) -> None:
    """The owner's call, 2027-01-01: the landing page stays short and links to them."""
    assert render_coverage(language) in UPDATES_PAGES[language]
    assert UPDATES_PAGES[language].count("<h1") == 1
    assert "cov" not in re.findall(r'class="(\w+)', PAGES[language])
    assert "/static/landing/coverage" not in PAGES[language]


@pytest.mark.parametrize("language", LANGUAGES)
def test_every_figure_is_on_the_page_in_the_languages_own_notation(language: Language) -> None:
    text = _text(render_coverage(language))
    today = FIGURES.today
    for value in (
        today.documents,
        *today.by_source.values(),
        sum(FIGURES.texts.values()),
        sum(FIGURES.kinds.values()),
        today.fields,
        today.checks,
        today.tests,
        today.updates,
    ):
        assert re.search(rf"(?<![\d.,]){re.escape(number(value, language))}(?![\d])", text), value
    assert long_date(FIGURES.counted, language) in text
    other = "." if language == "en" else ","
    assert not re.search(rf"\d{re.escape(other)}\d\d\d\b", text), "the other language's notation"
    assert "{" not in text and "$" not in text


def test_the_table_has_a_row_for_each_day_with_its_reading() -> None:
    html = render_coverage("en")
    readings = re.findall(r'<tr data-read="([^"]+)">', html)
    assert len(readings) == len(FIGURES.days)
    for day, reading in zip(FIGURES.days, readings, strict=True):
        assert reading.startswith(f"{long_date(day.day)}: {number(day.documents)} documents")


@pytest.mark.parametrize(
    ("language", "country", "planned"),
    [("en", "United Kingdom", "planned"), ("nl", "Verenigd Koninkrijk", "gepland")],
)
def test_the_planned_portal_is_named_without_a_date(
    language: Language, country: str, planned: str
) -> None:
    chart = portals_chart(FIGURES, language)
    assert f"{country} {planned}" in _text(chart)
    assert f'aria-label="{COPY[language]["coverage_portals"]}: {len(FIGURES.live)} ' in chart


def test_the_section_says_document_and_text_and_claims_no_completeness() -> None:
    """The owner's rules: no promise of completeness, and not how we collect, or with what."""
    banned = re.compile(r"\b(?:complete|all laws|every law|AI|scrap\w*|compleet|alle wetten)\b")
    for language in LANGUAGES:
        assert not banned.search(_text(render_coverage(language))), language


def test_the_checks_are_run_not_always_passed() -> None:
    """A day that fails a check is held, and the owner may still release it after a review."""
    text = _text(render_coverage("en"))
    assert "run on each day's collection" in text
    assert "passed by" not in text


# --- Drawing other figures ---------------------------------------------------------------- #


def _later(days: int) -> Figures:
    """The same figures, `days` later, with a day on which documents were withdrawn."""
    last = FIGURES.today
    added = [replace(last, day=last.day + timedelta(days=n)) for n in range(1, days + 1)]
    fewer = {key: value - 400 for key, value in last.by_source.items()}
    added[-1] = replace(added[-1], by_source=fewer)
    return replace(FIGURES, counted=added[-1].day, days=(*FIGURES.days, *added))


def test_a_longer_history_still_fits_and_a_total_may_go_down() -> None:
    """In months the first steps are at the left edge: their names go under the line."""
    figures = _later(120)
    chart = portals_chart(figures)
    assert chart.count("cov-after") > 0
    assert number(figures.today.documents) in render_coverage("en", figures)
    assert figures.today.documents < FIGURES.today.documents
    for value in re.findall(r'\b(?:x|y|cx|cy)="(-?[\d.]+)%"', render_coverage("en", figures)):
        assert 0 <= float(value) <= 100


def _with_a_fourth(documents: int, *, live: bool = True) -> Figures:
    """The file's figures after a recount that also found `documents` of a new portal."""
    data = json.loads(
        (Path(coverage.__file__).parent / "coverage_figures.json").read_text(encoding="utf-8")
    )
    if live:
        data["live"]["uk_x"] = data["days"][-1]["day"]
    if documents:
        data["days"][-1]["documents"]["uk_x"] = documents
        data["texts"]["uk_x"] = documents
        data["kinds"]["uk_x"] = 1
    return Figures.read(data)


def test_a_fourth_portal_needs_its_own_words(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(coverage, "_TONES", ("ink", "soft", "bar", "fourth"))
    with pytest.raises(KeyError, match="portal_uk_x"):
        render_coverage("en", _with_a_fourth(1_000))


def test_a_fourth_portal_needs_its_own_tone(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("portal_uk_x", "portal_uk_x_short"):
        monkeypatch.setitem(COPY["en"], name, "UK law")
    figures = _with_a_fourth(1_000)
    with pytest.raises(ValueError, match="zip"):
        render_coverage("en", figures)
    with pytest.raises(ValueError, match="zip"):
        coverage._documents_chart(figures, "en")
    monkeypatch.setattr(coverage, "_TONES", ("ink", "soft", "bar", "fourth"))
    assert "UK law" in render_coverage("en", figures)


@pytest.mark.parametrize("figures", [_with_a_fourth(60_000, live=False), _with_a_fourth(0)])
def test_a_portal_waits_until_it_is_switched_on_and_has_documents(figures: Figures) -> None:
    """Filled but not switched on, or switched on with nothing published yet: the recount
    records it, and the page is the same as without it."""
    assert figures == FIGURES


def _without(*stopped: str) -> Figures:
    """The file's figures after a recount that found these portals switched off."""
    data = json.loads(
        (Path(coverage.__file__).parent / "coverage_figures.json").read_text(encoding="utf-8")
    )
    return Figures.read(data | {"off": list(stopped)})


@pytest.mark.parametrize("language", LANGUAGES)
@pytest.mark.parametrize("stopped", ["nl_bwb", "nl_op", "eu_cellar"])
def test_a_portal_that_is_switched_off_is_no_longer_called_live(
    stopped: str, language: Language
) -> None:
    """The owner's call, 2027-01-01: the page promotes, so the portal leaves it in silence.
    Its documents are still served, so they still count (docs/landing-page.md §7)."""
    figures, words = _without(stopped), COPY[language]
    assert list(figures.live) == [key for key in FIGURES.live if key != stopped]
    assert figures.today.portals == 2
    stairs = portals_chart(figures, language)
    assert words[f"portal_{stopped}"] not in stairs
    assert words[f"portal_{stopped}_short"] not in stairs
    assert stairs.count('class="cov-point"') == 2

    html = render_coverage(language, figures)
    [note] = re.findall(r"<p class=\"cov-note\" data-cov-note>(.*?)</p>", html)
    assert words[f"portal_{stopped}_short"] not in note
    assert html.count('class="cov-pin"') == 2
    assert {"en": "Two official portals", "nl": "Twee officiële portalen"}[language] in html
    assert all(day.portals <= 2 for day in figures.days), "no day reads '3 of 2 portals live'"


def test_the_documents_of_a_portal_that_is_switched_off_still_count() -> None:
    figures = _without("nl_op")
    assert figures.held == FIGURES.held
    assert [day.by_source for day in figures.days] == [day.by_source for day in FIGURES.days]
    assert (figures.texts, figures.kinds) == (FIGURES.texts, FIGURES.kinds)
    html = render_coverage("en", figures)
    assert html.count('class="cov-layer ') == 3
    assert html.count('class="cov-key ') == 3
    assert number(FIGURES.today.documents) in html


def test_the_names_beside_the_chart_never_overlap(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("portal_uk_x", "portal_uk_x_short"):
        monkeypatch.setitem(COPY["en"], name, "UK law")
    monkeypatch.setattr(coverage, "_TONES", ("ink", "soft", "bar", "fourth"))
    for documents in (1, 1_000, 8_000, 600_000):
        chart = coverage._documents_chart(_with_a_fourth(documents), "en")
        ys = [
            float(y) for y in re.findall(r'class="cov-strong cov-end" x="100%" y="([\d.]+)%', chart)
        ]
        assert len(ys) == 4
        assert all(low - high >= 11.99 for low, high in pairwise(ys)), (documents, ys)
        assert min(ys) >= 0 and max(ys) <= 100, (documents, ys)


@pytest.mark.parametrize(
    ("heights", "placed"),
    [([80, 50, 20], [80, 50, 20]), ([60, 30, 28], [60, 30, 18]), ([30, 9, 4], [30, 12, 0])],
)
def test_labels_move_only_when_they_are_too_close(
    heights: list[float], placed: list[float]
) -> None:
    assert coverage._apart(heights, 12) == placed


@pytest.mark.parametrize(
    ("highest", "lines"),
    [
        (182_383, (50_000, 100_000, 150_000, 200_000)),
        (200_000, (50_000, 100_000, 150_000, 200_000)),
        (200_001, (100_000, 200_000, 300_000)),
        (1_000_000, (250_000, 500_000, 750_000, 1_000_000)),
        (41, (20, 40, 60)),
    ],
)
def test_the_axis_has_round_lines_that_hold_the_highest_day(
    highest: int, lines: tuple[int, ...]
) -> None:
    assert _axis(highest) == lines


def test_a_day_adds_up_its_sources() -> None:
    day = Day(FIGURES.counted, {"a": 2, "b": 3}, 1, 1, 1, 1, 1)
    assert day.documents == 5
