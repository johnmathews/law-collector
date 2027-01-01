# law-collector

The code behind [Constanto](https://constanto.eu), a service that collects law documents
from official public portals in several countries, monitors them for changes, and serves
them through a paid API.

Status: milestone M1 (Dutch and EU legislation and gazettes), an invite-only beta. The
collectors, the API, webhooks, the health checks and the subscriber web app run on the
owner's home server, where What's Up Docker deploys the image tagged `latest`
([operations §11](docs/operations.md#11-verification)). The repair agent
runs there too, since 2026-12-30
([operations §7](docs/operations.md#7-the-repair-agent)). Design documents live in `docs/`, and
the development log in `journal/`.

## What we sell

**Reliability, as a service.** Customers pay us so they don't have to deal with dozens of
inconsistent sources themselves. We are the one place that handles every source's
formats, outages, quirks and changes, and we hide all of that behind one stable API with
guarantees they can rely on: complete coverage, fresh data, every version kept, and
clear warning when something is wrong.

The scope grows beyond law. It starts with legislation and gazettes, then covers law
from jurisdictions worldwide, and then other public documents: press releases, terms and
conditions, warranty documents, consultation papers and more.

When choosing between a new feature and making existing coverage more dependable, choose
dependability. A source that is complete, current and honest about its health is worth
more than a new source that is not.

## What it is

law-collector turns messy, inconsistent government portals into one versioned, reliable
data feed of primary law. It collects legislation from the official sources every day,
normalises it, and republishes it through a stable API.

- **Primary law, as data.** M1 covers the Netherlands and the European Union.
- **Every version, every change.** Each law is a *work*; each point-in-time version of it is
  an *expression*, split into *provisions* (articles and sections). Every change is an
  append-only *change event*, so you can see exactly what changed in a law and when.
- **A versioned HTTP API** (`/v1`), with an interactive reference at `/docs` (Scalar),
  plus [Standard Webhooks](docs/webhooks.md) that send each change to a subscriber's URL.
- **Self-healing.** When a portal changes its format, the system notices, keeps serving the
  last good data, and has a repair agent propose a fix for the owner to review.
- **Built to move.** M1 runs in its own VM on the owner's Proxmox home server, under Docker
  Compose, but nothing ties it to that host.

## How it works

The stack: FastAPI for the API; Postgres as the single source of truth, for the data and
the job queue ([procrastinate](https://procrastinate.readthedocs.io/), so no separate
broker); Garage (S3-compatible) for the raw documents, keyed by SHA-256; httpx inside a
[fetch layer](docs/fetch-layer.md) that adds politeness, retries and evidence hashes; and
the Claude Agent SDK for the repair agent, in a locked-down container.

### A daily run

1. **Schedule.** procrastinate starts the source's periodic job, which takes the source's
   lock.
2. **Discover.** Ask the source what changed. The Dutch collector reads the daily event
   files and queries SRU on `dcterms.modified`; the EU collector reads the CELLAR
   ingestion feed and sweeps SPARQL for gaps.
3. **Fetch.** Download each document and check any hash the source declares.
4. **Store raw.** The bytes go to Garage under their SHA-256, so the same content is kept
   once.
5. **Parse and stage.** A pure `parse` function makes a normalised document. Nothing is
   published yet.
6. **Judge the run.** Compare the run's statistics with a 28-day baseline, then check how
   much of the collection it would change. The [health evaluator](docs/health.md) returns
   `publishable`, `held`, `quarantined` or `blocked`.
7. **Publish.** For a publishable run, write the new expressions and provision versions
   (content hashes decide what changed) and append the change events. A withdrawn item
   becomes a tombstone.
8. **Deliver.** The change events feed the API's change cursor and the webhook delivery
   jobs.

A held or quarantined run stops at step 6. The API keeps serving the last good data, and
the owner can publish a held run with `lawc release <run_id>`.

### The self-healing loop

Government portals break often, so the system tries to fix itself
([repair agent](docs/repair-agent.md)):

1. **Signals.** Each run records its volume, null rates, parse and schema failures, the mix
   of HTTP statuses, the declared schema version and, unless step 6 rejects it on those,
   the share of documents that changed.
2. **Detection.** Rules, and a robust z-score (median and MAD) over the 28-day baseline,
   flag a run that is off trend.
3. **Triage.** A transient error is retried. A `blocked` source backs off and alerts. Drift
   quarantines the run, tries a fallback and opens an incident.
4. **Fallback.** Try the source's next API route, for example SRU when the Dutch event
   files fail. Only a person adds a route that reads web
   pages ([ADR-0022](docs/adr/0022-web-pages-as-a-fallback.md)).
5. **Investigation.** The repair agent gets a bundle: the failing raw file, the last good
   one, the collector's code, its fixtures and the logs.
6. **Patch.** The agent replays the fixtures offline and proposes a patch with an evidence
   report. Host code opens a pull request on `heal/<source>/<incident>`.
7. **Gates.** CI replays the golden fixtures, comparing field values. The owner reviews and
   merges.
8. **Alerts.** Grafana sends a Pushover alert for each state that needs the owner:
   `fix_proposed`, `partly_healed`, `unhealed`, a blocked source, no good run for 36 hours,
   and others ([health §8](docs/health.md#8-grafana-dashboard-and-alert-rules)).

The repair agent holds no secrets. Its only way out is a proxy that reaches
`api.anthropic.com` and adds the API key on the way. It reads source pages only through a
tool on the host, its only output is a patch, and its spend is capped at $50 a month
([ADR-0010](docs/adr/0010-agent-budget-cap.md)).

- [Documentation](docs/README.md): architecture, data model, ADRs (start at [decisions in force](docs/adr/in-force.md)), source onboarding and the docs CI gates.
- [The subscriber web app](docs/web-app.md) at `/app`: sign-in, API keys, usage and watches (`web/`).

## Run it locally

You need git, [uv](https://docs.astral.sh/uv/), Docker with Compose v2, and `make`.

```sh
git clone https://github.com/johnmathews/law-collector.git
cd law-collector
cp .env.example .env     # local-only values; `make up` does this if .env is missing
make up                  # builds the image, starts the stack, waits until all are healthy
```

`make up` starts five services and returns once every one is healthy:

| Service | What it is | On your machine |
| --- | --- | --- |
| `postgres` | Postgres 17 with pgvector | `localhost:15432`, user `lawc`, database `lawc` |
| `garage` | Garage, the S3-compatible store for raw snapshots | S3 API at `http://localhost:3900` |
| `garage-init` | one-shot job: lays out Garage, creates bucket `lawc-raw` and the access key | exits when done |
| `api` | the HTTP API, with its reference at `/docs`, the public pages at `/` ([landing page](docs/landing-page.md)) and the web app at `/app` | `http://localhost:8100` |
| `worker` | the background worker: webhooks, triage and repair jobs, and the runs you ask for. A local stack runs no source on a schedule | metrics at `http://localhost:9101/metrics` |

Check it is up:

```sh
docker compose ps                         # every service "healthy"; garage-init "Exited (0)"
curl http://localhost:8100/healthz        # {"status":"ok","version":"0.1.0"}
curl http://localhost:8100/metrics        # Prometheus metrics
```

Ports bind to `127.0.0.1` only. If a port is taken, change it in `.env`
(`LAWC_POSTGRES_HOST_PORT`, `LAWC_GARAGE_S3_HOST_PORT`, `LAWC_API_HOST_PORT`,
`LAWC_WORKER_METRICS_HOST_PORT`).

Stop it with `make down`. The data stays in named Docker volumes (`law-collector_pgdata`,
`law-collector_garage-meta`, `law-collector_garage-data`) and is there on the next
`make up`, from any checkout.

**Demo login:** `demo@example.com` / `demo-password` (username `demo`), local only.
`LAWC_ENV=local uv run --env-file .env.example lawc accounts demo` seeds it, and it signs
in to the subscriber web app at `http://localhost:8100/app/` once `make web-build` has
built it ([web app](docs/web-app.md)). `lawc keys demo` seeds the demo API key.

## Develop

```sh
make install    # uv sync: creates .venv with the locked dependencies
make check      # what CI runs for your change (docs-only: just the docs gates)
make lint       # ruff (lint and format check) and mypy --strict
make test       # pytest with coverage, across every CPU
make format     # apply ruff fixes and formatting
make help       # every target
```

Settings are environment variables with the `LAWC_` prefix, read from `.env`
(see `.env.example` and `src/lawc/config.py`). The image runs one role per container:
`python -m lawc api` or `python -m lawc worker`. The same `lawc` command runs, backfills
and replays sources (`uv run lawc --help`; [the collector framework](docs/collectors.md)).

## CI and releases

- `.github/workflows/ci.yml` runs on every pull request and push to `main`: lint, types,
  tests, the web app's checks, its end-to-end and accessibility tests, and a Docker build
  in parallel, then `ci-ok`, which passes only when all of them pass. `ci-ok` is the one
  check required to merge into `main`. A docs-only change skips those six legs, and
  `ci-ok` passes.
- `.github/workflows/docs.yml` checks links, doc status stamps and the ADR digest
  (`docs-ok`). It reports on every change but does not block a merge.
- `.github/workflows/release.yml` builds the image on every push to `main` that changes
  more than docs, and pushes it to `ghcr.io/johnmathews/law-collector` as `main` and
  `sha-<short sha>`. It deploys only while the repository variable `AUTO_DEPLOY` is `true`.
- `.github/workflows/deploy.yml` deploys on request: it moves `latest` to a published build
  ([operations §2](docs/operations.md#2-deploying-and-upgrading)).

Changes land by pull request; see `CLAUDE.md` for the project rules.
