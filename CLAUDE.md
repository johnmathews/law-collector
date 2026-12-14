# law-collector: project rules

law-collector (working name; package `lawc`) collects law documents daily from official
portals (M1: Dutch and EU legislation and gazettes), tracks changes at article level, and
serves them through a paid API. The global rules in `~/.claude/CLAUDE.md` apply; these add
to them.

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
| `make lint` | ruff check, ruff format check, mypy |
| `make test` | pytest with coverage |
| `make format` | apply ruff fixes and formatting |
| `make up` / `make down` | start the local stack and wait for healthy / stop it, keeping data |
| `make ps`, `make logs` | the stack's status and logs |
| `make migrate` | `alembic upgrade head` against the local stack (in the image: `--entrypoint alembic`) |
| `uv run lawc sources` | the registered sources and their schedules |
| `uv run lawc run <key>` / `backfill <key> --from D --to D` | run a source now (`--defer` queues it for the worker) |
| `uv run lawc replay <key> [--update]` | re-parse a source's golden fixtures and compare every field |
| `uv run lawc new-source <key>` | scaffold a source package from `collectors/_template` |

## Layout

- `src/lawc/`: the package. `cli.py` is the `lawc` command and the image's entry point;
  `roles.py` holds the placeholder API until W13 (`lawc/api/`) replaces it.
  - `db/`: SQLAlchemy models, the async session and the `Repository` read and write paths;
    every read excludes tombstoned works and expressions. Schema: `docs/data-model.md`.
  - `blobstore/`: content-addressed raw snapshots in Garage. `fetch/`: the only way to make
    an HTTP request to a source (`docs/fetch-layer.md`).
  - `collectors/`: the collector contract, `source.toml` models, the registry and the
    contract checks; one package per source, plus `_template/`. `runs/`: `run_source`,
    the per-source run lock, golden replay, the procrastinate app and the worker
    (`docs/collectors.md`).
- `migrations/`: Alembic, one linear chain. A new revision takes the next number
  (`alembic revision --rev-id 0003 ...`) and must pass the up/down/up and model-drift tests.
  `0002` vendors procrastinate's schema; upgrading procrastinate needs a migration
  (`docs/collectors.md` §7; a test pins the version).
- `tests/`: pytest. `tests/collectors/toy_source` is a test-only source the framework's
  tests run against. `deploy/garage/`: Garage config and the idempotent `garage-init` job.
- `docs/` (architecture, ADRs) and `journal/` (dated `yymmdd-name.md` entries).
- `.github/workflows/`: `ci.yml` (lint, types, test, docker-build, `ci-ok`), `release.yml`.

## Rules

- **Collectors keep `parse` pure** (no network, database, clock or randomness) and every
  source passes the contract suite (`tests/collectors`) with golden fixtures that compare
  field values. A parser change updates the expected files with `lawc replay --update`,
  reviewed in the diff.
- **Official APIs only; never scrape.** Collect only through a source's documented machine
  interfaces (SRU, event files, CELLAR SPARQL and content negotiation). Never parse a
  portal's HTML pages and never work around bot protection or a WAF. Self-healing means
  switching between API routes, never falling back to scraping.
- **Gates stay unfiltered.** CI runs on every PR and push to `main` with no path filter;
  branch protection requires only `ci-ok`. Job keys stay unique across workflows.
- **Tests that need Postgres or Garage** reach them at the settings defaults (the local
  stack on the host: `make up`). Their fixtures skip when the service is unreachable, unless
  `LAWC_REQUIRE_STACK=1`, when they fail instead. CI sets it, and its `test` job starts
  Postgres and Garage from `docker-compose.yml`, so a stack-backed test never passes in CI
  by skipping.
- **Actions are pinned to commit SHAs**, with the release in a comment
  (`uses: owner/action@<40-char sha> # v1.2.3`). Tags can move; a SHA cannot. Dependabot
  (`.github/dependabot.yml`) opens weekly PRs to bump the pins and `uv.lock`.
- **Local demo login:** `demo@example.com` / `demo-password` / username `demo`, from
  `LAWC_DEMO_*`. Local stacks only: a seed must check `Settings.demo_login_allowed`
  (true only when `LAWC_ENV=local`). The account is seeded by the accounts work (W13 API
  keys, W17 web sign-in); there is no user table before then.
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
  - image: every push to `main` builds and pushes `ghcr.io/johnmathews/law-collector`
    (`latest` and `sha-<short sha>`) through `.github/workflows/release.yml`.
    Check: `gh run list --workflow release.yml --branch main --limit 1`
  - home server: not live yet; W18 deploys it with Compose and What's Up Docker.
    Check: none
