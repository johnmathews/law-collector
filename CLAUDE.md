# law-collector: project rules

law-collector (package `lawc`; the product is called Constanto) collects law documents
daily from official portals (M1: Dutch and EU legislation and gazettes), tracks changes at
article level, and serves them through a paid API. The global rules in
`~/.claude/CLAUDE.md` apply; these add to them.

## What we sell (read this first)

Customers pay for **reliability**: one place that handles the complexity of many document
sources and hides it behind a stable API with service guarantees (coverage, freshness,
every version kept, honest health status). The scope grows from Dutch and EU law to law
worldwide, then to other public documents (press releases, terms and conditions, warranty
documents, consultation papers). So:

- Prefer making existing coverage dependable over adding features or sources.
- Never trade correctness or completeness for speed, and never publish data the health
  checks have not passed. Serving the last good data with a clear status beats serving
  doubtful data.
- Keep source-specific complexity inside collectors. The API and the data model stay
  general enough for new jurisdictions and document types; don't hard-code "law" or
  Dutch/EU assumptions outside a collector.

## Stack

- Python 3.13, uv (only), ruff, mypy strict, pytest with coverage (90% floor on `lawc`).
- Postgres 17 with pgvector, Garage (S3 API) for raw snapshots, one Docker image whose
  command picks the role: `python -m lawc api` or `python -m lawc worker` (the `lawc`
  command, `src/lawc/cli.py`). Jobs and schedules: procrastinate, in Postgres.
- Settings: `src/lawc/config.py`, read from `LAWC_*` variables and `.env`. Add a new
  setting there and in `.env.example` together; a test checks they agree.
- Logs: JSON lines on stdout (`lawc.logging.configure_logging`). Metrics: Prometheus
  (`lawc.metrics`); every process exposes `/metrics`.

## Commands

| Command | What it does |
| --- | --- |
| `make install` | `uv sync --frozen` |
| `make check` | what CI runs for your change: the docs gates only for a docs-only change, else ruff, mypy, tests, the web checks and docs gates in parallel |
| `make lint` | ruff check, ruff format check, mypy |
| `make test` | pytest with coverage across every CPU (`make test-serial` for one process) |
| `make docs-check` | the docs gates: links (needs `lychee`), status stamps, ADR digest |
| `make format` | apply ruff fixes and formatting |
| `make up` / `make down` | start the local stack and wait for healthy / stop it, keeping data |
| `make ps`, `make logs` | the stack's status and logs |
| `make migrate` | `alembic upgrade head` against the local stack (in the image: `--entrypoint alembic`) |
| `make web-install` | `npm ci` for the web app in `web/` (once, before `make check`) |
| `make web-check` | the design-system gate, then the web app's lint, types, unit tests, tokens copy and build |
| `make web-e2e` | the web app's end-to-end and axe tests against a running API (`web/README.md`) |
| `uv run lawc sources` | the registered sources and their schedules |
| `uv run lawc run <key>` / `backfill <key> --from D --to D` | run a source now (`--defer` queues it for the worker) |
| `uv run lawc compare <key> --route R` | compare a route's list with the published documents, read-only (`docs/sources/eu-cellar.md` §4.4) |
| `uv run lawc check-texts <key> DOCUMENT ...` or `--open` | compare published texts with their stored files a second time (`docs/health.md` §9) |
| `uv run lawc reparse <key> --expressions FILE` | read published documents again from their stored files, as a run that is always held (`docs/collectors.md` §6.4) |
| `uv run lawc read-copies <key> [--day D] [--works ID ...]` | read a day's copies of a `collect_only` source with its reader, and publish them; with `--works` only those documents (`docs/collectors.md` §6.7) |
| `uv run lawc batch show <key>` | the documents of a new source's first batch by name, each with its link (`docs/operations.md` §2.5) |
| `uv run lawc batch release <key> --run N --by NAME --why TEXT` | record that the owner released a new source's first batch, which ends its limit of 200 documents; only the owner gives the word (`docs/operations.md` §2.5) |
| `uv run lawc rates [show\|set\|close\|open\|resume\|note]` | each portal's request rate, and changing it while runs collect (`docs/operations.md` §2.1) |
| `uv run lawc agent list` / `agent show <n> [--full] [--patch]` | the repair agent's sessions: outcome, cost, every step (`docs/repair-agent.md` §7.1) |
| `uv run lawc replay <key> [--update]` | re-parse a source's golden fixtures and compare every field |
| `uv run lawc new-source <key>` | scaffold a source package from `collectors/_template` |
| `uv run lawc accounts create\|set-password\|disable\|list\|demo\|prune` | subscriber accounts for the web app (`docs/web-app.md` §2) |
| `uv run lawc digest preview [--at TIME] --out DIR` | write the daily email to files and send nothing (`docs/daily-email.md` §8) |
| `uv run lawc topics fill [--max-dollars N]` / `topics apply` | ask what each document is about (paid; without an amount it only counts), or count the topics again from the stored answers (`docs/operations.md` §2.6) |
| `uv run lawc keys create\|list\|revoke\|demo` | API keys from the command line (`docs/api.md` §9) |
| `uv run python scripts/coverage_figures.py --prometheus URL` or `--check` | count the updates page's figures again, or compare them with git (`docs/landing-page.md` §7) |

