# ADR-0017: Subscriber web sign-in uses server-side sessions on the API's origin

**Status:** Accepted. **Date:** 2026-12-15. **Deciders:** the lead engineer, building W17's backend, on the coordinator's brief.

> Purpose
>
> Records how a subscriber signs in to the web app, and why. How it works in detail is
> in [web app](../web-app.md).

## 1. Context

W17 adds a web app at `/app` where a subscriber manages their own API keys, sees
their usage and sets up watches. The API so far knows only API keys: a long secret
that a program sends in the `Authorization` header. A person in a browser needs to sign
in with an email and a password instead, and the browser has to remember that they did.

Three facts shape the choice:

- **The web app is served by the API itself,** from the same image and the same
  hostname, beside `/v1`, `/docs` and `/guides`. One process, one origin (an origin is
  scheme, host and port: what a browser uses to decide which pages may talk to which).
- **The beta is invite-only.** The operator creates accounts; there is no sign-up or
  password reset by email yet.
- **A browser is a hostile place to keep a secret.** Any script that runs on the page,
  including one injected through a bug, can read what JavaScript can read.

## 2. Decision

**The API keeps sessions in Postgres and gives the browser a random token in a cookie.**

- Signing in checks the password (argon2id hash) and starts a session: 32 random
  bytes, of which the database keeps only the SHA-256. Every sign-in draws a new token.
- The token travels in the `lawc_session` cookie: `HttpOnly` (no script can read it),
  `SameSite=Strict` (the browser does not send it with requests started by another
  site), `Secure` (https only) and `Path=/app` (never sent to `/v1`, `/docs` or
  `/guides`).
- A session ends after 14 days however active, after 24 hours without a request, at
  sign-out, or when the operator sets a new password or disables the account. Each is
  one row update, effective at once.
- Every request that changes something also needs a CSRF token in a header and, when
  the browser sends one, an `Origin` equal to the API's own.
- The web app's endpoints live under `/app/api`, a mounted app with no OpenAPI
  description: they are not part of the public `/v1` contract.

## 3. Alternatives

- **JWT (a signed token the server does not store).** It saves a database read per
  request, which this API does not need. The price is revocation: a stolen or
  signed-out JWT stays valid until it expires, unless the server keeps a deny-list,
  which is a session table again. Stored where scripts can read it, it is also exposed
  to any injected script.
- **The subscriber's API key in the browser.** No new mechanism, but an API key is a
  long-lived bearer secret with no expiry. Kept in browser storage, any script on the
  origin can copy it and use it from anywhere until it is revoked by hand.
- **A separate origin for the web app** (`app.` hostname, its own process). It isolates
  the app from `/guides`, whose pages allow inline scripts. It also means a second
  deployment, CORS between the two origins, and cross-site cookies or tokens. Not worth
  it for the beta; it stays the follow-up if the shared origin becomes a problem.

## 4. Consequences

- **Postgres holds three new tables** (`account`, `account_session`,
  `login_attempt`), and every web request reads one session row. `last_seen_at` is
  written at most once a minute.
- **Sign-in is throttled** per email and client pair, per email and per client (an IPv6
  client by its /64), before the password is checked, under advisory locks so a burst
  gets no more checks than the limit; the slow hash runs outside any transaction, a
  few at a time ([web app §6](../web-app.md#6-sign-in-throttling)). Behind Cloudflare,
  the client address comes from the header named by `LAWC_WEB_CLIENT_IP_HEADER`, which
  production must set; without it, every visitor shares the proxy's address.
- **The shared origin is a known risk.** A script running on `/guides` or `/docs`
  cannot read the cookie, but it could call `/app/api` from the same origin with the
  victim's cookie. The follow-up is a CSP with hashes instead of `'unsafe-inline'` on
  `/guides`, or a separate app hostname (section 3). *Follow-up done 2026-12-15 (#37):
  the guides' build moves its inline scripts into files, so `/guides`, like `/app` and
  `/docs`, sends `script-src 'self'` ([web app §5](../web-app.md#5-the-cookie-csrf-and-the-origin)).
  The separate hostname stays open.*
- **API keys gain an optional account** (`api_key.account_id`). Keys without one work
  on `/v1` exactly as before.
- **The demo account is local only,** gated like the demo key
  (`Settings.demo_credentials_allowed`).
