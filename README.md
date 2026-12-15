# law-collector (working name)

A service that collects law documents from official public portals in several
countries, monitors them for changes, and serves them through a paid API.

Status: early build (milestone M1: Dutch and EU legislation and gazettes). The project
scaffold, local stack and CI exist; the collectors and the API are being built.
Design documents live in `docs/`, and the development log in `journal/`.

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
| `api` | the HTTP API, with its reference at `/docs` | `http://localhost:8100` |
| `worker` | the background worker: scheduled runs, webhooks, triage and repair jobs | metrics at `http://localhost:9101/metrics` |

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
  more than docs, and pushes it to `ghcr.io/johnmathews/law-collector` as `latest` and
  `sha-<short sha>`.

Changes land by pull request; see `CLAUDE.md` for the project rules.
