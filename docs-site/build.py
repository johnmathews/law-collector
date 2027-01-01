"""Build the API guides and check them (ADR-0016).

The guides are Markdown pages in `docs-site/docs/`, built by Zensical into a static site
that the API serves under `/guides`. This script:

1. copies `docs-site/` (pages, config and the examples the pages include) to a
   temporary work folder, so a build never writes into the source tree;
2. writes one coverage page per registered source, from its `source.toml`, and the
   parts that `docs/coverage/index.md` includes: the table of sources, so a new source gets
   its page without an edit here, and the updates page's figures and portals chart
   (`lawc.api.landing.coverage`), so the two pages never disagree;
3. runs `zensical build --strict`, which stops on any warning;
4. moves every inline script into a same-origin file (`assets/javascripts/inline/`,
   named by its content's hash), so the API's policy for the guides runs no inline script
   (`script-src 'self'`, issue #37: `/guides` shares an origin with the web app's API);
5. checks the result: every registered source has a page that names its licence and its
   attribution text, no HTML attribute or stylesheet loads anything from another host,
   and no page has script the policy would block: an inline script left behind, an
   event-handler attribute (`onclick=`) or a `javascript:` URL;
6. replaces the output folder with the site.

Usage, from the repository root:

    uv run python docs-site/build.py                 # into src/lawc/api/guides/
    uv run python docs-site/build.py --out DIR       # somewhere else
    uv run python docs-site/build.py --check DIR     # only check a built site

It exits 1 when a check fails and 2 when the build itself fails.
"""

import argparse
import hashlib
import posixpath
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterable, Sequence
from html.parser import HTMLParser
from pathlib import Path

from lawc.api.landing.coverage import FIGURES, Figures, long_date, number, portals_chart
from lawc.collectors.registry import RegisteredSource, Registry

SITE_SOURCE = Path(__file__).resolve().parent
ROOT = SITE_SOURCE.parent
DEFAULT_OUT = ROOT / "src" / "lawc" / "api" / "guides"
# What the work folder needs from docs-site/: the config, the pages, and the files the
# pages include with `--8<--`.
INPUTS = ("zensical.toml", "docs", "examples")
COVERAGE = "coverage"
# The parts of docs/coverage/index.md that are generated into the work folder and included
# there (`--8<--`); outside docs/, so they are not pages of their own.
COVERAGE_TABLE = "generated/coverage-table.md"
COVERAGE_TOTALS = "generated/coverage-totals.md"
COVERAGE_HOLDINGS = "generated/coverage-holdings.md"
COVERAGE_CHART = "generated/coverage-chart.html"
COVERAGE_GROWTH = "generated/coverage-growth.md"
# The chart's styles: the updates page's own, with the light theme's values beside them (the
# guides have one theme). `zensical.toml` names the file in `extra_css`.
COVERAGE_STYLES = "docs/assets/coverage.css"
LANDING_STATIC = ROOT / "src" / "lawc" / "api" / "static" / "landing"
# The marks of a built guides folder: `--out` replaces only a folder that has them.
BUILT_MARKS = ("index.html", "search.json")
# Attributes through which a page loads something by itself; an <a href> is a link the
# reader may follow, and loads nothing.
LOADING_ATTRIBUTES = frozenset({"src", "href", "srcset", "poster", "data", "action"})
EXTERNAL = re.compile(r"(?i)^\s*(?:[a-z][a-z0-9+.-]*:)?//")
CSS_URL = re.compile(r"""(?i)(?:url\(\s*['"]?|@import\s+['"])([^'")\s]+)""")
# Inline scripts move here, under the site, one file per distinct script.
INLINE_SCRIPTS = "assets/javascripts/inline"
# A <script> element as the HTML tokenizer ends it: at the first `</script`. Only the
# rewrite uses it; the check that follows parses every page, so a script the pattern
# missed still fails the build.
# `(?=[\s/>])`, not `\b`: a custom element such as <script-x> is no script.
SCRIPT = re.compile(r"<script(?=[\s/>])([^>]*)>(.*?)</script\s*>", re.IGNORECASE | re.DOTALL)
# What a <script type> may be for the rewrite to move the script into a file: a classic
# script (no type, or a JavaScript type) or a module.
MOVABLE_SCRIPT_TYPES = frozenset({"", "text/javascript", "application/javascript", "module"})
# Inline <script> elements the browser does not run, so no policy applies: data blocks.
DATA_SCRIPT_TYPES = frozenset({"application/json", "application/ld+json"})
# Browsers drop tabs and newlines anywhere in a URL, so `java&#9;script:` still runs:
# the check removes them before matching.
JAVASCRIPT_URL = re.compile(r"(?i)^[\x00-\x20]*javascript:")
URL_IGNORED = str.maketrans("", "", "\t\n\r")


