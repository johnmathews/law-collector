This is the Constanto design system. A design system is a product's design language (its colour, type, spacing, shapes and voice), the components built from it, and the rules for using them. Constanto collects Dutch and EU legislation and gazettes every day, tracks changes article by article, and serves them through an API. Its web app at `/app` is where subscribers manage their API keys, see their usage and set up watches, and its public landing page at `/` says what it is and links to the API reference, the guides and the app.

This document shows each part of that web app in light and dark, in English and Dutch. New screens are built from it, and the app is checked against it. It does not describe how the API works, the data model or the code. It is also not a picture of every screen. The published copy is the claude.ai artifact <https://claude.ai/artifact/FsVp9s4jZ9Xm49Lpnu482E>. The source lives in the repository under `brand/design-system/`.

The direction is called Reading room. It is quiet, like Readwise and Notion: a warm paper canvas, near-black ink, good reading type for law text, and one marker yellow that always means "this changed", with a green and a red beside it only where old and new words of a law stand together. The warmth comes from the paper, the type and plain words, never from extra colour. It takes clear key and usage screens from Stripe's dashboard (without the gradients), plain friendly copy and generous space from Monzo and Wise (without the loud colours), and plain language and accessibility discipline from GOV.UK and overheid.nl (without the institutional look).

## The name

The product's name is **Constanto**, with the tagline "We handle upstream." The Voice section has the taglines, the descriptions and when to use each. Set the name in plain type with a capital C, never as a logo.

In this system the name is in `tokens.json` (`name` and `meta.productName`), the title in `design-system.json` and the preview copy. The web app takes it from `app.name` in `en.ts`. The repository's `tests/api/test_product_name.py` fails when a copy differs or a component preview shows a former name. law-collector is still the name of the repository and of identifiers in the code.

## Content fundamentals

- Calm, plain and exact. "We" for the team behind Constanto, "you" for the reader. In Dutch, "je", never "u". The full rules and a table of real rewrites are in the Voice section.
- Sentence case everywhere, buttons and headings included. Never uppercase letter-spaced labels.
- Numbers in figures and in full: "1,000 requests", "25 watches", never "1k". Dutch writes "1.000".
- Dates written out: "2 December 2026", "2 december 2026". Quotas and usage run on UTC days and say so ("resets at 00:00 UTC"). Other times show in the reader's own zone with its name ("16:40 CET").
- Machine strings (key prefixes, URLs, request ids) in `type-code`. Law text in `type-law-text`, in the language it was published in, never translated.
- No exclamation marks.

## Visual foundations

### Colour

- The page is `canvas`; cards, dialogs and inputs are `panel`; quiet fills (the active nav item, hover, the key box, info notices) are `tile`. A card stands off the page by its fill and a 1px `line` edge. Cards have no shadow.
- Text is `ink`. Supporting text is `ink-secondary`, at 13px or larger. Both clear 4.5:1 on `canvas`, `panel` and `tile` in both themes.
- Every control has a 1px `control-border` edge: inputs, selects, the secondary button, the language switch. `line` is for dividers only and is never a control's edge.
- The primary button is an `ink` fill with `on-ink` text. There is no brand hue: ink is the brand.
- `link` (a quiet blue) is for text links only, always underlined.
- **The marker means one thing.** `changed-surface` with its `changed-edge` underline marks words of a law that changed (ChangeHighlight), and nothing else: not search hits, not selection, not warnings, not the cover. The same holds for `added-surface` (words a change added) and `removed-surface` (words it removed).
- `error-ink` is for errors and the danger button only, always with an icon and words. Success has no colour of its own: a done Notice is `tile` with a check icon.
- `chart-bar` is for charts only: the usage chart's bars, and the lines and one layer of the updates page's charts. The quota line is `ink`.
- The dialog's scrim is `rgba(28, 27, 25, 0.45)` in both themes (a colour token can't carry alpha here).
- Every pair is measured, not eyeballed. `checks.json` beside this system lists the pairs the gate checks in both themes.

