The how-it-works page at `/how-it-works`: a plain-language page for a business reader that says what law-collector does for them, how a day of collecting works, what happens when a source breaks, and what they can count on, in English or Dutch.

## Use

- **Top row, footer, language switch and action:** the same as the Landing card. The top row's "How it works" / "Zo werkt het" link carries `aria-current="page"` and a 2px underline. The switch links to `/how-it-works?lang=en` and `/how-it-works?lang=nl`, so it stays on the page.
- **Hero:** a `type-caption` kicker ("How it works"), the headline in `type-display` ("Official law, checked and kept current for you"), and one `type-body-large` paragraph in `ink-secondary`.
- **Sections,** divided by a 1px `line` rule like the Landing card's: What we do for you (three facts), What happens every day, When a source breaks, What you can count on (three facts), Who it's for (three facts), What we cover (the Landing card's definition list) and Start here (the Landing card's three link Cards, the guides first).
- **What happens every day:** a one-line intro in `ink-secondary`, then four numbered tiles in a row: `panel` fill, a 1px `line` border, `radius-lg`, and a 32px number disc in `ink` with `on-ink` figures. Two by two below 860px, one column below 640px. The list is an `<ol>`, so the order is in the markup; the discs are `aria-hidden`.
- **When a source breaks:** one `tile` panel (`radius-lg`, `space-8` padding, `space-5` on a phone) holding a lead sentence in the body-large size and four facts two by two (one column when the panel is narrower than two 340px columns).
- **Words:** in the voice, for a reader who is not a developer. No technical words where a plain one works, and no naming of AI: the owner's call (mockup 261221-how-it-works-page). Numbers in figures ("36 hours").
- The Dutch page puts "(Engels)" after every link to the guides or the reference, as the Landing card does.

## States

- **Visitor, and scripts off:** "Sign in". **Signed in:** "Open your account". Both go to `/app/`, as on the Landing card (the same script).
- **Languages:** chosen on the server, the same way as for `/`. Links between the two pages carry `?lang=`, so a reader stays in the language they are reading.
- Light and dark follow the system setting, as on the Landing card.

## You provide

The page's language, chosen by the server, and the words from the same catalogue as the Landing card (`src/lawc/api/landing/copy.py`, the `how_` keys). The page is served under the web app's Content-Security-Policy, like `/` (`docs/landing-page.md`).