class SiteCheckError(Exception):
    """The built site failed a check: each line of the message is one problem."""


# --- Coverage pages ------------------------------------------------------------------ #

_MD_SPECIAL = re.compile(r"([\\`*_{}\[\]()#+\-.!|>])")


def _md(text: str) -> str:
    """`text` as literal Markdown text: special characters escaped, `<` and `&` as entities."""
    text = text.replace("&", "&amp;").replace("<", "&lt;")
    return _MD_SPECIAL.sub(r"\\\1", " ".join(text.split()))


def _source_page(source: RegisteredSource) -> str:
    config = source.config
    licence = config.licence
    collecting = (
        "yes, daily"
        if config.enabled
        else "not yet (the source is built, and its first collection is being prepared)"
    )
    description = f"{_md(config.description)}\n\n" if config.description else ""
    return f"""# {_md(config.name)}

{description}| | |
| --- | --- |
| Source key | `{config.key}` |
| Jurisdiction | `{config.jurisdiction}` |
| Collecting | {collecting} |

## 1. Licence

[{_md(licence.name)}]({licence.url})

## 2. Attribution

Show this text wherever you show data from this source, to your own users included:

> {_md(licence.attribution)}

Every response that carries this source's data repeats it in `provenance.attribution`.

## 3. Withdrawals and takedowns

When this source signals that it withdrew a document, or a document is taken down at
its publisher's request, the change feed and webhooks send a `withdrawn` event: delete or
stop showing your copy ([changes and cursors](../changes.md#4-withdrawals)).

## 4. In the API

- `GET /v1/sources` lists this source with its licence and attribution, and
  `GET /v1/sources/{config.key}/status` says when it last published.
- `source={config.key}` filters `GET /v1/works`, `GET /v1/changes`, `GET /v1/search`,
  `GET /v1/publications` and a watch to this source.
"""


def _table(sources: Sequence[RegisteredSource]) -> str:
    rows = "\n".join(
        f"| [{_md(s.config.name)}]({s.key}.md) | `{s.key}` | `{s.config.jurisdiction}` "
        f"| {_md(s.config.licence.name)} | {'yes' if s.config.enabled else 'not yet'} |"
        for s in sources
    )
    return f"""| Source | Key | Jurisdiction | Licence | Collecting |
| --- | --- | --- | --- | --- |
{rows}
"""


def _totals(figures: Figures) -> str:
    return (
        f"**{number(figures.today.documents)} documents, in "
        f"{number(sum(figures.texts.values()))} texts, from {len(figures.held)} official "
        f"portals**, counted on {long_date(figures.counted)}.\n"
    )


def _holdings(figures: Figures, registry: Registry) -> str:
    """What the collection holds of each portal, in the order they went live. One that is
    switched off keeps its row, as its documents can still be read, without a day."""
    rows = ""
    for key, since in figures.held.items():
        about = registry.get(key).config.about
        day = long_date(since).replace(" ", "&nbsp;", 1) if key in figures.live else ""
        rows += (
            f"| [{_md(about.name)}]({key}.md) | {number(figures.today.by_source[key])} "
            f"| {number(figures.texts[key])} | {figures.kinds[key]} "
            f"| {_md(', '.join(about.languages))} | {day} |\n"
        )
    return f"""| Source | Documents | Texts | Kinds | Languages | Every day since |
| --- | --- | --- | --- | --- | --- |
{rows}"""