### Type

- **Instrument Sans** for the whole interface, as a variable font (400 to 700). **Literata** (`type-law-text`) for excerpts of law text only. **JetBrains Mono** (`type-code`) for keys, URLs, ids and HTTP paths. All three are under the SIL Open Font License and are self-hosted from `fonts/`: the app's CSP is `font-src 'self'`, so nothing loads from Google Fonts. The files hold the Latin subset, which covers English and Dutch; a rarer letter in EU law text falls back to Georgia.
- One page title per screen in `type-title-1`. Card and dialog titles in `type-title-2`, row names in `type-title-3`. `type-display` only on the sign-in page.
- `type-body` for running text, `type-body-large` for the sentence under a page title and a dialog's body, `type-label` for labels and buttons, `type-caption` for hints, facts and timestamps. Nothing is smaller than 13px. Inputs are 16px.

### Space and shape

- 4px steps. `space-4` gutters on a phone, `space-6` between cards and inside them on desktop, `space-12` page padding on desktop.
- `radius-sm` (4px) for the marker and chart bars, `radius-md` (10px) for controls and nav items, `radius-lg` (14px) for cards and dialogs, `radius-full` for pills and the language switch.
- `shadow-pop` only on what floats: dialogs and menus.

### Layout

- A quiet side nav on `canvas` (AppShell), the page title and its one primary action, then cards on `canvas`, at most 960px wide. Below 640px the nav stacks above the page. Nothing scrolls sideways.
- Lists (keys, watches) are rows in one card, divided by `line`. On a phone each row's facts and action wrap under its name.

### Themes

- Light and dark follow the system setting (`prefers-color-scheme`). There is no theme switch in the MVP. In the app, `tokens.css` puts dark on the `.dark` class on `<html>`, which the app sets from the media query and updates when it changes.

### States

- Focus is a solid 2px `focus` ring at a 2px offset on every focusable thing. The offset puts it on the surface around the control, so it shows around the ink-filled primary button too.
- Hover gives quiet things a `tile` fill and moves the primary's fill to `ink-secondary`.
- Work in progress keeps full colour and says what is happening ("Creating key…"). Only a control that can't be used fades, to 40%, and keeps its focus (`aria-disabled`), with the reason in words nearby.
- Motion is short colour changes, and all of it stops under `prefers-reduced-motion`.

### Accessibility

- WCAG 2.2 AA is the floor: contrast as above, 44px targets for primary controls (36px for compact row actions), visible labels, errors in words linked to their fields, a skip link, landmarks, and `lang` on every piece of text in another language.
- Nothing is told by colour alone: errors have icons and words, the marker has an underline and hidden "Changed:" text, added words an underline and removed words a line through them, a watch's state is written out, and the usage chart has a table.

## Iconography

Icons are inline SVG on a 24px grid with 1.75px round-capped strokes in `currentColor`, drawn at 16 to 20px beside words. The app draws its few icons itself and loads no icon library: info, error, check, copy, external link and chevron. An icon never stands alone without an accessible name, and never replaces a word the reader must read. There is no logo: the product name is set in Instrument Sans at 700.

## Using it in the web app

- `brand/design-system/tokens.css` is generated from `tokens.json` (`python3 scripts/design_preview.py brand/design-system --tokens-css brand/design-system/tokens.css --font-base project/fonts`). It declares every token as a CSS variable (`var(--ink)`, `var(--space-4)`, `var(--font-sans)`), dark on `.dark`, the type styles as classes (`.type-body`, `.type-law-text`) and the `@font-face` rules.
- Copy the four files in `fonts/` into the app and regenerate its copy of `tokens.css` with `--font-base` pointing at them.
- Build components from these cards, on Reka UI where a component needs behaviour (Dialog, Select). The class names in the previews (`lc-…`) are examples, not an API.
