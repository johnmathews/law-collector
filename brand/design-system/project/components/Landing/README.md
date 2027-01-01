The landing page at `/`: the public front door that says what Constanto is and sends the reader on to the API reference, the guides or their account, in English or Dutch.

## Use

- **Top row:** the product name in the sans at 17px 700, linking to `/` in the page's language. At the right: three quiet links in `type-label` ink ("How it works", "Updates", "API reference", "Guides"), the LanguageSwitch, and one primary Button, the page's only one. Below 640px the quiet links hide (the cards and the links in the page repeat them), and the switch and button wrap under the name together when they don't fit beside it.
- **The action** goes to `/app/` and reads "Sign in" / "Inloggen". When the web app's session endpoint answers 200, it reads "Open your account" / "Open je account". It never says "Sign up": accounts are by invitation in the beta.
- **Hero:** a `type-caption` kicker in `ink-secondary` ("Invite-only beta"), the headline in `type-display` ("Dutch and EU law, as data", the SignIn page's headline), one `type-body-large` paragraph in `ink-secondary`, and under it a 600-weight `link` to the HowItWorks page ("How Constanto works", `/how-it-works?lang=`). Below 640px the headline drops to `type-title-1` size.
- **Start here:** three link Cards in a grid (one column on a phone). Each whole card is the link: a `type-title-2` name with an arrow icon, one sentence in `ink-secondary`, and its path in `type-code`. A card takes a `tile` fill on hover.
- **What you get** (three facts, `type-title-3` and one sentence each, no cards) and **What we cover** (a definition list: jurisdiction, then its sources, and under it a 600-weight `link` to the Updates page, "See our latest updates").
- **What you can count on:** six promises, each a `type-title-3` and one or two sentences in `ink-secondary`, in one `tile` panel: three across, two on a tablet, one on a phone. A promise is on the page only when a test or a metric holds it (`docs/landing-page.md` §2.1).
- **What the data looks like:** the HowItWorks step tiles without a number: laws, versions, articles and changes. **Who it's for:** three facts, no cards.
- **What a change looks like:** one real change as the ChangeHighlight card, comparing old and new words, with its facts beside it (below it from 860px down): what happened, the official number as a `link` to the official page, the source by name, and the licence as a `link` to its text. The English page and the Dutch page each have an example in their own language.
- **Footer** in `type-caption` `ink-secondary`: the beta, and a `link` to provenance in the guides.
- Sections are divided by a 1px `line` rule. The page is at most 1040px wide, with `space-12` sides on desktop and `space-4` on a phone.
- The Dutch page puts "(Engels)" after every link to the guides or the reference, as the voice asks.

## States

- **Visitor, and scripts off:** "Sign in". **Signed in:** "Open your account". Both go to `/app/`.
- **Languages:** the switch is two links (`/?lang=en`, `/?lang=nl`) with `aria-current` on the page's own language, so it works without scripts. This is the LanguageSwitch drawn as links: it sets no stored choice.
- Light and dark follow the system setting (`.dark` on `<html>`, set by the page's script). With scripts off the page is light.

## You provide

The page's language, chosen by the server, and the words from the same catalogue. The server serves the static files under the web app's Content-Security-Policy: no inline script or style, and nothing from another host (`docs/landing-page.md`).