def _chart(figures: Figures) -> str:
    """The portals chart, as one HTML block: Markdown ends a block at an empty line."""
    return f"""<div class="cov-card" markdown="0">
<strong>Portals collected every day</strong>
<div class="cov-stairs">{portals_chart(figures)}</div>
</div>
"""


def _growth(figures: Figures) -> str:
    counted = (
        ("Documents", "documents", "laws, acts and publications in the API"),
        ("Portals", "portals", "sources that Constanto collects every day"),
        (
            "Metadata fields",
            "fields",
            "fields that describe a law, its versions and its articles ([API reference](/docs))",
        ),
        ("Checks before publishing", "checks", "rules that run on each day's collection"),
        ("Automated tests", "tests", "tests of the service, in its source code"),
        ("Updates shipped", "updates", "changes merged into the service, documentation included"),
    )
    first, today = figures.first, figures.today
    rows = "".join(
        f"| {name} | {number(getattr(first, field))} | {number(getattr(today, field))} | {what} |\n"
        for name, field, what in counted
    )
    return f"""| | {long_date(first.day)} | {long_date(today.day)} | What is counted |
| --- | --- | --- | --- |
{rows}"""


def _styles() -> str:
    tokens = (LANDING_STATIC / "tokens.css").read_text(encoding="utf-8")
    light = re.search(r'^:root, \[data-theme="light"\] \{.*?^\}', tokens, re.MULTILINE | re.DOTALL)
    scale = re.search(r"^:root \{.*?^\}", tokens, re.MULTILINE | re.DOTALL)
    if light is None or scale is None:
        msg = f"{LANDING_STATIC / 'tokens.css'}: the light theme or the scale is not where it was"
        raise SiteCheckError(msg)
    # The guides load no fonts of their own, so the chart takes the system's, like the page.
    sans = ":root { --font-sans: system-ui, sans-serif; }"
    styles = (LANDING_STATIC / "coverage.css").read_text(encoding="utf-8")
    return "\n".join([light.group(), scale.group(), sans, styles])


def coverage_pages(registry: Registry, figures: Figures = FIGURES) -> dict[str, str]:
    """The generated files, by path under the work folder: a page per source that clients can
    see, the parts that the coverage index includes, and the chart's styles."""
    sources = sorted(registry.public(), key=lambda s: s.key)
    pages = {
        COVERAGE_TABLE: _table(sources),
        COVERAGE_TOTALS: _totals(figures),
        COVERAGE_HOLDINGS: _holdings(figures, registry),
        COVERAGE_CHART: _chart(figures),
        COVERAGE_GROWTH: _growth(figures),
        COVERAGE_STYLES: _styles(),
    }
    for source in sources:
        pages[f"docs/{COVERAGE}/{source.key}.md"] = _source_page(source)
    return pages


# --- Inline scripts -------------------------------------------------------------------- #


