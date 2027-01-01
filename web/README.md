# law-collector web app

The subscriber web app served by the API at `/app`: sign in, API keys, usage and watches.
Vue 3, TypeScript, Vite, vue-router, vue-i18n and Reka UI. What it does and how it talks
to the API: [docs/web-app.md §10](../docs/web-app.md#10-the-web-app-frontend).

Node 22 (`.nvmrc`). Every command below runs in `web/`; the repository's Makefile has
the same as `make web-install`, `make web-build`, `make web-check` and `make web-e2e`.

## 1. Run it while you work on it

```sh
npm ci
npm run dev
```

Vite serves the app at <http://localhost:5173/app/> and forwards `/app/api`, `/guides`
and `/docs` to the API at `http://127.0.0.1:8100` (set `LAWC_WEB_API` for another
address). Start the API from the repository root with the local stack up (`make up`):

```sh
LAWC_ENV=local LAWC_API_PORT=8100 LAWC_WEB_COOKIE_SECURE=False uv run --env-file .env.example lawc api
```

Sign in with the local demo account, `demo@example.com` / `demo-password`, which
`LAWC_ENV=local uv run lawc accounts demo` seeds (local stacks only).

## 2. Checks

| Command | What it does |
| --- | --- |
| `npm run lint` | ESLint (Vue, TypeScript, `vuejs-accessibility`), then `scripts/check-styles.mjs`: no raw colours, only the design system's variables |
| `npm run type-check` | `vue-tsc` |
| `npm run test` | vitest unit tests in jsdom (`src/__tests__/`) |
| `npm run tokens:check` | the copy of the design system's tokens and fonts is current |
| `npm run build` | builds into `../src/lawc/api/webapp/`, which the API serves |
| `npm run check` | all five, as CI's `web` job runs them |

## 3. The design system's tokens

`npm run tokens` copies `brand/design-system/tokens.css` to `src/styles/tokens.css`,
points its fonts at `src/styles/fonts/` and copies the font files there. Run it after
the design system changes and commit the result; `tokens:check` fails until you do.
Never edit `src/styles/tokens.css` by hand.

## 4. End-to-end tests

`e2e/flow.spec.ts` drives the built app in Chromium against a real API: it signs in,
creates a key, makes five `/v1` requests with it, reads its usage, creates a watch, then
deletes the watch, revokes the key and signs out; a second test switches to Dutch. On
every screen, in light and dark and at 1280px and 375px, axe must find no serious or
critical WCAG 2.1 A/AA violation and the page must not scroll sideways at 375px. Any
CSP violation or uncaught error in the console fails the test. Each screen is saved as
a screenshot.

`e2e/landing.spec.ts` checks the public pages (`/`, `/how-it-works` and `/updates`) in the same
way; they are served by the API, not by this app
([landing page §6](../docs/landing-page.md#6-checks)).

You need the local stack with migrations applied, the demo account, and the API
serving a fresh build:

```sh
# from the repository root
make up && make migrate
LAWC_ENV=local uv run --env-file .env.example lawc accounts demo
make web-build
LAWC_ENV=local LAWC_API_PORT=8111 LAWC_WEB_COOKIE_SECURE=False uv run --env-file .env.example lawc api
```

Then, in another terminal:

```sh
cd web
npx playwright install chromium   # once
npm run test:e2e
```

| Variable | Default | Meaning |
| --- | --- | --- |
| `LAWC_E2E_BASE_URL` | `http://127.0.0.1:8111` | where the API serves the app |
| `LAWC_E2E_EMAIL`, `LAWC_E2E_PASSWORD` | the demo account | who signs in |
| `LAWC_E2E_SHOTS` | `test-results/shots` | where the screenshots go |

The tests name their keys `e2e <time>` and, even when a step fails, revoke every active
`e2e` key and delete its watches afterwards, so repeated runs stay under the limit of
10 keys.

**In CI.** The `e2e` job in `.github/workflows/ci.yml` runs them on every code change
against a fresh stack, with the demo account seeded under `LAWC_ENV=local`, and `ci-ok`
needs it. Its screenshots and HTML report are in the run's `e2e-report` artifact (open
the report with `npx playwright show-report <folder>`). With `CI` set, Playwright refuses
a stray `test.only` (`forbidOnly`) and reports through the `list`, `github` and `html`
reporters. It never retries a test, locally or in CI: an axe failure repeats, and a
retry would hide a flaky step.

## 5. Screenshots

The demo account's flow on a local stack, taken for W17 on 2026-12-15 (the key shown
was revoked afterwards). Earlier `e2e …` keys in the list are revoked test keys.

1. [Sign in](docs/screenshots/1-sign-in.png)
2. [A new key, shown once](docs/screenshots/2-key-created.png)
3. [That key's usage](docs/screenshots/3-usage.png), and [on a phone in dark](docs/screenshots/4-usage-phone-dark.png)
4. [A watch created](docs/screenshots/5-watch-created.png), and [in dark](docs/screenshots/6-watch-created-dark.png)
5. [The keys on a phone](docs/screenshots/7-keys-phone.png)
