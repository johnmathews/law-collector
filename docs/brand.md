# Brand and design system

**Status:** active. **Last updated:** 2027-01-02. **Last verified:** 2027-01-02 ([the gate, the name test and the addresses; the renders and axe are of 2026-12-31](#5-verification)). **Covers:** `brand/**`, `scripts/check_design_system.py`, `scripts/design_preview.py`. **Supersedes:** none.

> Purpose
>
> Where Constanto's brand lives, how its design system is kept and published, how
> the web app uses it, and how to change it. Read it before designing any page, screen
> or email.

## 1. The direction

The direction is called Reading room: warm and quiet, like Readwise and Notion. A paper
canvas (`#fbfaf7`), near-black ink, Instrument Sans for the interface, Literata for law
text, JetBrains Mono for keys, and one marker yellow that only ever means "this text
changed". It takes clear key and usage screens from Stripe's dashboard, plain friendly
copy from Monzo and Wise, and plain language and accessibility discipline from GOV.UK
and overheid.nl. It avoids legal clichés (navy and gold, gavels, scales, columns) and
the template look. The owner picked it on 2026-12-15 from three directions; the brief,
the options and the decision are in the
[mockup's record](../brand/design-system/mockups/261215-brand-direction/README.md).

### 1.1 The name and the taglines

The owner chose the name **Constanto** on 2026-12-31. It says what customers pay for,
reliability, and it isn't tied to law or to one region, because the scope will grow.

| Use | Copy |
| --- | --- |
| Main tagline | We handle upstream. |
| Headline for legal and compliance readers | Sources change. Constanto doesn't. |
| Description, while the product covers Dutch and EU law | Constanto gives you Dutch and EU legislation through one reliable API, with every version kept and every change tracked, down to the article. |
| Description, once it covers other public documents | Constanto gives you public documents from official sources through one reliable API, with every version kept and every change tracked. |

How to use them is in the [voice](../brand/design-system/project/voice.md#name-and-taglines).

What each address does (the `www.` name of each `constanto` domain redirects too):

| Address | What it does |
| --- | --- |
| `constanto.eu` | The main address: serves the site, the web app and the API over HTTPS |
| `constanto.dev` | Redirects to `constanto.eu`. Developer pages of its own may come later |
| `constanto.nl`, `constanto.co.uk`, `constanto.uk` | Redirect to `constanto.eu` |
| `law.itsa-pizza.com` (the old address) | Redirects its pages to `constanto.eu` and still serves the API, with no end date |

The redirects are temporary ones (302, or 307 for a request that isn't a GET). API requests to the old address aren't redirected,
because many clients drop their `Authorization` header when a redirect changes the host.

The product shows the name Constanto. The name lives in these places, and
[`test_product_name.py`](../tests/api/test_product_name.py) fails when they differ:

- [`src/lawc/product.py`](../src/lawc/product.py), for the API, its pages, the
  webhooks and the daily email;
- `app.name` in [`web/src/i18n/en.ts`](../web/src/i18n/en.ts), which the Dutch texts link
  to, and the page title in `web/index.html`;
- `name` and `meta.productName` in `tokens.json`, and the title in `design-system.json`;
- the guides' prose and `docs-site/zensical.toml`.

The project keeps the name law-collector, and so do the identifiers that machines and other
people's configurations depend on: the `lawc` package, the authentication realm, the
User-Agents of the webhooks and of our calls to GitHub, Grafana and the mail service, the metrics, the
image and the repository. The portals we collect from see `Constanto/<version>`
([fetch layer §2.3](fetch-layer.md#23-who-we-say-we-are)).

## 2. The design system

The design system is a private claude.ai artifact:
<https://claude.ai/artifact/FsVp9s4jZ9Xm49Lpnu482E>. It holds the brand book (README
and Voice), the tokens in a light and a dark theme, 17 components with live previews in
English and Dutch, and the three font families. Agents designing for Constanto read its
README first.

Its source lives in this repository, at the same paths the artifact uses:

| Path | Contents |
| --- | --- |
| `brand/design-system/SYSTEM.md` | The artifact's URL and slug |
| `brand/design-system/checks.json` | The gate's settings: required components, extra contrast pairs, banned words, group order |
| `brand/design-system/tokens.css` | Generated from `tokens.json` for the web app: dark on `.dark`, fonts from `project/fonts/` |
| `brand/design-system/project/design-system.json` | The artifact's index: title, namespace, last change |
| `brand/design-system/project/tokens.json` | Every colour, type style, space, radius and shadow, each with a usage note |
| `brand/design-system/project/README.md`, `voice.md` | The brand book and the voice (English and Dutch) |
| `brand/design-system/project/components/<Name>/` | Each component's `README.md` and `preview.html` |
| `brand/design-system/project/fonts/`, `licenses/` | The four woff2 files and their SIL Open Font License texts |
| `brand/design-system/mockups/` | Design questions, each with its options and the decision |

The components: AppShell, Card, Button, LanguageSwitch, TextField, SignIn, KeyList,
KeyReveal, UsageChart, WatchList, WatchForm, ChangeHighlight, Notice, Dialog,
EmptyState, Landing (the public page at `/`), HowItWorks (`/how-it-works`) and Updates
(`/updates`), plus the Cover.

### 2.1 The calls the brand makes

| Call | Decision | Why |
| --- | --- | --- |
| Themes | Light and dark, following the system setting; no switch in the MVP | The owner's brief |
| Languages | English and Dutch; Dutch says "je", never "u" | Warm and approachable; the owner can veto it ([voice](../brand/design-system/project/voice.md)) |
| The word for a watch in Dutch | "volgopdracht" | Not "abonnement" (billing) or "bewaking" (security); the owner can veto it |
| The marker | `changed-surface` means only "this text changed", with a `changed-edge` underline | One meaning per colour; the underline makes it visible without colour |
| Added and removed | Where old and new words stand together: added words green with an underline, removed words red with a line through them, replaced words in the marker (since 2027-01-01; before, removed words were never struck through) | The owner wants an example to show all three at a glance |
| Success | No green: a done notice is `tile` with a check icon | A second meaning colour would compete with the marker; `added-surface` is for a law's words only |
| Fonts | Self-hosted, Latin subset, SIL OFL | The web app's CSP is `font-src 'self'`; the owner asked for open licences |

### 2.2 Values that moved from the mockup

The gate measures contrast in both themes. Direction A's values passed except these:

| Token | Mockup | Now | Why |
| --- | --- | --- | --- |
| `chart-bar` light | `#d9d3c6` | `#8c7f6a` | The bars carry meaning and need 3:1 on `panel`; the mockup's was 1.5:1 |
| `chart-bar` dark | none | `#a39a8a` | 5.7:1 on `panel` |
| `control-border` dark | about `#77726a` | `#7d786f` | Clears 3:1 on `tile` too (3.2:1), not only on `canvas` and `panel` |
| `changed-surface` dark | none | `#6b5512` | A dark marker that keeps `ink` at 5.9:1 |
| `changed-edge` | none | `#9a7300` / `#d9b13f` | New: the marker's underline, 3:1 on `panel` and on the marker |
| `added-surface` | none | `#d5f0dc` / `#1d4a2d` | New: `ink` on it 13.3:1 and 8.3:1 |
| `added-edge` | none | `#2b7a45` / `#5fbf82` | New: 5.3:1 and 6.9:1 on `panel` |
| `removed-surface`, `removed-ink` | none | `#fbdedb`, `#a3211b` / `#58241f`, `#ffb3aa` | New: the words on their surface 5.9:1 and 7.3:1 |
| `link` dark | about `#9db4f5` | `#9db4f5` | Unchanged; 7.7:1 on `panel` |

## 3. Changing it

1. Edit the files under `brand/design-system/project/`. A visual change starts as a
   mockup in `brand/design-system/mockups/` and waits for the owner's pick.
2. Run the gate: `python3 scripts/check_design_system.py brand/design-system --complete`.
3. When `tokens.json` changes, regenerate `tokens.css`:
   `python3 scripts/design_preview.py brand/design-system --tokens-css brand/design-system/tokens.css --font-base project/fonts`,
   and the web app's copy of it.
4. Check phone width with the design-system skill's `render_previews.mjs` at 375px, and
   look at the images. Only the cover may overflow.
5. After the change merges, publish only the changed files to the artifact
   (`publish_files`, mode `patch`, each file `as` its path under `brand/design-system/`).
   Send `project/design-system.json` last, and only when its own keys change.

Edits made on the artifact page are not in the repository. Read the changed files back
before editing here.

`scripts/check_design_system.py` and `scripts/design_preview.py` are copies of the
design-system skill's scripts, kept byte-identical so their version check can say when a
copy is behind. Fixes go to the skill, then are copied here.

## 4. How the web app uses it

- The app imports a copy of `tokens.css`, regenerated with `--font-base` pointing at
  its own copy of the four font files, and sets `.dark` on `<html>` from
  `prefers-color-scheme`. Every colour, space and radius in the app is a `var(--…)` of a
  role in `tokens.json`; type uses the `.type-…` classes or the same values.
- Components follow the cards of the same name. Behaviour (Dialog, Select) comes from
  Reka UI, styled with the tokens.
- The app's own section of [the web app document](web-app.md) describes the frontend.
- The landing page at `/`, the how-it-works page and the updates page are plain HTML on their
  own copy of `tokens.css` and the fonts, served by the API from `src/lawc/api/static/landing/`; a test fails when the copy is
  stale ([landing page §5](landing-page.md#5-headers-and-files)).

## 5. Verification

On 2027-01-02, for the mockup of removed and new words in one publication
(`mockups/270102-removed-text-in-amendments/`): the gate with `--complete` passes. No card or token changed.

On 2027-01-01, for the Landing card's four new sections, and the added and removed words of
ChangeHighlight:

- The gate with `--complete` passes, with the four new colours among the measured pairs.
- The built page was looked at in both languages, in light and dark, at 1280px, 800px and
  375px, and does not scroll sideways.
- The artifact is republished after the merge ([§3](#3-changing-it), step 5).

On 2027-01-01, for the new Updates card, the links to it on the Landing and HowItWorks cards,
and the wider use of `chart-bar`:

- The gate with `--complete` passes with Updates among the required components. No colour
  value changed, so the measured pairs hold.
- The built page passed axe in both themes at 1280px and 375px in both languages, and does
  not scroll sideways. The images were looked at.
- The artifact is republished after the merge ([§3](#3-changing-it), step 5).

On 2027-01-01, for the voice's new section "Limits and disclaimers" and the reworded footer
of the Landing and HowItWorks cards:

- The gate with `--complete` passes, and refuses the old footer's words.
- No token or layout changed, so the cards were not rendered again.
- The artifact is republished after the merge ([§3](#3-changing-it), step 5).

On 2027-01-01, after the switch to `constanto.eu`. No card or token changed, so the renders
and axe of the day before still hold:

- The gate with `--complete` and `test_product_name.py` pass, and `tokens.css` is what
  `tokens.json` gives.
- Every address in [§1.1](#11-the-name-and-the-taglines), and the `www.` name of each
  `constanto` domain, answers from outside as the table says.

On 2026-12-31, after the cards took the name Constanto:

- The gate with `--complete` passes, and so does `test_product_name.py`.
- `render_previews.mjs` at 375px and 1,000px, in light and dark: only the cover scrolls
  sideways. The AppShell, SignIn, Landing and HowItWorks images were looked at.
- All 11 browser tests pass, with axe on the landing and how-it-works pages in both
  languages and themes.

On 2026-12-21, for the HowItWorks card
([mockup record](../brand/design-system/mockups/261221-how-it-works-page/README.md)):

- The gate with `--complete` passes with HowItWorks among the required components.
- `render_previews.mjs` at 375px and 1,000px, in light and dark: only the cover scrolls
  sideways. The HowItWorks and Landing images were looked at.
- The page the card draws, served by the API, has no serious or critical axe finding in
  English and Dutch, in light and dark, at 1280px and 375px, and no sideways scroll at
  375px (`web/e2e/landing.spec.ts`).
- The artifact is republished after the merge ([§3](#3-changing-it), step 5).

On 2026-12-17, for the Landing card (W33):

- The gate with `--complete` passes with Landing among the required components.
- `render_previews.mjs` at 375px and 1,000px, in light and dark: only the cover scrolls
  sideways. The Landing images were looked at.
- The page the card draws, served by the API, has no serious or critical axe finding in
  English and Dutch, in light and dark, at 1280px and 375px, and no sideways scroll at
  375px (`web/e2e/landing.spec.ts`).
- The artifact is republished after the merge ([§3](#3-changing-it), step 5).

On 2026-12-15:

- The gate with `--complete` passes: token shapes, every contrast pair in
  `checks.json` in both themes, banned words, all 15 components plus the cover.
- `render_previews.mjs` at 375px and at 1,000px, in light and dark: no preview scrolls
  sideways except the cover, which is a fixed 960px picture by design. Each image was
  looked at.
- The artifact was published from these files and opened.
