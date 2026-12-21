# How-it-works page and README overview

**Date:** 2026-12-21

## What

- A public page at `/how-it-works`, in English and Dutch, that explains law-collector to
  a business reader in plain words: what it does for them, the day in four steps, what
  happens when a source breaks, what they can count on, and who it is for. The landing
  page links to it twice: a third quiet link in the top row, and a link under the hero's
  paragraph (the one phones see, as the top-row links hide below 640px).
- The README gained "What it is", "How it works" (the daily run), "The self-healing
  loop" and the repair agent's security posture. Its status line was out of date (it
  said the collectors and the API were still being built).

## Decisions

- **The source of the words.** Both come from a summary the owner got from the
  documentation server. Each claim was checked against `docs/` before use. The
  README's status line adds what the summary leaves out: the stack runs on the home
  server (operations §11), but the repair agent is switched off there (operations §7).
- **Layout B** (mockup `261221-how-it-works-page`): the day as four numbered tiles and
  the breakdown story in a `tile` panel, over A's one-column list. The owner's pick.
- **No naming of AI** on the public page. The repair agent appears as "We prepare a fix,
  with the evidence for it", which a person reviews. The owner's call; a test checks
  that neither language names AI. The README, written for developers, still describes
  the agent.
- **Links keep the language.** The links between the two pages, the name included, carry
  the page's own `?lang=`. Without that, a reader who switched to Dutch and followed
  "Zo werkt het" would get the page in their browser's language. This changes the
  name link on `/` from `/` to `/?lang=…`.
- **Shared parts.** The two pages share their top row and footer as `top.html` and
  `foot.html`, so the two cannot drift. The page became the design system's
  `HowItWorks` card, and its previews (and the Landing card's) are now the served pages'
  HTML, rendered from the templates.

## After the merge

- The owner read the Dutch on the live page and approved it on 2026-12-21 ("fine for
  now").
- The design system artifact got the HowItWorks and Landing cards and the index the same
  evening (brand §3).
