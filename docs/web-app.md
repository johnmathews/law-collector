# Subscriber web app

**Status:** active. **Last updated:** 2027-01-02. **Last verified:** 2027-01-02 ([the account tests](../tests/accounts/) against Postgres 17 and the web app's checks); 2027-01-01 ([all its browser tests](#12-verification)). **Covers:** `src/lawc/accounts/**`, `src/lawc/api/routes/account.py`, `src/lawc/db/models/accounts.py`, `web/**`. **Supersedes:** none.

> Purpose
>
> How a subscriber signs in to the web app at `/app` and manages their own API keys,
> usage and watches: accounts and the operator's commands, sessions, the cookie and the
> CSRF checks, sign-in throttling, the local demo account, the `/app/api` endpoints, how
> the built app is served, and the Vue app in `web/` itself. Why server-side sessions on the API's origin:
> [ADR-0017](adr/0017-web-sign-in-server-side-sessions.md).

## 1. In one paragraph

An **account** is a subscriber: an email, an argon2id password hash, and the API keys
it owns. The operator creates accounts with `lawc accounts create`; there is no sign-up
in the invite-only beta. The subscriber signs in at `/app` with email and password. The
API then starts a **session**: a random token in an `HttpOnly` cookie, of which Postgres
keeps only the SHA-256. The web app calls `/app/api` with that cookie to list, create
and revoke the account's keys, read their usage and manage their watches. Every call
that changes something also sends a CSRF token in a header. `/app/api` is not part of
the public `/v1` API and is not in its OpenAPI description.

## 2. Accounts and the operator's commands

| Command | Does |
| --- | --- |
| `lawc accounts create --email E [--username U] [--display-name N]` | creates an account; the password is typed twice at a prompt |
| `lawc accounts set-password --email E` | sets a new password; every session of the account ends |
| `lawc accounts disable --email E` | refuses its sign-in and ends its sessions; lists the keys it still holds |
| `lawc accounts list` | every account: email, username, name, created, disabled, active keys |
| `lawc accounts demo` | seeds the local demo account (section 7) |
| `lawc accounts prune [--batch N]` | deletes sign-in attempts past the throttling window and dead sessions (section 6) |

- **The password never goes on the command line,** where shell history and `ps` would
  keep it. `--password-stdin` reads one line from stdin instead of the prompt, for
  scripts.
- **A password has at least 12 characters** (at most 1,024). There is no password reset
  by email: the operator sets a new one.
- **The email is stored lowercase** and is the sign-in name. A username is optional
  and unique.
- **Disabling does not revoke keys.** The account's keys keep working on `/v1` until
  revoked with `lawc keys revoke`; the command prints their prefixes. An account is
  never deleted, so its keys keep their owner.
- **Passwords are hashed with argon2id** (`argon2-cffi`, RFC 9106's low-memory
  parameters). A hash made with weaker parameters is replaced at the next sign-in.

## 3. Signing in

`POST /app/api/session` with `{"email": ..., "password": ...}`:

1. The `Origin` check of section 5.
2. Throttling (section 6): refused with `429 sign-in-throttled` and `Retry-After`
   before the password is checked; otherwise the attempt is recorded as a failure.
3. The password check, with no database transaction open. An unknown email and a
   disabled account are checked against a dummy hash, so their answer takes as long as
   a wrong password's. A wrong password, an unknown email and a disabled account all
   get the same `401 sign-in-failed`. A match turns the recorded attempt into a
   success, unless the password was set or the account disabled meanwhile.
4. A new session and its cookie. A session cookie the browser already sent is ended
   first, and every sign-in draws a new token, so a token set before sign-in is never
   used after it (no session fixation).

The answer holds the account (`email`, `username`, `display_name`, `created_at`), the
session's `csrf_token`, its `expires_at`, and the account's `limits` (`max_keys`, from
`LAWC_ACCOUNT_MAX_KEYS`, so the app can say the key limit before the API refuses a key).
`GET /app/api/session` answers the same for a signed-in browser, so the web app learns
the CSRF token after a reload.
`DELETE /app/api/session` signs out: the session ends and the cookie is cleared. A live
session must send its CSRF token; without one (no cookie, or the session expired or
went idle) the answer is the same 204 with the cookie cleared, so a stale tab can
always sign out. The `Origin` check applies either way.

## 4. Sessions

| Ends when | Setting | Default |
| --- | --- | --- |
| its absolute lifetime has passed, however active | `LAWC_WEB_SESSION_MAX_AGE_HOURS` | 336 (14 days) |
| no request came for this long | `LAWC_WEB_SESSION_IDLE_HOURS` (at most the lifetime) | 24 |
| the browser signs out, the password is set, or the account is disabled | | at once |

- **The token** is 32 bytes from Python's `secrets` (43 characters of base64url).
  `account_session.token_sha256` holds its SHA-256: a copy of the table opens no
  session.
- **`last_seen_at`** is written at most once a minute, so most requests only read.
- **Every request reads the session row,** so revoking takes effect at once.

## 5. The cookie, CSRF and the origin

The cookie is `lawc_session`:

| Attribute | Why |
| --- | --- |
| `HttpOnly` | no script, injected or not, can read the token |
| `SameSite=Strict` | the browser does not send it with a request another site starts |
| `Path=/app` | sent only to the web app and `/app/api`, never to `/v1`, `/docs` or `/guides` |
| `Secure` | https only, unless `LAWC_WEB_COOKIE_SECURE=False` (the local stack's plain http; `LAWC_ENV=production` refuses it) |
| `Max-Age` | the absolute lifetime |

**CSRF** (cross-site request forgery: another site making the browser send a request
with the user's cookie). Every unsafe request (POST, PUT, PATCH, DELETE) to `/app/api`:

- **must come from the API's own origin when it names one.** The browser's `Origin`
  header must be the request's host over https, or one of `LAWC_WEB_ALLOWED_ORIGINS`.
  Production's requests reach the API over http (TLS ends at the tunnel), but the
  browser still sends an `https://` origin. The host over plain `http://` counts only
  with `LAWC_ENV=local`, for the local stack.
  Without `Origin`, a `Sec-Fetch-Site` of `cross-site` or `same-site` is refused. The
  sign-in has this check too.
- **must send the session's CSRF token in `X-CSRF-Token`,** except the sign-in. The
  token is an HMAC-SHA256 of a fixed label keyed by the session token, so it is never
  stored and does not reveal the session token. It is compared in constant time.

A refusal is `403 csrf-check-failed`. The API sends no CORS headers, so a page on
another origin cannot read any `/app/api` answer.

**Every `/app/api` answer carries `Cache-Control: no-store`,** errors included, and a
`413` from the body limit too: the main app adds the header for every path under
`/app/api`, outside the body limit and the rate-limit headers. `LAWC_ENV=production` refuses a plain
`http://` entry in `LAWC_WEB_ALLOWED_ORIGINS`.

**The shared origin.** The web app shares its origin with `/guides`, `/docs` and the public pages at `/`, `/how-it-works` and `/updates`. A script
running on those pages cannot read the cookie, but it could call `/app/api` with it, read
the CSRF token from `GET /app/api/session` and act as the signed-in subscriber
([ADR-0017 §4](adr/0017-web-sign-in-server-side-sessions.md#4-consequences)). So no page
on the origin runs an inline script: every Content-Security-Policy has
`script-src 'self'`, and the web app's and the landing page's add only Cloudflare's
Web Analytics beacon (`https://static.cloudflareinsights.com`, since 2026-12-21).
Cloudflare proxies the origin and can change any response already, so this adds no new
trust; `/docs` and `/guides` allow no other host. The guides' build moves the theme's inline scripts into files
([API §8.1](api.md#81-the-guides-at-guides)), and `/docs` (Scalar) has none. The landing page's own script
asks `GET /app/api/session` only to choose the words of its action, and reads only the
status ([landing page §4](landing-page.md#4-the-action-and-the-session-check)). What still runs there is this
origin's own script files, and inline styles, which cannot run code. A separate hostname
for the app would remove the shared origin altogether.

## 6. Sign-in throttling

Failed attempts are counted in `login_attempt` over the last
`LAWC_ACCOUNT_LOGIN_WINDOW_SECONDS` (900), by three keys:

| Counted by | Limit | Setting |
| --- | --- | --- |
| the email from one client, failures after that pair's last success | 5 | `LAWC_ACCOUNT_LOGIN_MAX_FAILURES` |
| the email from any client, failures after its last success | 50 | `LAWC_ACCOUNT_LOGIN_EMAIL_MAX_FAILURES` |
| the client, every failure | 20 | `LAWC_ACCOUNT_LOGIN_IP_MAX_FAILURES` |

At any limit the attempt gets `429 sign-in-throttled` with `Retry-After`: the seconds
until the oldest counted failure leaves the window. A throttled attempt is not
recorded, so retrying does not extend the wait. A success does not clear the client's
count, so an attacker cannot reset it with an account of their own.

**The count is atomic.** `lawc.accounts.service.authenticate` works in three steps:

1. **Reserve,** in a short transaction: take a Postgres advisory lock on the email,
   then one on the client (always in that order, in separate lock spaces, so two
   attempts never wait on each other in a cycle). Count, and when no limit is reached,
   record the attempt as a failure at once, then commit.
2. **Check the password** with no transaction open, in a worker thread, at most
   `LAWC_ACCOUNT_PASSWORD_HASH_CONCURRENCY` (2) at once per API process. An argon2id
   check takes tens of milliseconds and 64 MiB, so a burst of sign-ins queues for a
   slot instead of taking every CPU, every worker thread and a database connection
   each.
3. **Confirm,** in a second short transaction: turn the reserved row into a success,
   and replace a weak hash.

The locks are held only while counting and recording, never while hashing. An attempt
that waits on a lock sees every attempt reserved before it, finished or not, so a
parallel burst gets no more password checks than the limit: with a limit of 5, the
sixth of 12 simultaneous guesses is throttled. Reserving the row first also means an
attempt still being checked counts as a failure until it succeeds, which can throttle
a sixth correct attempt a few milliseconds early; that is the intended direction.

**Targeted lockout.** An attacker who knows a subscriber's email can fail 5 times from
one client; that throttles only that client for that email, and the subscriber still
signs in from anywhere else. Reaching the per-email limit takes 50 failures, from at
least 3 clients (20 each at most). The residual risk: an attacker with many addresses
(a botnet, or several IPv6 /64s) can still pause one email's sign-in for up to the
window, at the cost of 50 guesses, which the per-email limit exists to cap. The
operator can see it in `login_attempt` and set the limits higher.

**The client** is the connection's address, or, when `LAWC_WEB_CLIENT_IP_HEADER` names a
header, the first address in that header; a request without the header falls back to
the connection's address. An IPv6 address counts by its /64 network, since one host
usually holds a whole /64; an IPv4-mapped address counts as its IPv4 address.

**Set `LAWC_WEB_CLIENT_IP_HEADER` only where every request comes through the proxy**
that writes it, because any client can send the header. Production, behind the
Cloudflare tunnel, must set `CF-Connecting-IP` in the home-server role's `lawc`
environment ([operations §8](operations.md)): without it every request has the tunnel's
address, and 20 failures from anyone pause sign-in for everyone. So with
`LAWC_ENV=production` the settings refuse to load without the header. The API, the
worker and every `lawc` command that reads the settings (`run`, `backfill`, `release`,
`publish`, `keys`, `accounts`, `openapi`, and `migrate` through Alembic) stop with a
message that names it; `replay`, `new-source`, `sources` and `discover` read none and
still run. The local stack leaves it unset.

**Pruning.** A sign-in deletes that email's and that client's attempts older than the
window, and, on success, the account's dead sessions (revoked, expired or idle). After a
sign-in, at most once per 10 minutes per process, a sweep deletes up to 1,000 old
attempts and 1,000 dead sessions of anyone. A sweep that fails is logged and never
changes the sign-in's answer. `lawc accounts prune [--batch N]` deletes
the rest in batches of N rows a transaction (default 1,000), for a backlog or a cron.

## 7. The demo account

`lawc accounts demo` seeds the standard local login (`demo@example.com` /
`demo-password` / username `demo`, from `LAWC_DEMO_*`) and links the demo API key
([API §9](api.md#9-keys-from-the-command-line)) to it, seeding the key if needed. It
follows the demo key's rules:

- **It runs only where `LAWC_ENV=local` is set explicitly** (`Settings.demo_credentials_allowed`);
  anywhere else it exits 2 before touching the database. A missing `LAWC_ENV` counts as
  not local.
- **A request never seeds it.** Running the command again changes nothing, except that
  a changed password is set back to the demo password, so the printed login works.
- **Anywhere but an explicit local stack, the demo email cannot sign in,** and a session
  started for it is not accepted, even when a copied local database holds the account.

```bash
uv run lawc accounts demo   # prints the login; then open http://localhost:8100/app/
```

## 8. The `/app/api` endpoints

All need a session except `POST /session`. Unsafe ones need the checks of section 5.

| Method and path | Answers |
| --- | --- |
| `POST /app/api/session` | 200 with the account, `csrf_token`, `expires_at` and `limits`; sets the cookie. 401 `sign-in-failed`, 429 `sign-in-throttled` |
| `GET /app/api/session` | the account, `csrf_token`, `expires_at` and `limits`, or 401 `not-signed-in` |
| `DELETE /app/api/session` | 204; the session ends and the cookie is cleared; also 204, clearing the cookie, without a live session |
| `GET /app/api/keys` | the account's keys: `prefix`, `label`, `created_at`, `revoked_at`, `last_used` (a UTC day), `daily_quota` |
| `POST /app/api/keys` `{label}` | 201 with the whole `key`, shown this once. 409 `key-limit-reached` past `LAWC_ACCOUNT_MAX_KEYS` (10) active keys |
| `DELETE /app/api/keys/{prefix}` | 204; the key is revoked at once |
| `GET /app/api/keys/{prefix}/usage?days=30` | the key's `requests` and `throttled` per UTC day (1 to 90 days) and its `daily_quota` |
| `GET /app/api/watches` | the watches of all the account's keys, each with its `key_prefix` and `key_revoked`, without `/v1`'s `deliveries_url` |
| `POST /app/api/watches` `{key_prefix, url, ...}` | 201 with the watch; the body is `POST /v1/watches`'s plus `key_prefix`. The form does not ask for a `class`, and the list does not show one |
| `DELETE /app/api/watches/{id}` | 204; its pending deliveries are cancelled |

- **Another account's key or watch answers `404 unknown-key` or `404 unknown-watch`,**
  exactly like one that does not exist.
- **A key the web app creates** belongs to the account (`api_key.account_id`), with the
  account's email as `owner` and the default quota. It is a normal key on `/v1`.
- **Keys without an account,** every key from before W17 and every one `lawc keys create`
  issues, work on `/v1` as before and appear in no account.
- **Watches are checked as on `/v1`** (the shared `lawc.webhooks.watches.checked_spec`
  and `check_watch_works`): same rules, same `422` messages, the same limit of 25 per
  key, and `503 webhooks-unavailable` where the server may not sign, after the session
  check. A revoked key cannot own a new watch.
- **Errors are problem details** ([API §5](api.md#5-errors)); each new type has its page
  at `/problems/<type>`.
- **The routes** are `lawc.api.routes.account`. Its `web_router` is not discovered as a
  `/v1` router: `create_web_api` wraps it in a FastAPI app of its own, mounted at
  `/app/api` before `/app`, so the API's routes win over the web app's files.

## 9. Serving the web app at `/app`

`web/` builds the app into `src/lawc/api/webapp/` (git-ignored, like the guides), and
the API serves that folder at `/app`:

- **A path that is not a file** and has no file extension, outside `assets/`, gets
  `index.html`, so the app's own routes (`/app/keys`) load on a reload. A missing file
  is a `404 not-found` problem, never the index page, and so is `/app/api` without its
  slash.
- **Without a build,** every `/app` path is a `404` problem that says how to build:
  `cd web && npm ci && npm run build`. `/app/api` needs no build.
- **Headers:** `Content-Security-Policy: default-src 'self'; script-src 'self' https://static.cloudflareinsights.com;
  style-src 'self'; img-src 'self' data:; font-src 'self'; connect-src 'self';
  frame-ancestors 'none'; base-uri 'none'; form-action 'self'` (no inline script or
  style), `X-Content-Type-Options: nosniff` and `Referrer-Policy: no-referrer`.
  `index.html` is `no-cache`; files under `/app/assets/` (named by their hash) are
  `public, max-age=31536000, immutable`.

`create_app(webapp_dir=...)` takes another folder, as tests do.

## 10. The web app (frontend)

`web/` is a Vue 3 single-page app in TypeScript, built with Vite. It follows the design
system in `brand/design-system/` ([brand](brand.md)): its tokens, fonts, components and
voice. How to run and test it: [`web/README.md`](../web/README.md).

### 10.1 Screens

| Path | Screen |
| --- | --- |
| `/app/sign-in` | The headline and the sign-in card. `?reason=expired` or `signed-out` adds a notice; `?next=` returns to the page that sent the reader here. |
| `/app/` | Overview: each active key's requests today against its quota, the count of keys and watches, and links to the guides and the API reference. |
| `/app/keys` | The keys, active first and newest first, then the revoked ones. "Create a key" opens a form in the page; the new key shows once, with Copy, until "Back to your keys". Revoke asks first in a dialog. At the account's key limit (`limits.max_keys` in the session) "Create a key" is unavailable and says why. |
| `/app/usage/:prefix?` | One key's requests per UTC day for 30 days: bars on an axis scaled to the data (at least 0 to 10, round ticks), the quota as a dashed line when it falls on that axis and in words ("well above this") when it does not, and the same figures as a table under "Show as a table". Without a prefix, the newest active key. |
| `/app/watches` | The watches with what each follows, its URL, its key and its state in words; how to check our signature (endpoint id, public key, a Python example). Delete asks first. When the API has no signing key, a notice says watches are off. |
| `/app/watches/new` | The watch form: key, webhook URL, description, and what to follow (jurisdiction, source, work type). Mistakes are listed at the top as links to their fields. |

Every page but sign-in needs a session; without one the router sends the reader to
sign-in. A `401` on any later call does the same, with `reason=expired`. Below 640px
the side navigation stacks above the page, and no screen scrolls sideways at 375px.

### 10.2 Talking to the API

`src/api/client.ts` is the one way the app calls `/app/api`:

- It keeps the CSRF token from `POST /session` or `GET /session` in memory (never in
  storage) and sends it as `X-CSRF-Token` on every `POST`, `PUT`, `PATCH` and `DELETE`.
- A failed call becomes an `ApiError` with the problem type's slug, the fields a `422`
  named, and `Retry-After`. `src/lib/errors.ts` turns it into our own words in the
  reader's language; the API's English `detail` is never shown. A throttled sign-in says
  how many minutes to wait, rounded up.
- The whole API key exists only in the page's memory while it is shown; it is never
  stored or put in a URL, and is not in a live region, so it is not read out unasked.
- Signing out ends the session only after a `204` (or a `401`: there was none to end).
  Any other failure keeps the session and shows an error notice in the navigation.
- A usage answer that arrives after the reader picked another key is dropped.
- Why a watch stopped (`disabled_reason`, English) is matched to our own copy for the
  reasons the API writes (the receiver answered `410 Gone`; every attempt failed), with
  a general line for any other.
- The result of an action (a key revoked, a watch created or deleted) is announced in a
  `role="status"` region that is always in the page; a new watch's notice shows once,
  and `?created=` is then dropped from the URL.
- The watch form checks the API's limits before sending (an `https` URL with a public
  host, no credentials, no fragment, the field lengths), and maps a `422` onto the
  fields it names.

### 10.3 Languages

English and Dutch, through vue-i18n (`src/i18n/en.ts` and `nl.ts`; Dutch uses "je" and
calls a watch a "volgopdracht"). The first visit takes the browser's language, English
when it is neither. The switch in the navigation keeps the choice in `localStorage`
(`lawc.locale`) and sets `<html lang>`. A test checks that both catalogues have the same
keys, placeholders and plural forms. Dates are written out ("15 December 2026", "15
december 2026") and days are UTC days, as the API counts them.

### 10.4 Theme and the design system

`npm run tokens` copies `brand/design-system/tokens.css` and its fonts into
`web/src/styles/` (`tokens.css`, `fonts/`); `npm run tokens:check` fails when the copy
differs, so a change to the design system shows up in the app's checks. The app
follows the system's light or dark setting by putting `.dark` on `<html>`. Components
use only the system's roles (`--ink`, `--panel`, `--chart-bar` and the rest);
`scripts/check-styles.mjs` fails on a raw colour or an unknown variable.

### 10.5 Build and the CSP

`npm run build` writes `index.html` and hashed files under `assets/` to
`src/lawc/api/webapp/` (§9). The build has no inline script or style and no `eval`, as
the CSP requires: Vue's compiled templates, vue-i18n's message compiler without `eval`,
and charts drawn with SVG attributes and classes. After Vite, `scripts/check-build.mjs`
fails the build when `index.html` has an inline script, a `<style>` element, a `style=`
attribute or an inline event handler. The image builds the app in its own Node stage
(`Dockerfile`, `web`, Node 22.24.0 as in `web/.nvmrc`), so the image needs no Node at
run time; CI's `docker-build` job checks that the image holds `webapp/index.html`.

### 10.6 Checks

| Command | What it checks |
| --- | --- |
| `make web-check` (CI's `web` job) | ESLint with the Vue and accessibility rules, the colour check, `vue-tsc`, the vitest unit tests, `tokens:check`, and the build with its CSP check |
| `make web-e2e` | Playwright against a running API. `landing.spec.ts` checks the public pages at `/`, `/how-it-works` and `/updates` ([landing page §6](landing-page.md#6-checks)). `flow.spec.ts`: sign in, create a key, use it, read its usage, create a watch, delete it, revoke the key, sign out, and the Dutch switch; axe on every screen in light and dark at 1280px and 375px with no serious or critical finding, no sideways scroll at 375px, the focus ring, and no CSP violation in the console |

The e2e tests need an API serving the build and the demo account. Locally that is the
local stack; CI's `e2e` job runs them on every code change against a fresh stack with the
demo seeded under `LAWC_ENV=local`, and `ci-ok` needs it
([`web/README.md`](../web/README.md)).

## 11. Settings

| Setting | Default | Meaning |
| --- | --- | --- |
| `LAWC_WEB_SESSION_MAX_AGE_HOURS` | 336 | a session's absolute lifetime, and the cookie's `Max-Age` |
| `LAWC_WEB_SESSION_IDLE_HOURS` | 24 | hours without a request before a session ends; at most the lifetime |
| `LAWC_WEB_COOKIE_SECURE` | True | the cookie's `Secure` flag; `.env.example` sets False for the local stack's http; production refuses False |
| `LAWC_WEB_ALLOWED_ORIGINS` | empty | other origins allowed to make unsafe calls, comma-separated `scheme://host[:port]`; production refuses `http://` |
| `LAWC_WEB_CLIENT_IP_HEADER` | empty | the trusted proxy's client-address header; production refuses it empty and sets `CF-Connecting-IP` (section 6) |
| `LAWC_ACCOUNT_LOGIN_MAX_FAILURES` | 5 | failures per email from one client before sign-in is throttled |
| `LAWC_ACCOUNT_LOGIN_EMAIL_MAX_FAILURES` | 50 | failures per email from any client before sign-in is throttled |
| `LAWC_ACCOUNT_LOGIN_IP_MAX_FAILURES` | 20 | failures per client (an IPv6 /64) before sign-in is throttled |
| `LAWC_ACCOUNT_PASSWORD_HASH_CONCURRENCY` | 2 | password hashes running at once per API process |
| `LAWC_ACCOUNT_LOGIN_WINDOW_SECONDS` | 900 | the throttling window |
| `LAWC_ACCOUNT_MAX_KEYS` | 10 | active keys an account may hold |

## 12. Verification

On 2027-01-01, after the dependency updates (vitest 5 and jsdom 31 among them), in CI against a freshly
migrated database: `npx playwright test` passed 15 of 15, and `make web-check` passed with 68 unit tests.

On 2027-01-01, after the updates page joined the public pages, in CI against a freshly
migrated database: `npx playwright test` passed 15 of 15 (the sign-in flow and the public
pages), and the full Python suite (the account tests included) and the web checks passed.

On 2026-12-31, after the app took the name Constanto: `npx playwright test` passed 11 of
11 against a running API with a freshly migrated database (the sign-in flow in §10.6 and
the landing pages), and `make web-check` passed with 68 unit tests.

On 2026-12-21, `npx playwright test e2e/landing.spec.ts` against a running API passed
7 of 7: the landing page and the how-it-works page in English and Dutch, the links
between them keeping the language, axe in light and dark at 1280px and 375px, no
sideways scroll, nothing from another origin and no console problem. `make web-check`
passed the same day.

Verified on 2026-12-17 against Postgres 17 in the local stack (626 passed) with
`LAWC_REQUIRE_STACK=1 uv run pytest tests/accounts tests/test_config.py tests/db/test_db_migrations.py tests/webhooks tests/api`:

- argon2id hashing, rehashing and the password rules (`test_accounts_passwords.py`)
- throttling per email and per address, the retry time, a success clearing the email's
  count, the dummy check for an unknown email, a disabled account answering like a wrong
  password, and the demo email refused outside an explicit local stack
  (`test_accounts_service.py`)
- a parallel burst held to the limit, hashing bounded by the concurrency setting and
  run with no transaction open, a password changed during the check refusing the
  sign-in, the pair and per-email limits, IPv6 /64 grouping, and pruning on sign-in, in
  batches and by the sweep (`test_accounts_throttle.py`)
- a new token per sign-in, only its hash stored, the absolute and idle lifetimes, the
  once-a-minute touch, and revocation (`test_accounts_sessions.py`)
- the cookie's attributes, CSRF and `Origin` refusals, `no-store` (a `413` included),
  signing out without a live session, the proxy header trusted only when set,
  a plain `http` origin refused outside local, a failing sweep that leaves the sign-in
  as it was, `key_revoked` on watches, the key limit and
  `limits.max_keys` in the session,
  usage, keys and watches of another account answering 404, watches checked as on
  `/v1`, a key without an account working on `/v1` as before, and `/v1/openapi.json`
  without `/app/api` (`test_accounts_routes.py`)
- the demo account seeded only with `LAWC_ENV=local` set explicitly (unset, `test` and
  `production` refused) and never by a request (`test_accounts_demo.py`,
  `test_accounts_cli.py`), and `lawc accounts prune`
- the built app's files, the fallback to `index.html`, its headers, the 404 without a
  build and for `/app/api` (`test_accounts_webapp.py`)
- migration `0008` up, down and up again with the keys kept, and its constraints
  (`tests/db/test_db_migrations.py`)

The web app, on 2026-12-17: `make web-check` (64 unit tests). The 4 Playwright tests of
`make web-e2e` (the flow in §10.6) last ran locally on 2026-12-15; since then CI's `e2e`
job runs them on every code change.
