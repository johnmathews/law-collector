# Landing page at the root

**Question:** what the page at `/` looks like and says. The paths stay as they are (`/docs`, `/guides`, `/app`), and the system's tokens and components stay as they are.

**Status:** decided

**Link:** none. The options were shown to the owner as screenshots in the W33 session (desktop and phone, light and dark).

## Options

- **A.** One column: the name, two quiet links and the one primary action along the top; the headline in `type-display` and one sentence; three link cards (API reference, guides, your account); three facts; the coverage; a footer on the beta and provenance. (Recommended: quiet like the sign-in page, and it reads the same on a phone.)
- **B.** The same page, with a real request and its shortened answer (the resolve example from the getting-started guide) beside the headline.

## Decision

**A**, picked by the owner on 2026-12-17 (W33). The English words were approved as drafted. The owner also asked for English and Dutch, so the page gets the LanguageSwitch as two links (`/?lang=en`, `/?lang=nl`), which work with scripts off. The Dutch words follow `voice.md`. The owner approved them on 2026-12-17 from screenshots of the built page (desktop and phone), picking "Approve the Dutch". The page became the system's `Landing` card.

## Rounds

- **1, 2026-12-17:** options A and B. Fixed before showing: B's code wrapped badly, and on a phone the top row wrapped (the two quiet links now hide below 640px, as the cards repeat them).
- **2, 2026-12-17:** A picked, English approved, Dutch asked for.
- **3, 2026-12-17:** the built page in English and Dutch, with the switch; on a phone the name no longer breaks and the switch and button wrap together. Dutch approved.
