"""The updates page's figures and charts: how much Constanto holds and how fast it grows
(docs/landing-page.md §7).

Every number comes from `coverage_figures.json`, which `scripts/coverage_figures.py` counts;
every word comes from `copy.py` (the `coverage_` and `portal_` keys). The page at `/updates`
shows all of it, and the coverage guide (`docs-site/build.py`) the portals chart and the
same figures as tables.

The server draws the charts as SVG. Positions are in percent and text is in pixels, so a
chart fills any width with its text at one size, and needs no script. The shapes are paths in
a 1000 by 1000 box that stretches with the chart.
"""

import json
import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from html import escape
from pathlib import Path
from string import Template
from typing import Any, Final

from lawc.api.landing.copy import COPY, Language

__all__ = ["FIGURES", "Day", "Figures", "long_date", "number", "portals_chart", "render_coverage"]

_HERE = Path(__file__).resolve().parent
_SECTION = Template((_HERE / "coverage.html").read_text(encoding="utf-8"))
_MONTHS: Final[dict[Language, tuple[str, ...]]] = {
    "en": (
        "January", "February", "March", "April", "May", "June",
        "July", "August", "September", "October", "November", "December",
    ),
    "nl": (
        "januari", "februari", "maart", "april", "mei", "juni",
        "juli", "augustus", "september", "oktober", "november", "december",
    ),
}  # fmt: skip
_COUNTED: Final[dict[Language, tuple[str, ...]]] = {
    "en": ("No", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine"),
    "nl": ("Geen", "Eén", "Twee", "Drie", "Vier", "Vijf", "Zes", "Zeven", "Acht", "Negen"),
}
# The tones of the documents chart, in the order of `Figures.held`. Each one reads
# against its neighbour and against the card in both themes, so a fourth portal needs a
# fourth tone from the design system first.
_TONES: Final = ("ink", "soft", "bar")
# Words with values of their own, which the function that draws them fills in.
_PER_CHART: Final = frozenset(
    {"coverage_documents_label", "coverage_portals_label", "coverage_reading"}
    | {f"coverage_{name}_text" for name in ("fields", "checks", "tests", "updates")}
)
# The width of the portals chart's drawing where its labels are tightest: a 375px phone for
# the short names, and the narrowest card that shows the long ones (coverage.css).
_NARROW, _WIDE = 219, 416
# The height of a portal's name and its number beside the documents chart (coverage.css), in
# percent of that chart.
_LABEL: Final = 12


@dataclass(frozen=True, slots=True)
class Day:
    """What Constanto held at the end of one Amsterdam day."""

    day: date
    by_source: dict[str, int]
    portals: int
    fields: int
    checks: int
    tests: int
    updates: int

    @property
    def documents(self) -> int:
        return sum(self.by_source.values())


@dataclass(frozen=True, slots=True)
class Figures:
    counted: date
    held: dict[str, date]
    """The portals whose documents the page counts, and the day each first went live."""
    live: dict[str, date]
    """Those that were switched on at the count. The page names only these as portals."""
    texts: dict[str, int]
    kinds: dict[str, int]
    days: tuple[Day, ...]

    @property
    def first(self) -> Day:
        return self.days[0]

    @property
    def today(self) -> Day:
        return self.days[-1]

    def position(self, day: date) -> float:
        """Where `day` is on the time axis, in percent."""
        return 100 * (day - self.first.day).days / (self.today.day - self.first.day).days

    @classmethod
    def read(cls, data: dict[str, Any]) -> "Figures":
        """The file's figures for the portals the page shows: switched on, with documents to
        show. One that is still being filled, or has published nothing yet, waits. One that
        was switched off since is no longer live, and its documents, still served, count."""
        documents = data["days"][-1]["documents"]
        started = {key: date.fromisoformat(day) for key, day in data["live"].items()}
        held = {
            key: day
            for key, day in sorted(started.items(), key=lambda item: item[1])
            if documents.get(key)
        }
        live = {key: day for key, day in held.items() if key not in data["off"]}

        def shown(by_source: dict[str, int]) -> dict[str, int]:
            return {key: value for key, value in by_source.items() if key in held}

        days = []
        for row in data["days"]:
            day = date.fromisoformat(row["day"])
            days.append(
                Day(
                    day=day,
                    by_source=shown(row["documents"]),
                    portals=sum(since <= day for since in live.values()),
                    fields=row["fields"],
                    checks=row["checks"],
                    tests=row["tests"],
                    updates=row["updates"],
                )
            )
        return cls(
            counted=datetime.fromisoformat(data["counted_at"]).date(),
            held=held,
            live=live,
            texts=shown(data["texts"]),
            kinds=shown(data["kinds"]),
            days=tuple(days),
        )


FIGURES: Final = Figures.read(
    json.loads((_HERE / "coverage_figures.json").read_text(encoding="utf-8"))
)


def number(value: int, language: Language = "en") -> str:
    text = f"{value:,}"
    return text if language == "en" else text.replace(",", ".")


def long_date(day: date, language: Language = "en", *, year: bool = True) -> str:
    text = f"{day.day} {_MONTHS[language][day.month - 1]}"
    return f"{text} {day.year}" if year else text


def _short_date(day: date, language: Language) -> str:
    return f"{day.day} {_MONTHS[language][day.month - 1][:3]}"


# --- Drawing ------------------------------------------------------------------------------ #


def _percent(value: float) -> str:
    return f"{value:.2f}".rstrip("0").rstrip(".") + "%"


def _steps(xs: Sequence[float], ys: Sequence[float]) -> str:
    """A step line, in percent: each day's value holds until the next day."""
    start = f"M{10 * xs[0]:.1f} {10 * ys[0]:.1f}"
    rest = zip(xs[1:], ys[1:], strict=True)
    return start + "".join(f"H{10 * x:.1f}V{10 * y:.1f}" for x, y in rest)


def _area(xs: Sequence[float], top: Sequence[float], floor: Sequence[float]) -> str:
    """The shape between two step lines: along the top, and back along the floor."""
    back = f"V{10 * floor[-1]:.1f}" + "".join(
        f"V{10 * y:.1f}H{10 * x:.1f}"
        for x, y in reversed(list(zip(xs[:-1], floor[:-1], strict=True)))
    )
    return f"{_steps(xs, top)}{back}Z"


def _stretched(paths: str) -> str:
    """Paths in percent, stretched to the whole chart."""
    return (
        '<svg viewBox="0 0 1000 1000" preserveAspectRatio="none" width="100%" height="100%">'
        f"{paths}</svg>"
    )


def _axis(highest: int) -> tuple[int, ...]:
    """Round values for the lines of a chart that starts at 0: four or fewer."""
    rough = highest / 4
    size = 10 ** math.floor(math.log10(rough))
    step = next(int(m * size) for m in (1, 2, 2.5, 5, 10) if m * size >= rough)
    return tuple(range(step, step * math.ceil(highest / step) + 1, step))


def _line(name: str, y: float) -> str:
    return f'<line class="{name}" x1="0" x2="100%" y1="{_percent(y)}" y2="{_percent(y)}"/>'


def _text(name: str, x: float, y: float, text: str) -> str:
    return f'<text class="{name}" x="{_percent(x)}" y="{_percent(y)}">{text}</text>'


def _apart(ys: Sequence[float], gap: float) -> list[float]:
    """Heights from the lowest label to the highest, moved as little as keeps them `gap` apart
    and inside the chart."""
    placed: list[float] = []
    for y in ys:
        placed.append(min(y, placed[-1] - gap) if placed else y)
    highest = 0.0
    for index in reversed(range(len(placed))):
        placed[index] = max(placed[index], highest)
        highest = placed[index] + gap
    return placed


def _time_axis(figures: Figures, language: Language) -> str:
    first, last = (_short_date(d.day, language) for d in (figures.first, figures.today))
    return (
        _line("cov-base", 100) + _text("cov-from", 0, 100, first) + _text("cov-to", 100, 100, last)
    )


def _documents_chart(figures: Figures, language: Language) -> str:
    """Documents per day, one layer per portal, and a numbered pin where each live one
    went live."""
    words = COPY[language]
    axis = _axis(max(day.documents for day in figures.days))
    xs = [figures.position(day.day) for day in figures.days]

    def y(value: float) -> float:
        return 100 - 100 * value / axis[-1]

    floor = [0] * len(figures.days)
    layers = names = pins = ""
    middles = []
    for tone, key in zip(_TONES, figures.held, strict=True):
        top = [
            low + day.by_source.get(key, 0) for low, day in zip(floor, figures.days, strict=True)
        ]
        shape = _area(xs, [y(v) for v in top], [y(v) for v in floor])
        layers += f'<path class="cov-layer cov-layer--{tone}" d="{shape}"/>'
        middles.append(y((floor[-1] + top[-1]) / 2))
        floor = top
    for index, since in enumerate(figures.live.values(), start=1):
        total = next(day.documents for day in figures.days if day.day == since)
        at = f'x="{_percent(figures.position(since))}" y="{_percent(y(total))}"'
        pins += (
            f'<svg class="cov-pin" {at}>'
            f'<line y2="-10"/><circle cy="-20" r="11"/><text y="-15.5">{index}</text></svg>'
        )
    for key, at_y in zip(figures.held, _apart(middles, _LABEL), strict=True):
        held = number(figures.today.by_source[key], language)
        names += _text("cov-strong cov-end", 100, at_y, words[f"portal_{key}_short"])
        names += _text("cov-end cov-end--two", 100, at_y, held)
    grid = "".join(_line("cov-grid", y(v)) for v in axis)
    ticks = "".join(_text("cov-tick", 0, y(v), number(v, language)) for v in axis)
    label = words["coverage_documents_label"].format(
        documents=number(figures.today.documents, language),
        start=long_date(figures.first.day, language),
        end=long_date(figures.today.day, language),
    )
    return (
        f'<svg class="cov-plot" role="img" aria-label="{escape(label)}">'
        f"{grid}{_stretched(layers)}{ticks}{names}{pins}{_time_axis(figures, language)}"
        '<line class="cov-hair" x1="0" x2="0" y1="0" y2="100%"/></svg>'
    )


def _step_label(name: str, since: str, x: float, level: float, width: int) -> str:
    """A portal's name and its day, before its step where they fit, else under it."""
    side = "before" if 7 * len(name) + 10 <= width * x / 100 + 20 else "after"
    return _text(f"cov-strong cov-{side}", x, level, name) + _text(
        f"cov-{side} cov-{side}--two", x, level, since
    )


def portals_chart(figures: Figures, language: Language = "en") -> str:
    """The staircase: portals collected every day, and the one that is planned next."""
    words = COPY[language]
    top = figures.today.portals + 1
    xs = [figures.position(day.day) for day in figures.days]

    def y(portals: float) -> float:
        return 100 - 100 * portals / top

    ys = [y(day.portals) for day in figures.days]
    shapes = (
        f'<path class="cov-fill" d="{_area(xs, ys, [100.0] * len(xs))}"/>'
        f'<path class="cov-stroke" d="{_steps(xs, ys)}"/>'
    )
    narrow = wide = points = ""
    for level, (key, since) in enumerate(figures.live.items(), start=1):
        x, day = figures.position(since), _short_date(since, language)
        points += (
            f'<circle class="cov-point" cx="{_percent(x)}" cy="{_percent(y(level))}" r="5.5"/>'
        )
        narrow += _step_label(words[f"portal_{key}_short"], day, x, y(level), _NARROW)
        wide += _step_label(words[f"portal_{key}"], day, x, y(level), _WIDE)
    country, planned = words["coverage_planned_country"], words["coverage_planned"]
    label = words["coverage_portals_label"].format(
        portals=figures.today.portals, day=long_date(figures.today.day, language), country=country
    )
    grid = "".join(_line("cov-grid", y(v)) for v in range(1, top + 1))
    ticks = "".join(_text("cov-tick", 0, y(v), str(v)) for v in range(top + 1))
    return (
        f'<svg class="cov-plot" role="img" aria-label="{escape(label)}">'
        f"{grid}{_stretched(shapes)}{ticks}{points}"
        f'<svg class="cov-next" x="100%" y="0" width="64" height="{_percent(100 / top)}">'
        '<line x1="0" x2="0" y1="0" y2="100%"/><line x1="0" x2="100%" y1="0" y2="0"/></svg>'
        f'<g class="cov-names">{narrow}</g><g class="cov-names cov-names--long">{wide}</g>'
        + _text("cov-strong cov-before", 100, 0, country)
        + _text("cov-before cov-before--two", 100, 0, planned)
        + _time_axis(figures, language)
        + "</svg>"
    )


def _sparkline(figures: Figures, values: Sequence[int]) -> str:
    xs = [figures.position(day.day) for day in figures.days]
    ys = [100 - 100 * value / max(values) for value in values]
    return (
        '<svg class="cov-spark" aria-hidden="true">'
        + _stretched(f'<path class="cov-stroke" d="{_steps(xs, ys)}"/>')
        + _line("cov-grid", 100)
        + f'<circle class="cov-point" cx="100%" cy="{_percent(ys[-1])}" r="4"/></svg>'
    )


# --- The section -------------------------------------------------------------------------- #


def _tiles(figures: Figures, language: Language) -> str:
    words = COPY[language]
    tiles = ""
    for name in ("fields", "checks", "tests", "updates"):
        values = [getattr(day, name) for day in figures.days]
        text = words[f"coverage_{name}_text"].format(
            first=number(values[0], language), start=long_date(figures.first.day, language)
        )
        tiles += (
            f'<div class="cov-card"><span class="cov-num">{number(values[-1], language)}</span>'
            f'<h2>{words[f"coverage_{name}"]}</h2><p class="cov-note">{text}</p>'
            f"{_sparkline(figures, values)}</div>\n"
        )
    return tiles


def _rows(figures: Figures, language: Language) -> str:
    """One row per day. `data-read` is the sentence the chart shows under the pointer."""
    reading = COPY[language]["coverage_reading"]
    rows = ""
    for day in figures.days:
        date_, documents = long_date(day.day, language), number(day.documents, language)
        read = reading.format(
            day=date_, documents=documents, portals=day.portals, all=figures.today.portals
        )
        cells = (day.portals, day.documents, day.fields, day.checks, day.tests, day.updates)
        rows += (
            f'<tr data-read="{escape(read)}"><th scope="row">{date_}</th>'
            + "".join(f"<td>{number(value, language)}</td>" for value in cells)
            + "</tr>\n"
        )
    return rows


def render_coverage(language: Language, figures: Figures = FIGURES) -> str:
    """What the updates page says between its top row and its footer, in `language`."""
    words, today = COPY[language], figures.today
    counted = _COUNTED[language]
    numbers = {
        "portals": counted[today.portals] if today.portals < len(counted) else today.portals,
        "documents": number(today.documents, language),
        "days": (today.day - figures.first.day).days,
        "texts": number(sum(figures.texts.values()), language),
        "kinds": number(sum(figures.kinds.values()), language),
        "counted": long_date(figures.counted, language),
    }
    pins = " ".join(
        f"{index}. {words[f'portal_{key}_short']}, "
        f"{long_date(since, language, year=False).replace(' ', '&nbsp;')}."
        for index, (key, since) in enumerate(figures.live.items(), start=1)
    )
    legend = "".join(
        f'<li class="cov-key cov-key--{tone}">{words[f"portal_{key}_short"]} '
        f"<span>{number(today.by_source[key], language)}</span></li>"
        for tone, key in zip(_TONES, figures.held, strict=True)
    )
    return _SECTION.substitute(
        {
            name: text.format(**numbers)
            for name, text in words.items()
            if name.startswith("coverage_") and name not in _PER_CHART
        },
        nav_updates=words["nav_updates"],
        pins=f"{words['coverage_pins']} {pins}",
        legend=legend,
        documents_chart=_documents_chart(figures, language),
        portals_chart=portals_chart(figures, language),
        tiles=_tiles(figures, language),
        rows=_rows(figures, language),
    )
