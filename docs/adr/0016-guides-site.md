# ADR-0016: The API guides are built with Zensical and served by the API under `/guides`

**Status:** Accepted. **Date:** 2026-12-15. **Deciders:** the lead engineer, building W16, with the coordinator's preference for a Python generator when the options are close.

> Purpose
>
> Records which static site generator builds the API guides, why, and how the built
> site reaches clients. How to build and serve it is in [API §8.1](../api.md#81-the-guides-at-guides).

## 1. Context

The Scalar reference at `/docs` lists every endpoint and parameter ([ADR-0008](0008-api-fastapi-scalar-standard-webhooks.md)).
Clients also need guides that explain the concepts around them: keys and quotas, the
four kinds of date, the change feed's cursor, verifying a webhook, provenance, and each
source's licence. A **static site generator** turns a folder of Markdown pages into
plain HTML, CSS and JavaScript, with navigation and a search box, at build time. Nothing
runs on the server except a file server.

The guides must:

- load nothing from another host (no CDN fonts or scripts), as `/docs` does
- search offline, in the browser
- include a code sample from a real file, so CI can run it
- get one page per source from its `source.toml` at build time

The plan named VitePress as the candidate. Maintenance was checked on 2026-12-15 on
npm, PyPI and the GitHub API:

| Option | What it is | Release state on 2026-12-15 |
| --- | --- | --- |
| VitePress | Node, Vue's docs generator | stable 1.6.4 is from 2025-08-05. 2.0 has been alpha all year (alpha.21, 2026-10-25) |
| Starlight | Node, on the Astro framework | 0.43.3 (2026-12-11), releases every week or two, still 0.x |
| MkDocs with Material for MkDocs | Python | MkDocs 1.6.1 is from 2024-08-30, and 2.0 exists only as pre-releases (2.0.dev6, 2026-09-15). Material 9.8.2 (2026-11-19) announces its **end of life on 2027-05-05** and points to Zensical |
| Zensical | Python package (a Rust core), by the Material for MkDocs team | 0.1.6 (2026-12-08), 65 releases in 2026, MIT, wheels for Linux, macOS and Windows on x86-64 and ARM |
| Sphinx (with MyST for Markdown) | Python, since 2008 | 9.2.0 (2026-10-21), BSD, mature and steadily maintained |

## 2. Decision

**Zensical 0.1.6 builds the guides**, pinned exactly in `pyproject.toml` (groups `docs`
and `dev`) and in `uv.lock`. Dependabot's existing weekly `uv` updates propose new
versions, and the site build in CI checks each one.

- The pages are Markdown in `docs-site/docs/`, configured by `docs-site/zensical.toml`.
- `docs-site/build.py` copies them to a work folder, writes one coverage page per
  registered source, runs `zensical build --strict` and checks the output: every source
  has a page with its licence and attribution, and no page loads a resource from another
  host.
- The image builds the site in its own Docker stage and serves it from the API at
  `/guides`, under a Content-Security-Policy that allows only the API's own origin.

## 3. Why

- **Both Node options are a poor bet now.** VitePress's stable line has had no release
  in 16 months. Starlight is active but still 0.x. Either adds Node to CI and a Node
  stage to the image, beside a project that is uv-only.
- **Material for MkDocs ends in five months,** and MkDocs core has stalled, so starting
  on it means migrating in 2027.
- **Zensical is that team's successor.** It reads the same configuration and Markdown,
  installs with uv as one wheel and nine small dependencies, and builds these guides in
  about 0.1 seconds, so the tests build the real site. A spike on 2026-12-15 built a page
  with an included code file, search and system fonts, and its HTML loaded nothing from
  another host.
- **Sphinx was the close second.** It is the most mature option. Zensical won on what
  clients see (navigation and a fast search out of the box) and on authoring, because
  the guides stay in the same Markdown as `docs/`.
- **The Python preference decided nothing here.** Zensical led on the evidence. It only
  ruled out adding Node for a tie.

## 4. Consequences

- **Zensical is young (0.x).** A release can change its configuration. The exact pin
  and the CI build stop a breaking release from reaching `main` unnoticed.
- **Its JavaScript bundle can load a few optional features from unpkg.com and
  jsDelivr** (diagrams, image lightboxes, in-browser Python). The guides use none of
  them, the build check refuses an external resource in any page, and the CSP blocks
  any such request in the browser.
- **Switching away is cheap, and the exit is planned.** What ties the guides to
  Zensical is small, counted on 2026-12-15:
  - `docs-site/zensical.toml` (53 lines);
  - the one `zensical build --strict` call in `docs-site/build.py`;
  - three `--8<--` includes (the coverage table and the two webhook sample excerpts).
    No page uses an admonition yet.

  Everything else is plain Markdown, and `build.py` generates the coverage pages as
  Markdown before any generator runs, so they move unchanged. The Markdown extensions
  are Python-Markdown's and PyMdown's (`pymdownx.snippets` for the includes), the same
  ones MkDocs with Material uses. That gives two exits:
  - **Fast fallback, until Material's end of life (2027-05-05):** MkDocs with Material
    reads the same pages. The switch is a `mkdocs.yml` translated from
    `zensical.toml` and one changed command in `build.py`, about an hour's work.
  - **Long-term, if Zensical stalls:** Sphinx with MyST. The three includes become
    `{literalinclude}` or `{include}` directives, and `build.py` calls `sphinx-build`.

  The tests and the CI checks read the built HTML and `/guides`, not Zensical's
  internals, so they check whichever generator builds the site.
- The image build gains a `site` stage that installs the docs group and builds the
  site. Measured on 2026-12-15 without the layer cache, with uv's download cache warm,
  it took about 7 seconds, in parallel with the `build` stage, and the whole image 14.
  A cold download cache adds the time to fetch those packages. The stage runs on the
  build machine's own platform, so a multi-platform release does not emulate it.

## 5. When to revisit

- Zensical publishes no release for six months, changes its licence, or its 1.0 needs a
  migration larger than the configuration.
- The guides need a feature Zensical lacks, such as a plugin API for generated pages
  (today `build.py` does that).
- The product moves its web front end (W17) to a framework whose own docs tooling would
  serve both.