class _StartTag(HTMLParser):
    """The attributes of the first start tag fed to it."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.attrs: dict[str, str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self.attrs is None:
            self.attrs = {name: value or "" for name, value in attrs}

    @classmethod
    def attributes(cls, tag: str) -> dict[str, str]:
        parser = cls()
        parser.feed(tag)
        parser.close()
        return parser.attrs or {}


def _script_type(attrs: dict[str, str]) -> str:
    return attrs.get("type", "").strip().lower()


def _script_file(match: re.Match[str], site: Path, page_dir: str) -> str | None:
    """The `src` for an inline script, after writing its file; None to leave it be."""
    attributes, body = match.group(1), match.group(2)
    attrs = _StartTag.attributes(f"<script{attributes}>")
    kind = _script_type(attrs)
    if "src" in attrs or kind not in MOVABLE_SCRIPT_TYPES or not body.strip():
        return None
    if kind != "module" and ("defer" in attrs or "async" in attrs):
        # Ignored inline, but honoured once the script has a `src`: moving it would change
        # when it runs. Left inline, so the check stops the build.
        return None
    name = f"{INLINE_SCRIPTS}/{hashlib.sha256(body.encode('utf-8')).hexdigest()[:20]}.js"
    target = site / name
    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body, encoding="utf-8")
    return posixpath.relpath(name, page_dir)


def move_inline_scripts(site: Path) -> int:
    """Move every inline classic or module script of every page into a file of its own
    under `INLINE_SCRIPTS`, named by its content's hash, and point the page's <script> at
    it. A script loaded this way runs at the same point in the page as the inline one
    did (no `async` or `defer` is added). Returns how many scripts moved."""
    moved = 0
    for path in sorted(site.rglob("*.html")):
        page_dir = path.parent.relative_to(site).as_posix()
        text = path.read_text(encoding="utf-8")
        parts: list[str] = []
        last = 0
        for match in SCRIPT.finditer(text):
            src = _script_file(match, site, page_dir)
            if src is None:
                continue
            parts += [text[last : match.start()], f'<script{match.group(1)} src="{src}"></script>']
            last = match.end()
            moved += 1
        if parts:
            path.write_text("".join([*parts, text[last:]]), encoding="utf-8")
    return moved


# --- Checks ---------------------------------------------------------------------------- #


class _Page(HTMLParser):
    """A page's text, its links (<a href>), the URLs it loads by itself, and the script in
    it that a policy without `'unsafe-inline'` would block (`inline_script`)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.text: list[str] = []
        self.links: list[str] = []
        self.loads: list[str] = []
        self.inline_script: list[str] = []
        self._skip = 0
        self._script: dict[str, str] | None = None
        self._script_body: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style"}:
            self._skip += 1
        if tag == "script":
            self._script = {name: value or "" for name, value in attrs}
            self._script_body = []
        for name, value in attrs:
            if name.startswith("on"):
                self.inline_script.append(f"an event-handler attribute <{tag} {name}=...>")
            if value and JAVASCRIPT_URL.match(value.translate(URL_IGNORED)):
                self.inline_script.append(f"a javascript: URL in <{tag} {name}=...>")
            if not value:
                continue
            if tag == "a" and name == "href":
                self.links.append(value)
            elif tag != "a" and name in LOADING_ATTRIBUTES:
                self.loads.append(value)

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style"} and self._skip:
            self._skip -= 1
        if tag == "script" and self._script is not None:
            attrs, body = self._script, "".join(self._script_body)
            self._script = None
            data_block = _script_type(attrs) in DATA_SCRIPT_TYPES
            if "src" not in attrs and not data_block and body.strip():
                self.inline_script.append(f"an inline script: {' '.join(body.split())[:60]!r}")

    def handle_data(self, data: str) -> None:
        if self._script is not None:
            self._script_body.append(data)
        if not self._skip:
            self.text.append(data)

    @classmethod
    def read(cls, path: Path) -> "_Page":
        page = cls()
        page.feed(path.read_text(encoding="utf-8"))
        page.close()
        return page

    def plain_text(self) -> str:
        return " ".join("".join(self.text).split())


def _plain(text: str) -> str:
    return " ".join(text.split())


def check_coverage(site: Path, registry: Registry) -> list[str]:
    """Problems with the coverage pages: one line per missing page, licence or attribution, and
    per page of a source that publishes nothing."""
    problems: list[str] = []
    index = site / COVERAGE / "index.html"
    index_links = _Page.read(index).links if index.is_file() else []
    if not index.is_file():
        problems.append(f"{COVERAGE}/index.html: the coverage index is missing")
    for source in registry:
        name = f"{COVERAGE}/{source.key}/index.html"
        path = site / name
        if not source.config.is_public:
            if path.exists():
                problems.append(f"{name}: {source.key} only keeps daily copies, so it has no page")
            continue
        if not path.is_file():
            problems.append(f"{name}: no coverage page for source {source.key}")
            continue
        page = _Page.read(path)
        text = page.plain_text()
        licence = source.config.licence
        if _plain(licence.name) not in text:
            problems.append(f"{name}: the page lacks the licence name {licence.name!r}")
        if licence.url not in page.links:
            problems.append(f"{name}: the page does not link the licence ({licence.url})")
        if _plain(licence.attribution) not in text:
            problems.append(f"{name}: the page lacks the attribution text {licence.attribution!r}")
        if index.is_file() and f"{source.key}/" not in index_links:
            problems.append(f"{COVERAGE}/index.html: the index does not link {source.key}")
    return problems


