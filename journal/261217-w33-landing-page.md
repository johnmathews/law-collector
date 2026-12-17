# W33: the landing page at the root

> Purpose: record what the owner picked for the page at `/`, how the language and the
> sign-in action work and why, what the gate asked for and how it was met, two things
> learned about the browser tests, and what was left out on purpose.

## 1. What shipped

PR #49 merged on 2026-12-17 at 23:28 CET as `32a13b4`, after two gate rounds.
`GET /` and `HEAD /` serve a static page from `src/lawc/api/landing/`:
- what law-collector is;
- links to the API reference (`/docs`), the guides (`/guides/`) and the web app (`/app/`);
- a top-right action, "Sign in", or "Open your account" with a live session.

No path moved, and the change adds no migration and no setting. The living doc is
`docs/landing-page.md`.

The coordinator's check of `/` on the public hostname comes after the server rolls, and
had not happened when this entry was written.

## 2. The owner's decisions

All four were made in the W33 session, from a mockup and then from screenshots of the
built page (`brand/design-system/mockups/261217-landing-page/README.md`):

1. **Layout A**, one column: hero, "Start here" with three cards, "What you get", "What
   we cover". Option B, two columns with a sample API answer beside the hero, was not
   picked.
2. **English and Dutch.** The guides and the API reference stay English, so the Dutch
   page labels those two links "(Engels)".
3. **The English words**, approved as drafted.
4. **The Dutch words**, approved after a second look.

## 3. How the language is chosen

The order is `?lang=en|nl`, then `Accept-Language` by `q`, then English. Every answer
sends `Vary: Accept-Language` and `Content-Language`, and `<html lang>` matches. The
switch is two plain links (`/?lang=en`, `/?lang=nl`), so it works with scripts off.

The coordinator set these rules when granting surprise 2:
- no cookie for the language;
- an unknown `lang` is ignored and never reflected into the page;
- both languages are checked with axe and at 375px.

Both pages are rendered once at import (`PAGES`). That is why the route can
take no user input into the HTML.

## 4. The action and the session

The server always sends "Sign in". `landing.js` asks `GET /app/api/session`, the web
app's existing endpoint, and changes the words only on a 2xx. That needed no new auth
path, and the page still works when the script fails.

Two facts follow from reusing the endpoint (confirmed by reading
`src/lawc/accounts/sessions.py` and `docs/web-app.md` §4):
- The session cookie has `Path=/app`, so a fetch from `/` to `/app/api/session` sends it.
- A visit to `/` with a live session counts as activity, like any `/app/api` call. It can
  push back the idle end. This is written in `docs/landing-page.md` §4.

## 5. The gate

**Round 1** (CHANGES) asked for three things:

1. The SIL Open Font License texts beside the served font copies. OFL 1.1 condition 2
   requires them.
2. A sign-out check that can fail. It read "Sign in" before the script had answered, so
   it passed whatever the script did.
3. An answer to `HEAD /`. It got 405 before; uptime checks and link previews use HEAD.

**Round 2** (PASS) was the delta commit `72ceaaf`. The sign-out check was seen red with
a `landing.js` that swaps the words on any answer, failing at the after-sign-out line.
The PR was opened at exactly the gated SHA. The coordinator merged it once `ci-ok`, `e2e`
and `docs-ok` were green.

The coordinator granted three surprises (files outside the planned footprint):
- `web/e2e/landing.spec.ts`;
- one line in `tests/api/test_api_docs.py` (`"/"` in the route guard's `PUBLIC` set);
- `docs/brand.md`.

## 6. Learned on the way

1. **Two Playwright waits hang on this page** (confirmed, by logging each step):
   - `waitForLoadState('networkidle')` never settled after the sign-out navigation.
   - `response.finished()` on the session check's response never resolved, because the
     script reads only `response.ok` and never the body.

   The check now awaits the 401 response, then waits `SETTLE_MS` before reading the words.
2. **Two timing-bound tests fail under load** (observed once). They are
   `test_password_hashing_runs_at_most_the_configured_number_at_once` and
   `test_a_large_recodified_law_diffs_in_bounded_time_off_the_event_loop`, which took
   8.2 s against a 5 s bound. Both failed while the full suite ran beside the browser
   tests: 288 s against about 140 s alone. Both pass alone, and so does the whole
   suite. Strongly supported: CPU contention, not a defect. Not filed.
3. **Local incidents** (both confirmed, both local only):
   - The prompt's `docker compose up -d --wait postgres garage` recreated the shared
     Postgres and Garage containers. The named volumes, and so the data, were kept.
   - `pkill -f "lawc api"` stopped the session's own local API, and would also have
     stopped any other session's. The coordinator's advice: stop your own PID, never a
     pattern.

## 7. What is deliberately not done

1. **No language cookie or remembered choice.** The coordinator ruled it out, and the
   `?lang` link plus `Accept-Language` cover the need without storing anything.
2. **No `Vary` on error answers from `/`** (405, 413, 500). Their bodies do not change
   with the language, so a cache cannot serve the wrong one (`docs/landing-page.md` §3).
3. **No Dutch API reference or guides.** They stay English, and the Dutch page says so.
4. **No account details on the page.** It reads only the status of the session check,
   never the account, the email or the CSRF token.
5. **The overview docs outside W33's file list are unchanged.** `README.md`,
   `CLAUDE.md`, `web/README.md` and `docs/operations.md` do not mention `/` yet. Filed as
   #50 (documentation, severity: low).
6. **The screenshot branch stays.** `w33-pr-screenshots` holds the images that PR #49's
   body links. The coordinator asked to keep it so the record does not break.
