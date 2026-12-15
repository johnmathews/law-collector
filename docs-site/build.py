"""Build the API guides and check them (ADR-0016).

The guides are Markdown pages in `docs-site/docs/`, built by Zensical into a static site
that the API serves under `/guides`. This script:

1. copies `docs-site/` (pages, config and the examples the pages include) to a
   temporary work folder, so a build never writes into the source tree;
2. writes one coverage page per registered source, from its `source.toml`, and the
   table of sources that `docs/coverage/index.md` includes, so a new source gets its
   page without an edit here;
3. runs `zensical build --strict`, which stops on any warning;
4. checks the result: every registered source has a page that names its licence and its
   attribution text, and no HTML attribute or stylesheet loads anything from another
   host (scripts are held to the same origin by the CSP the API serves them with);
5. replaces the output folder with the site.

Usage, from the repository root:

    uv run python docs-site/build.py                 # into src/lawc/api/guides/
    uv run python docs-site/build.py --out DIR       # somewhere else
    uv run python docs-site/build.py --check DIR     # only check a built site

It exits 1 when a check fails and 2 when the build itself fails.
"""

import argparse
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterable, Sequence
from html.parser import HTMLParser
from pathlib import Path

from lawc.collectors.registry import RegisteredSource, Registry

SITE_SOURCE = Path(__file__).resolve().parent
ROOT = SITE_SOURCE.parent
DEFAULT_OUT = ROOT / "src" / "lawc" / "api" / "guides"
# What the work folder needs from docs-site/: the config, the pages, and the files the
# pages include with `--8<--`.
INPUTS = ("zensical.toml", "docs", "examples")
COVERAGE = "coverage"
# The table of sources, generated into the work folder and included by
# docs/coverage/index.md (`--8<--`); outside docs/, so it is not a page of its own.
COVERAGE_TABLE = "generated/coverage-table.md"
# The marks of a built guides folder: `--out` replaces only a folder that has them.
BUILT_MARKS = ("index.html", "search.json")
# Attributes through which a page loads something by itself; an <a href> is a link the
# reader may follow, and loads nothing.
LOADING_ATTRIBUTES = frozenset({"src", "href", "srcset", "poster", "data", "action"})
EXTERNAL = re.compile(r"(?i)^\s*(?:[a-z][a-z0-9+.-]*:)?//")
CSS_URL = re.compile(r"""(?i)(?:url\(\s*['"]?|@import\s+['"])([^'")\s]+)""")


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


def coverage_pages(registry: Registry) -> dict[str, str]:
    """The generated files, by path under the work folder: a page per source, and the
    table of sources the coverage index includes."""
    sources = sorted(registry, key=lambda s: s.key)
    pages = {COVERAGE_TABLE: _table(sources)}
    for source in sources:
        pages[f"docs/{COVERAGE}/{source.key}.md"] = _source_page(source)
    return pages


# --- Checks ---------------------------------------------------------------------------- #


class _Page(HTMLParser):
    """A page's text, its links (<a href>) and the URLs it loads by itself."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.text: list[str] = []
        self.links: list[str] = []
        self.loads: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style"}:
            self._skip += 1
        for name, value in attrs:
            if not value:
                continue
            if tag == "a" and name == "href":
                self.links.append(value)
            elif tag != "a" and name in LOADING_ATTRIBUTES:
                self.loads.append(value)

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style"} and self._skip:
            self._skip -= 1

    def handle_data(self, data: str) -> None:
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
    """Problems with the coverage pages: one line per missing page, licence or attribution."""
    problems: list[str] = []
    index = site / COVERAGE / "index.html"
    index_links = _Page.read(index).links if index.is_file() else []
    if not index.is_file():
        problems.append(f"{COVERAGE}/index.html: the coverage index is missing")
    for source in registry:
        name = f"{COVERAGE}/{source.key}.html"
        path = site / name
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
        if index.is_file() and f"{source.key}.html" not in index_links:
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


def check_site(site: Path, registry: Registry) -> list[str]:
    """Every check's problems."""
    return check_coverage(site, registry) + check_no_external_resources(site)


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
        f"OK: the guides at {target}: {len(registry)} sources, each with its coverage page, "
        "and no HTML attribute or stylesheet loads anything from another host"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