def _external(urls: Iterable[str]) -> list[str]:
    return [url for url in urls if EXTERNAL.match(url)]


def check_no_external_resources(site: Path) -> list[str]:
    """Problems: any page or style sheet that loads something from another host."""
    problems: list[str] = []
    for path in sorted(site.rglob("*.html")):
        page = _Page.read(path)
        loads = [part.split()[0] for value in page.loads for part in value.split(",") if part]
        for url in _external(loads):
            problems.append(f"{path.relative_to(site)}: loads {url} from another host")
    for path in sorted(site.rglob("*.css")):
        css = path.read_text(encoding="utf-8")
        for url in _external(CSS_URL.findall(css)):
            problems.append(f"{path.relative_to(site)}: loads {url} from another host")
    return problems


def check_no_inline_script(site: Path) -> list[str]:
    """Problems: any script a page would run that is not a file of this origin.

    The API serves the guides with `script-src 'self'`, which blocks inline scripts,
    event-handler attributes and `javascript:` URLs; the build moves the theme's inline
    scripts into files, and this check fails on anything it did not move."""
    problems: list[str] = []
    for path in sorted(site.rglob("*.html")):
        for problem in _Page.read(path).inline_script:
            problems.append(f"{path.relative_to(site)}: {problem}, which the policy blocks")
    return problems


def check_site(site: Path, registry: Registry) -> list[str]:
    """Every check's problems."""
    return (
        check_coverage(site, registry)
        + check_no_external_resources(site)
        + check_no_inline_script(site)
    )


# --- Build ------------------------------------------------------------------------------ #


def _replace(out: Path, site: Path) -> None:
    """Put `site` at `out`, replacing an earlier build but nothing else."""
    if out.exists():
        is_build = out.is_dir() and all((out / mark).exists() for mark in BUILT_MARKS)
        if not (is_build or (out.is_dir() and not any(out.iterdir()))):
            msg = f"{out} exists and is not a guides build; refusing to replace it"
            raise SiteCheckError(msg)
        shutil.rmtree(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(site, out)


def build_site(out: Path, *, registry: Registry | None = None) -> None:
    """Build the guides into `out`. Raises SiteCheckError when a check fails."""
    registry = registry if registry is not None else Registry.discover()
    with tempfile.TemporaryDirectory(prefix="lawc-guides-") as tmp:
        work = Path(tmp)
        for name in INPUTS:
            source = SITE_SOURCE / name
            if source.is_dir():
                shutil.copytree(source, work / name)
            else:
                shutil.copy2(source, work / name)
        for relative, text in coverage_pages(registry).items():
            page = work / relative
            page.parent.mkdir(parents=True, exist_ok=True)
            page.write_text(text, encoding="utf-8")
        # This interpreter's own Zensical, with fixed arguments.
        subprocess.run(
            [sys.executable, "-m", "zensical", "build", "--strict"], cwd=work, check=True
        )
        site = work / "site"
        # Its links are root-relative, which breaks under /guides; the API answers a
        # missing page with a problem instead.
        (site / "404.html").unlink(missing_ok=True)
        move_inline_scripts(site)
        problems = check_site(site, registry)
        if problems:
            raise SiteCheckError("\n".join(problems))
        _replace(out, site)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build the API guides and check them.")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help="where to put the site")
    parser.add_argument("--check", type=Path, metavar="SITE", help="only check a built site")
    args = parser.parse_args(argv)
    registry = Registry.discover()
    try:
        if args.check is not None:
            problems = check_site(args.check, registry)
            if problems:
                raise SiteCheckError("\n".join(problems))
            target = args.check
        else:
            build_site(args.out, registry=registry)
            target = args.out
    except SiteCheckError as error:
        print(f"FAIL:\n{error}", file=sys.stderr)
        return 1
    except subprocess.CalledProcessError as error:
        print(f"FAIL: the Zensical build stopped (exit {error.returncode})", file=sys.stderr)
        return 2
    print(
        f"OK: the guides at {target}: {len(registry.public())} sources, each with its page; "
        "no HTML attribute or stylesheet loads anything from another host, and no page "
        "runs an inline script"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
