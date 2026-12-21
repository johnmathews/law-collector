# Landing page

**Status:** active. **Last updated:** 2026-12-17. **Last verified:** 2026-12-17 ([the API tests, and the browser spec against the local stack](#6-checks)). **Covers:** `src/lawc/api/landing/**`, `src/lawc/api/static/landing/**`, `web/e2e/landing.spec.ts`. **Supersedes:** none.

> Purpose
>
> What the page at `/` says and links to, how it picks English or Dutch, how its one
> action learns whether the visitor is signed in, and the headers and files it is served
> with. Read it before changing the page's words, its look or its route.

## 1. In one paragraph

`GET /` answers with a static page that says what law-collector is and links to the API
reference (`/docs`), the guides (`/guides/`) and the web app (`/app/`). No path moved
when it arrived: the guides stay at `/guides`. The top-right action goes to `/app/` and
reads "Sign in", or "Open your account" once the page has asked the web app's existing
session endpoint and found a live session. The page is in English or Dutch, chosen on
the server, so it works the same with scripts off. Its look is the design system's
`Landing` card, and the owner approved its words on 2026-12-17
([mockup record](../brand/design-system/mockups/261217-landing-page/README.md)).

## 2. What it says

| Part | English | Dutch |
| --- | --- | --- |
| Top row | the name, "API reference", "Guides", the action | the name, "API-referentie (Engels)", "Handleidingen (Engels)", the action |
| Headline | Dutch and EU law, as data | Nederlands en Europees recht, als data |
| Start here | three cards: API reference, Guides, Your account | three cards: API-referentie (Engels), Handleidingen (Engels), Je account |
| Then | What you get (three facts), What we cover (the two jurisdictions) | Wat je krijgt, Wat we verzamelen |
| Footer | the invite-only beta, and a link to provenance in the guides | the same |

The words live in one place, `src/lawc/api/landing/copy.py`, one dictionary per
language with the same keys (a test checks that). The guides and the API reference are
in English only, so the Dutch page says "(Engels)" beside each link to them, as the
[voice](../brand/design-system/project/voice.md) asks. Below 640px the two quiet links
in the top row hide, because the cards repeat them.

## 3. The language

The server picks the language for each request, in this order:

1. **`?lang=en` or `?lang=nl`** in the URL. The language switch in the top row is two
   plain links to `/?lang=en` and `/?lang=nl`, so it works without scripts. Any other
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

`/` answers `GET` and `HEAD`, which uptime checks and link previews use: the same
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
| `tests/api/test_api_landing.py` | `/` answers 200 HTML with the three links; the language order of §3, `Vary` and `lang`; that an unknown `lang` is not reflected; the headers, and `HEAD` answering like `GET`; no URL to another host in the page or its files; that the words in both languages have the same keys; that the token, font and licence copies are current; and that `/app`, `/app/api`, `/docs`, `/guides`, `/v1`, `/healthz`, `/metrics`, `/problems/*` and an unknown path answer as before |
| `web/e2e/landing.spec.ts` (CI's `e2e` job) | in a browser: "Sign in" for a visitor and with scripts off, "Open your account" after signing in (then signing out), the Dutch page, axe in light and dark at 1280px and 375px in both languages with no serious finding, no sideways scroll, no CSP violation, and no request to another host |
