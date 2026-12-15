# W17: the subscriber web app, its accounts and its brand

> Purpose
>
> Records how W17 was built on 2026-12-15: the brand chosen with the owner, the design
> system, accounts and sign-in sessions, and the Vue app at `/app`. It covers the
> decisions the plan did not settle and the risks left open.

## 1. The brand came first

- **The owner chose from pictures.** Three directions were drawn as the real API keys
  and usage screen, each with a dark sign-in card. The owner picked A, "Reading room":
  paper-white, Instrument Sans, Literata for law text only, JetBrains Mono for keys, and
  one marker yellow that only ever means "this changed". The record is in
  `brand/design-system/mockups/261215-brand-direction/README.md`.
- **The name stays "law-collector" for now.** Five candidates were offered (Kenbaar,
  Amendly, Clausewell, Lawlight, Wetwijs). A quick web search found no clash. No
  trademark check was done. The name lives in `tokens.json` `meta.productName` and in
  one i18n string, so a rename is cheap.
- **The gate moved four colours.** The usage bar was too faint for a meaningful graphic
  (1.5:1, now 3:1 or more). The dark input border and dark change marker moved one
  step. Changed text gained a 2px underline, so the change doesn't rely on colour alone.
- **Dutch uses "je", and a watch is a "volgopdracht".** Both are recorded in
  `voice.md` for the owner to veto.

## 2. Accounts and sign-in

- **Server-side sessions on the API's origin** (ADR-0017). The cookie is HttpOnly,
  `SameSite=Strict` and `Path=/app`. A CSRF header, derived from the session token, is
  required on every unsafe call. JWTs, keeping an API key in the browser, and a
  separate origin were the rejected alternatives.
- **`/app/api` is its own small FastAPI app, mounted before `/app`.** It stays out of
  the public OpenAPI description. The `/v1` rule that every route needs a key stays
  true.
- **Accounts are created by the operator** (`lawc accounts`). There is no self sign-up
  during the invite-only beta. Keys with no account, which is every key that existed
  before, work on `/v1` exactly as before; a test pins this.
- **The demo sign-in is local only.** It is seeded and accepted only under
  `Settings.demo_credentials_allowed`, which needs an explicit `LAWC_ENV=local`.

## 3. What the pre-gate reviews changed

An independent review of the backend found one deployment gap and five should-fixes:

- **The sign-in throttle needs the real client address.** Behind Traefik every request
  has the proxy's address, so 20 wrong passwords from anyone would pause sign-in for
  everyone. Production sets `LAWC_WEB_CLIENT_IP_HEADER=CF-Connecting-IP` through the
  home-server role, not `deploy/compose.prod.yml`, whose hash that role pins. The app
  logs a warning at start when production runs without it.
- **The throttle is atomic.** Advisory locks on the email, then the client, are taken
  before counting. A burst of 12 against a limit of 3 gets exactly 3 password checks.
- **argon2 runs outside the transaction, two at a time per process.** A sign-in no
  longer holds a pooled connection, which `/v1` shares, for the length of a hash.
- **Limits per (email, client), per email and per client** stop one address from
  locking a known subscriber out. IPv6 clients are grouped by /64.
- **Old sign-in attempts and dead sessions are pruned** at sign-in, by a bounded sweep,
  and by `lawc accounts prune`.

The frontend review found:

- a sign-out that could fail silently;
- a usage response race;
- live regions that didn't announce;
- server English shown in the Dutch interface;
- no CI check that the built app is in the image.

All were fixed before the gate request.

## 4. Open after W17

- Production must set `LAWC_WEB_CLIENT_IP_HEADER` in the home-server role
  (`law_collector_vm_lawc_env`). The coordinator holds it as a high follow-up.
- `/guides` and `/docs` still allow inline scripts on the same origin as `/app`. A
  script there could call `/app/api` with the session. The follow-up is CSP hashes
  for those pages, or a separate hostname for the app.
- No password reset and no self sign-up: the operator sets passwords with
  `lawc accounts set-password`.
- A trademark and domain check comes before any rename.
