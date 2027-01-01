# Landing page

**Status:** active. **Last updated:** 2027-01-01. **Last verified:** 2027-01-01 ([the API tests, and the whole browser spec in CI](#6-checks)). **Covers:** `src/lawc/api/landing/**`, `src/lawc/api/static/landing/**`, `scripts/coverage_figures.py`, `web/e2e/landing.spec.ts`. **Supersedes:** none.

> Purpose
>
> What the public pages at `/`, `/how-it-works` and `/updates` say and link to, how
> they pick English or Dutch, how their one action learns whether the visitor is signed
> in, and the headers and files they are served with. Read it before changing the pages'
> words, their look or their routes.

## 1. In one paragraph

`GET /` answers with a static page that says what Constanto is and links to the API
reference (`/docs`), the guides (`/guides/`) and the web app (`/app/`). No path moved
when it arrived: the guides stay at `/guides`. The top-right action goes to `/app/` and
reads "Sign in", or "Open your account" once the page has asked the web app's existing
session endpoint and found a live session. The page is in English or Dutch, chosen on
the server, so it works the same with scripts off. Its look is the design system's
`Landing` card, and the owner approved its words on 2026-12-17
([mockup record](../brand/design-system/mockups/261217-landing-page/README.md)).

Beside it, `GET /how-it-works` explains the service to a business reader in plain
words: what it does for them, the day's four steps, what happens when a source breaks,
and what they can count on. It has the same top row, languages, action, headers and
files as `/`. Its look is the `HowItWorks` card, and the owner picked its layout and
approved its English and, on the live page, its Dutch on 2026-12-21
([mockup record](../brand/design-system/mockups/261221-how-it-works-page/README.md)).

A third page, `GET /updates`, shows how much Constanto holds and how fast it grows
([§7](#7-the-updates-page)). It too shares the top row, languages, action, headers and files.

## 2. What it says

| Part | English | Dutch |
| --- | --- | --- |
| Top row | the name, "How it works", "Updates", "API reference", "Guides", the action | the name, "Zo werkt het", "Updates", "API-referentie (Engels)", "Handleidingen (Engels)", the action |
| Headline | Dutch and EU law, as data | Nederlands en Europees recht, als data |
| Under the headline | a link, "How Constanto works" | "Zo werkt Constanto" |
| Start here | three cards: API reference, Guides, Your account | three cards: API-referentie (Engels), Handleidingen (Engels), Je account |
| Then | What you get (three facts), What we cover (the two jurisdictions, and a link, "See our latest updates") | Wat je krijgt, Wat we verzamelen ("Bekijk onze laatste updates") |
| At the bottom | What you can count on (six promises), What the data looks like (laws, versions, articles, changes), Who it's for, What a change looks like (one real change) | Waar je op kunt rekenen, Hoe de data eruitziet, Voor wie, Hoe een wijziging eruitziet |
| Footer | the invite-only beta, and that every text comes from an official source, with a link to provenance in the guides | the same |

The how-it-works page:

| Part | English | Dutch |
| --- | --- | --- |
| Headline | Official law, checked and kept current for you | Officieel recht, gecontroleerd en actueel voor je |
| Sections | What we do for you, What happens every day (four steps), When a source breaks, What you can count on, Who it's for, What we cover, Start here | Wat we voor je doen, Wat er elke dag gebeurt, Als een bron hapert, Waar je op kunt rekenen, Voor wie, Wat we verzamelen, Begin hier |

The pages say what Constanto delivers and carry no disclaimers
([voice](../brand/design-system/project/voice.md#limits-and-disclaimers)). The footer said
"Our copy of a text is never the authentic version" until 2027-01-01, when the owner asked
for it to go.

The how-it-works page is written for someone who is not a developer, and it does not
name AI: the repair agent appears as "we prepare a fix, with the evidence for it", which
a person reviews (the owner's call, 2026-12-21; a test checks it).

The words live in one place, `src/lawc/api/landing/copy.py`, one dictionary per
language with the same keys (a test checks that); the how-it-works page's keys start
with `how_`. The three pages share their top row and footer (`top.html`, `foot.html`). The guides and the API reference are
in English only, so the Dutch page says "(Engels)" beside each link to them, as the
[voice](../brand/design-system/project/voice.md) asks. Below 640px the two quiet links
in the top row hide, because the cards repeat them.

### 2.1 The promises and the example

The owner asked for the four sections at the bottom on 2027-01-01 and approved their words
in both languages ([mockup record](../brand/design-system/mockups/270101-landing-page-sections/README.md)).

**A promise is on the page only when a test or a metric holds it.** When one of these tests
goes or changes its meaning, the sentence goes too.

| Promise | Held by |
| --- | --- |
| A day that fails our checks is not published, and the last good data stays | `test_publish.py::test_a_run_that_is_not_publishable_writes_only_its_verdict`, `test_pipeline_acceptance.py` |
| Each change is sent on the day we publish it | `test_dispatch.py::test_a_published_event_becomes_one_delivery_with_the_feeds_event`; the dispatcher runs every minute |
| We keep trying for about three days | `test_delivery.py::test_the_retry_schedule_spans_about_three_days_with_jitter` |
| A new version never replaces an old one; the law on any date we hold | `test_works.py::test_versions_list_every_version_with_its_four_kinds_of_date`, `::test_as_of_across_a_validity_boundary_returns_the_text_valid_on_each_side` |
| An address for each law and article that stays when the text changes | `test_works.py::test_one_provision_as_of_each_side_of_the_boundary`; unique (`work_id`, `path`) in `provision` |
| Official source and licence | `test_works.py::test_a_works_document_carries_the_work_version_provisions_and_provenance`, `test_api_provenance.py` |
| When each source was last updated, and if a day was held back | `test_api_meta.py::test_status_reports_the_latest_run_verdict_and_published_run`, `::test_each_verdict_has_a_client_facing_reason` |

Two sentences stay off the page because the code does not hold them: "Nothing we publish is
overwritten" (a correction changes a text in place) and "the day we find it" (a held day goes
out when a person releases it).

**The example is real, and word for word.** Each language has its own, and its official
number links to the official page.

| Page | Change | Source and licence |
| --- | --- | --- |
| English | Article 11 of the Technical Standards on Strong Customer Authentication, replaced by FCA 2025/62 from 19 March 2026 | Financial Conduct Authority, Open Government Licence v3.0 |
| Dutch | Article 3, part e, of BWBR0053494, from 20 December 2026 | BWB, CC0 1.0 |

The FCA's own instrument strikes out the whole old article and underlines the new one. So the
marks on the page are our own comparison of the two texts, word by word, and not the FCA's.
The page ends the removed conditions with "…" after the first.

The FCA's terms allow the text to be reused under the Open Government Licence (clause 25) and
ask every copy to name the FCA as the source (26), which the page does in words. The licence's
name links to its text, as that licence asks. The terms also allow a link that suggests no
approval (46 and 47). The page uses no FCA logo.

The United Kingdom is not live yet. The owner wants the FCA example on the page already, with
no line beside it that says so: "the uk will be present soon enough" (2027-01-01). When the UK
goes live, "What we cover" gets its line.

## 3. The language

The server picks the language for each request to any of the pages, in this order:

1. **`?lang=en` or `?lang=nl`** in the URL. The language switch in the top row is two
   plain links to `/?lang=en` and `/?lang=nl` (on the other two pages, `/how-it-works?lang=` and
   `/updates?lang=`), so it works without scripts. The links between the pages, the name
   included, carry the page's own `?lang=`, so a reader stays in the language they are
   reading. Any other
   value is ignored, and the page never repeats the query back.
2. **The browser's `Accept-Language` header:** the first of English and Dutch in the
   order of its `q` values. A missing, empty or malformed header, or one that names
   neither language, gives English.

The answer sets `<html lang>` to the language served and sends `Content-Language` and
`Vary: Accept-Language`, so a cache keeps the two apart. An error answer from `/` (a
`405` for another method, a `413`, a `500`) carries no `Vary`. That is safe: its body is
the same problem in any language. There is no cookie and no new setting. The choice is not remembered: the next visit to `/` goes by the browser again.
The web app at `/app` picks its own language as before
([web app §10.3](web-app.md#103-languages)).

## 4. The action, and the session check

The served page always says "Sign in". `landing.js` then asks
`GET /app/api/session`, the endpoint the web app itself uses, with the browser's own
cookies. The session cookie has `Path=/app`, and a browser sends it with that request
whatever page started it. A `200` changes the action's words to "Open your account"
("Open je account"); anything else, a `401` included, leaves "Sign in". Both go to
`/app/`, which already sends a signed-out visitor to its sign-in screen.

- **No new auth path:** the page reads no cookie on the server and adds no endpoint.
- **Scripts off:** the action stays "Sign in", which is right for most visitors and
  still takes a signed-in one to the app.
- **Side effect:** a visit with a live session counts as activity, like any call to
  `/app/api`, so it can postpone the session's idle end
  ([web app §4](web-app.md#4-sessions)).
- The script reads only the response's status. It never reads or keeps the CSRF token.

## 5. Headers and files

`/`, `/how-it-works` and `/updates` answer `GET` and `HEAD`, which uptime checks and link previews use: the same
status and headers, without a body. It is served with the web app's policy, the
strictest on the origin:

- `Content-Security-Policy: default-src 'self'; script-src 'self' https://static.cloudflareinsights.com; style-src 'self';
  img-src 'self' data:; font-src 'self'; connect-src 'self'; frame-ancestors 'none';
  base-uri 'none'; form-action 'self'`. Like `/docs` and `/guides`, no script runs
  inline; unlike them, no style is inline either. The one other host is Cloudflare's Web
  Analytics beacon, which Cloudflare adds to every HTML page and which reports to this
  origin's `/cdn-cgi/rum`; the home server counts visits with it (since 2026-12-21).
- `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`,
  `Cache-Control: no-cache`.

Its files live in `src/lawc/api/static/landing/` and are served under
`/static/landing/` like the reference's (`no-cache`):

| File | What it is |
| --- | --- |
| `landing.css` | the page's styles, from the design system's roles only |
| `landing.js` | puts `.dark` on `<html>` from `prefers-color-scheme`, and the session check of §4 |
| `coverage.css`, `coverage.js` | the updates page's charts, whose styles the coverage guide shares, and the reading under the pointer ([§7](#7-the-updates-page)) |
| `tokens.css` | generated from `brand/design-system/project/tokens.json` with `--font-base fonts` |
| `fonts/` | copies of the design system's four font files, and beside them the three SIL Open Font License texts that must go with every copy (OFL 1.1, condition 2) |

Nothing loads from another host. When the design system's tokens or fonts change,
regenerate the copy:

```bash
python3 scripts/design_preview.py brand/design-system \
  --tokens-css src/lawc/api/static/landing/tokens.css --font-base fonts
cp brand/design-system/project/fonts/*.woff2 src/lawc/api/static/landing/fonts/
cp brand/design-system/project/licenses/*-OFL.txt src/lawc/api/static/landing/fonts/
```

A test fails when any copy differs from what these commands make.

## 6. Checks

| Where | What it checks |
| --- | --- |
| `tests/api/test_api_landing.py` | `/` answers 200 HTML with the three links; the language order of §3, `Vary` and `lang`; that an unknown `lang` is not reflected; the headers, and `HEAD` answering like `GET`; nothing loaded from another host by the page or its files, and the example's official page and its licence as the only links that leave the site; that the words in both languages have the same keys; that the token, font and licence copies are current; and that `/app`, `/app/api`, `/docs`, `/guides`, `/v1`, `/healthz`, `/metrics`, `/problems/*` and an unknown path answer as before; that `/how-it-works` answers in both languages with the same headers and nothing inline or from another host, that the two pages link to each other in the reader's language, and that it does not name AI; that `/updates` answers in both languages with the same headers, and `HEAD` like `GET` |
| `tests/api/test_api_landing.py`, section 8 | the order of the sections; that the example shows added, removed and changed words, each named for a screen reader; that the two texts inside the English example are the FCA's; that the source, the licence and the official link are on the page |
| `tests/api/test_product_voice.py` | that no public text carries a disclaimer, or warns that a text can be wrong or late |
| `tests/api/test_api_coverage.py` | that each portal called live is registered and enabled, and has its words; that the days run without a gap; that every figure is on the page in each language's notation; that the planned portal has no date; that a longer history and a falling total still draw |
| `tests/scripts/test_coverage_figures.py` | that the counters agree with the real models, checks and registry; a day's end in Amsterdam time; what an update counts again; that the file is as the script writes it |
| `web/e2e/landing.spec.ts` (CI's `e2e` job) | in a browser: "Sign in" for a visitor and with scripts off, "Open your account" after signing in (then signing out), the Dutch page, axe in light and dark at 1280px and 375px in both languages with no serious finding, no sideways scroll, no CSP violation, and no request to another host; the updates page with scripts off, and its reading under the pointer; the same audit for the how-it-works and updates pages in both languages, each reached by its link on the landing page |

## 7. The updates page

`GET /updates` shows how much Constanto holds and how fast it grows. The owner picked its
look on 2027-01-01, first for the landing page, and then gave it a page of its own
([mockup record](../brand/design-system/mockups/270101-coverage-section/README.md)). Its
look is the `Updates` card, and the owner approved it and its words in both languages the
same day.

**One file of figures.** Every counted number comes from
`src/lawc/api/landing/coverage_figures.json`, one line per Amsterdam day, and the page
says on which day it was counted. Only the number of languages and of formats is written in
the words (`copy.py`), so a portal in a new language changes those by hand. The coverage guide (`/guides/coverage/`) is built from the
same file and the same chart, so the two pages agree.

| Figure | What is counted | From |
| --- | --- | --- |
| Documents | works that are not withdrawn, per source | `lawc_source_documents` in Prometheus |
| Texts | versions of those works, in each language | `lawc_source_texts` |
| Kinds | work types with at least one document | `lawc_source_documents` |
| Portals | the first day that main held `enabled = true` in the source's `source.toml`, without `collect_only = true`, unless it is off at the count | git |
| Metadata fields | fields of the API's `Work`, `Version`, `Provenance`, `Licence`, `Identifier`, `Provision`, `UnappliedEffect` and `MissingVersion` | git |
| Checks | members of `Check` in `lawc.health.checks` | git |
| Automated tests | test functions in `tests/` and `web/` | git |
| Updates shipped | pull requests merged into main, documentation included | git |

A publisher withdraws documents too, so a day's total can be lower than the day before. The
metric began on 2026-12-29. The documents of earlier days were counted once in the database,
by the same rule.

**To count again**, from a checkout with its full history and a network that reaches
Prometheus (the count fetches main first, and refuses a shallow checkout):

```bash
uv run python scripts/coverage_figures.py --prometheus http://HOST:9090
uv run python scripts/coverage_figures.py --check    # every day but the last, against git
```

Commit the file; the pages change with the next deploy, as a merge alone may only build the
image ([operations §2](operations.md#2-deploying-and-upgrading)). Do this when a portal goes live, a
milestone passes, or the date on the page looks old.

A day that ended while the metric was missing takes its last value of that day.

**A portal appears on the page** once it is switched on and holds documents. Until then the
count records it and the page leaves it out, so a recount is safe while a portal is being
filled.

**A portal that is switched off** leaves the page in silence, because the page promotes the
service and keeps no record (the owner, 2027-01-01,
[mockup record](../brand/design-system/mockups/270101-updates-page-two-choices/README.md)).
The next count lists it under `off` in the file. From then on it has no step, no pin and no
place in the number of portals. Its documents are still served, so they stay in the totals
and in the documents chart, and its row in the coverage guide has no day. A stop that starts
and ends between two counts never shows. Once the portal is on again, the next count puts it
back with its first day.

**When a new portal goes live**, `coverage.py` needs its two names in `copy.py`
(`portal_<key>` and `portal_<key>_short`, in both languages) and a layer tone from the
design system. Until it has them the page does not render, so the tests fail. If it was the
planned one, change `coverage_planned_country` too.

**The drawing.** `coverage.py` draws the charts as SVG on the server, with positions in
percent and text in pixels, so a chart fits any width and reads the same with scripts off.
`coverage.js` only moves a line to the day under the pointer and shows that day's sentence,
which it takes from the table's rows.
