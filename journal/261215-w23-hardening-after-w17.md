# W23: Hardening after W17

> Purpose: record what W23 changed after the subscriber web app (W17), why, and what was
> deliberately left out.

The owner approved this unit on 2026-12-15 after W17 merged (#33). It closes the
follow-ups the W17 gate logged (#35–#39) and #32.

## 1. What changed

1. **The e2e and axe tests run in CI (#35).** A new `e2e` job in `ci.yml` starts
   Postgres and Garage as `test` does, migrates, seeds the demo account and key under
   `LAWC_ENV=local`, builds the web app, starts the API and runs `npm run test:e2e`.
   `ci-ok` needs it; a docs-only change skips it. Screenshots and the Playwright report
   go to the `e2e-report` artifact. Confirmed locally: 4 passed. Then a label with its
   `for` removed failed with `label (critical): #email, #password`. Whether it runs
   the same on GitHub's runner (fonts at 375px, the backgrounded API, the 20-minute
   timeout) is still to be seen on the first PR run.
2. **Production refuses to start without `LAWC_WEB_CLIENT_IP_HEADER` (#36).** The check
   is a settings validator, like the cookie and http-origin refusals. So the API, the
   worker, `migrate` and every `lawc` command that reads the settings (`run`, `backfill`,
   `release`, `keys`, `accounts`, `openapi`) stop with a message that names the setting and says to
   put `CF-Connecting-IP` in `lawc.env`. The startup warning W17 added is
   gone. Confirmed by hand: `lawc worker` in production without the header exits 1
   with that message, and with it the worker starts.
   - Sequencing: the coordinator merges only once the home server's `lawc.env`
     carries the header.
   - A new test pins how the header reaches production: the `api` service loads
     `lawc.env`, and its `environment` block never sets the header.
3. **No inline script runs on the origin (#37).** The guides' build moves every inline
   script the Zensical theme writes into `assets/javascripts/inline/<sha256>.js` and
   fails on any it cannot move, an `on*=` attribute or a `javascript:` URL. `/guides`
   now sends `script-src 'self'`, like `/app` and `/docs`. External files were chosen
   over CSP hashes for three reasons:
   - the policy stays a fixed string;
   - nothing passes from build to serve time;
   - hashes would grow with each folder depth.

   Confirmed in headless Chromium on 7 pages: no CSP violation; copy buttons, navigation
   and search work; an injected inline script was blocked. No new ADR: ADR-0017 §4
   already named this as its follow-up.
4. **Sign-in fixes (#38).** A failed sweep after a sign-in is logged in `sweep_if_due`
   and never changes the answer. The `Origin` check accepts `http://<host>` only with
   `LAWC_ENV=local`. Behind the tunnel the browser sends `https://<host>`, which still
   counts everywhere.
5. **Docs (#39, #32).** The stale lines in `README.md`, `CLAUDE.md`, `docs/api.md` and
   `deploy/README.md` are fixed, and `deploy/README.md` now says `lawc.env` must carry the
   header. The owner approved the four `CLAUDE.md` edits on 2026-12-15 with "Yes, all
   four". `make check` sets `--output-sync` only on GNU make 4+, so it runs on macOS's
   make 3.81. A stale test docstring is fixed.

## 2. Footprint changes

The coordinator granted these SURPRISEs:

- **27:** six test files that build production settings get the header.
- **28:** two more such files.
- **29:** asked for `web/README.md` §4.

## 3. What is deliberately not done

- **No separate hostname for the web app.** That would remove the shared origin, but it
  needs a DNS name, a tunnel route and a cookie decision. With `script-src 'self'`
  everywhere, the remaining exposure is this origin's own script files.
- **`style-src` keeps `'unsafe-inline'` on `/guides` and `/docs`.** Inline styles cannot
  run code, and both the theme and Scalar inject styles at run time.
- **No refusal limited to the API role.** The plan asked for a settings refusal, and
  every process reads the same `lawc.env`, so the worker refusing too is consistent and
  fails closed. The home server's deploy script runs `migrate` on its own before `up`,
  so there a missing header stops the deploy before it touches the running API. A plain
  `up` would recreate the API first and leave it down, so `docs/operations.md` §2 now
  says to run `migrate` first by hand too.