## Layout

- `src/lawc/`: the package. `cli.py` is the `lawc` command and the image's entry point;
  `roles.py` serves the API (`lawc/api/`, `docs/api.md`) with uvicorn, and with it the public
  pages (`lawc/api/landing/`, `docs/landing-page.md`).
  - `db/`: SQLAlchemy models, the async session and the `Repository` read and write paths;
    every read excludes tombstoned works and expressions. Schema: `docs/data-model.md`.
  - `blobstore/`: content-addressed raw snapshots in Garage. `fetch/`: the only way to make
    an HTTP request to a source (`docs/fetch-layer.md`).
  - `collectors/`: the collector contract, `source.toml` models, the registry and the
    contract checks; one package per source, plus `_template/`. `runs/`: `run_source`,
    the per-source run lock, golden replay, the procrastinate app and the worker, which
    runs one procrastinate worker per queue (`runs`, `webhooks`, `webhook-dispatch`,
    `healer-triage`, `healer`; `docs/collectors.md` §7).
  - `health/`: verdicts, triage, the `lawc_health_` metrics (`docs/health.md`).
    `healer/`: the repair agent's sandbox and budget, incidents, the heal driver and the
    GitHub App pull requests (`docs/repair-agent.md`); `gate.py` is the agent gate, the only
    process with access to Docker (`python -m lawc.healer.gate`, ADR-0021). `webhooks/`: watches and signed
    deliveries (`docs/webhooks.md`). `topics/`: what each document is about, asked of Jev on a
    queue of its own (`docs/specs/270102-law-topics.md`).
- `migrations/`: Alembic, one linear chain. A new revision takes the next number
  (`alembic revision --rev-id 0003 ...`) and must pass the up/down/up and model-drift tests.
  `0002` vendors procrastinate's schema; upgrading procrastinate needs a migration
  (`docs/collectors.md` §7; a test pins the version).
- `tests/`: pytest. `tests/collectors/toy_source` is a test-only source the framework's
  tests run against. `deploy/garage/`: Garage config and the idempotent `garage-init` job.
- `web/`: the Vue subscriber app, built into `src/lawc/api/webapp/` and served at `/app`; its
  JSON routes are `/app/api` (`docs/web-app.md`). `brand/design-system/`: the design system
  it is built from (`docs/brand.md`).
- `docs/` (architecture, ADRs) and `journal/` (dated `yymmdd-name.md` entries).
- `.github/workflows/`: `ci.yml` (changes, then lint, types, test, web, e2e and
  docker-build in parallel, then `ci-ok`), `docs.yml` (docs gates, `docs-ok`), `release.yml`
  (builds the images), `deploy.yml` (deploys one on request).

## Rules

- **UI work follows the design system** in `brand/design-system` (see `docs/brand.md`); use
  the design-system skill.
- **A visual change starts as a mockup** in `brand/design-system/mockups/` and waits for the
  owner's pick before any code.
- **Customer-facing text sells what we deliver:** reliable access to official documents and
  their history. No disclaimers about what Constanto is not, no warnings to check our work
  elsewhere, and no warnings that a text can be wrong or late. Stay truthful: never promise
  complete or error-free data. The rule and examples:
  `brand/design-system/project/voice.md`, "Limits and disclaimers".
- **Collectors keep `parse` pure** (no network, database, clock or randomness) and every
  source passes the contract suite (`tests/collectors`) with golden fixtures that compare
  field values. A parser change updates the expected files with `lawc replay --update`,
  reviewed in the diff.
- **Official interfaces first; web pages only as a fallback.** Collect through a source's
  documented machine interfaces (SRU, event files, CELLAR SPARQL and content negotiation).
  Web pages only when there is none or it is inconsistent, under
  `docs/adr/0022-web-pages-as-a-fallback.md`: never work around bot protection, a login, a
  captcha or a WAF, follow `robots.txt`, collect nothing that a licence or terms forbid,
  and on a block stop with that host and tell the owner. A person decides on each page
  route; self-healing and the repair agent never add one.
- **`ci-ok` is the one required check** on `main` (branch protection, admins included);
  `docs-ok` reports but does not block. So `ci.yml` has no path filter: its `changes` job
  runs `scripts/change_scope.py`, and a docs-only change (`docs/`, `journal/`, root `*.md`,
  `lychee.toml`) skips the code legs while `ci-ok` still passes. Locally, `make check`
  makes the same call. Keep both on that one script, and keep job keys unique across
  workflows.
- **Tests that need Postgres or Garage** reach them at the settings defaults (the local
  stack on the host: `make up`). Their fixtures skip when the service is unreachable, unless
  `LAWC_REQUIRE_STACK=1`, when they fail instead. CI sets it, and its `test` job starts
  Postgres and Garage from `docker-compose.yml`, so a stack-backed test never passes in CI
  by skipping.
- **No test reaches another machine.** `tests/guard/network_guard.py` refuses each connection and
  name lookup outside this one and fails the test. Give a test a fake transport, never an
  exception in the guard.
- **Actions are pinned to commit SHAs**, with the release in a comment
  (`uses: owner/action@<40-char sha> # v1.2.3`). Tags can move; a SHA cannot. Dependabot
  (`.github/dependabot.yml`) opens weekly PRs to bump the pins, `uv.lock` and
  `web/package-lock.json`.
- **Local demo login:** `demo@example.com` / `demo-password` / username `demo`, from
  `LAWC_DEMO_*`. Local stacks only: a seed, and any check that accepts a demo credential,
  must use `Settings.demo_credentials_allowed`, which is true only when `LAWC_ENV=local`
  is set explicitly (a missing `LAWC_ENV` counts as not local). The demo API key is seeded
  by `lawc keys demo`, never by a request (`docs/api.md` §9); `lawc accounts demo` seeds the
  web sign-in and links the demo key to it (`docs/web-app.md` §7).
- **Local data survives.** The stack's data lives in named volumes of the fixed Compose
  project `law-collector`, shared by every checkout and worktree. Never run
  `docker compose down -v` or delete the volumes unless the owner asks.
- **Production refuses local credentials.** With `LAWC_ENV=production`, settings reject the
  local-only database URL and S3 key from `.env.example`.
- **Docs and journal:** update `docs/` with each change it affects, archive superseded docs
  to `docs/archive/` with a status line, and add a journal entry for decisions.

## Shipping

- **Lands by:** pull request
- **Environments:**
  - local: `make up` (Docker Compose on the developer's machine).
    Check: `docker compose ps`
  - image: every push to `main` that changes more than docs builds and pushes
    `ghcr.io/johnmathews/law-collector`
    (`main` and `sha-<short sha>`) through `.github/workflows/release.yml`. It deploys nothing
    while the repository variable `AUTO_DEPLOY` is not `true` (`gh variable list`).
    Check: `gh run list --workflow release.yml --branch main --limit 1`
  - home server: `deploy/compose.prod.yml` on the home server's `law_collector_vm`
    (VM 122), running since 2026-12-16 and public at `https://constanto.eu`. The old
    `https://law.itsa-pizza.com` still serves the API. What's Up Docker
    deploys whatever `latest` names, within a few minutes. **A merge is not a deploy:**
    `AUTO_DEPLOY` is `false` since 2027-01-01, while long backfills run, so `latest` moves only
    through `gh workflow run deploy.yml` (`-f sha=<sha>` for one commit). A deploy restarts the
    worker and the runs in it (ADR-0023, `docs/operations.md` §2). The coordinating session may
    start a deploy for planned changes that passed every check, never during a long run, and
    tells the owner each time. Any other session deploys only when the owner asks. Only the
    owner changes `AUTO_DEPLOY`.
    Check: `gh run list --workflow deploy.yml --limit 1` is the last deploy asked for;
    `uv run pytest tests/deploy --no-cov -q` checks the file anywhere; on the VM,
    `docker compose -f compose.prod.yml ps --all`
