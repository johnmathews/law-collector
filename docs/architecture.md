# Architecture

**Status:** active. **Last updated:** 2027-01-01. **Last verified:** 2026-12-15: §5 against the healer and triage code ([incident lifecycle](../src/lawc/healer/incidents.py), [triage](../src/lawc/health/triage.py), [heal-status alerts](../deploy/grafana/alerts/healer.json)); §6 against [its Compose file's tests](../tests/deploy/test_compose_prod.py), and 2026-12-30 for the repair agent ([the second file's tests](../tests/deploy/test_compose_agent_gate.py)); the rest describes the M1 design and was not re-verified. **Supersedes:** none.

> Purpose
>
> How law-collector is put together: its components, how a document flows from a
> source to a client, the self-healing loop, and what keeps it portable to a cloud.
>
> This document describes the M1 design as planned on 2026-12-14. It is being built
> unit by unit, so each component names the work unit (W1 to W21 of the M1 plan, tracked in
> [issue #9](https://github.com/johnmathews/law-collector/issues/9)) that builds it; issue #9
> shows which units have merged.
> The reasons for each choice live in the [ADRs](adr/in-force.md). The tables and
> dates live in [the data model](data-model.md).

## 1. What the system does

law-collector collects law documents every day from official public portals, keeps
their version history, detects changes at article level, and sells the data through
a paid API with webhooks, a subscriber web app and API documentation. M1 covers Dutch
consolidated legislation (BWB), the Dutch national gazettes and parliamentary papers,
and EU legislation and the Official Journal (CELLAR).

Three rules shape everything below:

- **Official machine interfaces first.** Web pages are a fallback that a person decides
  on, and collectors never get around bot protection
  ([ADR-0022](adr/0022-web-pages-as-a-fallback.md)). No source reads web pages today.
- **Nothing reaches a client unless the run that produced it is healthy.** A broken
  run is quarantined ([ADR-0007](adr/0007-change-detection-content-hash.md)).
- **The repair agent proposes and the owner approves.** It never merges or deploys
  ([ADR-0009](adr/0009-repair-agent-agent-sdk-owned-container.md)).

## 2. Components

One Docker image holds the Python code. The command it starts with picks its role:
worker or API.

| Component | What it does | Built in |
| --- | --- | --- |
| Collectors | One package per source (`nl_bwb`, `nl_op`, `eu_cellar`) with a `source.toml`. Each implements `discover`, `fetch`, a pure `parse`, and `routes` for fallback. | W5, W7, W8, W9 |
| Fetch layer | Every HTTP request goes through it: rate limits, retries, conditional GET, hash checks, `blocked` detection, metrics. Built on httpx2. | W4 |
| Raw snapshot store | Garage, holding every downloaded file under its SHA-256, written once. | W1, W4 |
| Postgres | Works, versions, provisions, runs, change events, the job queue and full-text search. pgvector is installed for later use. | W1, W3 |
| Scheduler and workers | procrastinate periodic jobs, one per source per day, with a lock per source. | W5 |
| Pipeline | Stages a run's parsed documents, asks for the run's verdict, then turns them into versions and provisions, diffs them, and writes change events and tombstones ([pipeline](pipeline.md)). | W6 |
| Health evaluator | Scores each run against its 28-day baseline and gives a verdict: `publishable`, `quarantined`, `blocked`, or `held` by W6's hold rule; triages the bad ones ([health checks](health.md)). | W10 |
| Healer | Opens incidents, runs the repair agent in its sandbox, and opens fix pull requests. | W11, W12 |
| API | FastAPI under `/v1` ([API](api.md)). Built: API keys (bearer tokens, stored as SHA-256 only), daily quotas counted in `api_usage`, RFC 9457 problem errors, the provenance schema, the coverage and usage endpoints, and the Scalar reference at `/docs`, served from the image; works and identifiers, `as_of` reads, versions, provisions, diffs with a redline, the change feed, publications and full-text search. | W13, W14 |
| Webhooks | Watches (`/v1/watches`) and signed deliveries of published change events to client URLs: Standard Webhooks `v2a` (ed25519), retries with jitter over about three days, one request at a time per watch and a breaker that pauses a failing one, so a dead receiver never holds up other clients, disabling after persistent failure, and a guard that sends only to public addresses ([webhooks](webhooks.md)). | W15 |
| Guides site | Built: the API guides, a static site built by Zensical from `docs-site/` with a coverage page per source generated from its `source.toml`, shipped in the image and served by the API under `/guides` with nothing loaded from another host ([API §8.1](api.md#81-the-guides-at-guides), [ADR-0016](adr/0016-guides-site.md)). | W16 |
| Landing page | Built: a static page at `/`, in English and Dutch, that says what law-collector is and links to `/docs`, `/guides` and `/app`; its action reads "Sign in" or "Open your account" from the web app's session endpoint ([landing page](landing-page.md)). | W33 |
| Subscriber web app | Vue app for sign-in, API keys, usage and watches, served by the API at `/app`. Built: accounts created by the operator, argon2id passwords, server-side sessions in an `HttpOnly` cookie with CSRF checks, sign-in throttling, and the app's own endpoints under `/app/api`, outside the `/v1` contract; the Vue app in `web/` (English and Dutch, on the design system's tokens), built into the image by its own Node stage ([web app](web-app.md), [ADR-0017](adr/0017-web-sign-in-server-side-sessions.md)). | W17 |
| Observability | Prometheus metrics, JSON logs to Loki, Grafana dashboards and alert rules to Pushover ([health checks §7–8](health.md#7-metrics)), and a daily email to the owner through Resend ([daily email](daily-email.md)). | W10, W18, W89 |

## 3. The newer tools, in plain words

- **Garage** is an object store: a server that keeps files under keys and speaks the
  S3 API, the interface Amazon S3 and Cloudflare R2 use. law-collector stores every
  original file there, so any API response can prove what the source served
  ([ADR-0004](adr/0004-garage-raw-snapshots.md)).
- **httpx2** is a Python HTTP client library, a modern equivalent of `requests` with
  async support, and the maintained successor of httpx with the same API. It only sends
  requests and returns responses, so politeness, retries and evidence hashing live in
  law-collector's own fetch layer around it
  ([ADR-0005](adr/0005-httpx-fetch-layer-official-apis.md),
  [ADR-0014](adr/0014-httpx2-http-client.md)).
- **Scalar** renders the API's OpenAPI description as an interactive reference page,
  with a panel to try requests. Its files ship inside the image, so `/docs` loads
  nothing from a CDN ([ADR-0008](adr/0008-api-fastapi-scalar-standard-webhooks.md)).
- **procrastinate** is a job queue that lives in Postgres tables, so the stack needs
  no separate broker ([ADR-0003](adr/0003-procrastinate-job-queue.md)).
- **The Claude Agent SDK** is Anthropic's library for an LLM agent that calls tools in
  a loop. The repair agent runs on it inside a locked-down container
  ([ADR-0009](adr/0009-repair-agent-agent-sdk-owned-container.md)).

## 4. Data flow

```mermaid
flowchart LR
  S[Source APIs] -->|fetch layer| C[Collector]
  C -->|raw bytes| G[(Garage)]
  C -->|parsed document| ST[(Staging)]
  ST --> H{Health verdict}
  H -->|publishable| P[Pipeline publishes]
  H -->|held| R[Owner review: lawc release]
  R --> P
  H -->|quarantined or blocked| I[Incident]
  P --> DB[(Postgres)]
  DB --> API[API /v1]
  DB --> W[Webhook jobs]
  I --> A[Repair agent]
  A -->|patch| PR[Pull request]
```

A daily run of one source goes through these steps:

1. **Schedule.** procrastinate starts the source's periodic job and takes its lock.
2. **Discover.** The collector asks the source what changed since its last good run.
   The Netherlands needs two signals, the daily event files and SRU
   `dcterms.modified`, because the event files miss end dates set on old versions.
   The EU uses the CELLAR ingestion feed, keyed on `notifEntry:cellarId`, with a
   SPARQL sweep for gaps.
3. **Fetch.** The fetch layer downloads each document and verifies any declared hash.
4. **Store raw.** The bytes go to Garage under their SHA-256. Identical bytes are
   stored once.
5. **Parse and stage.** The collector's pure `parse` turns the raw file into a
   normalised document: work, expression, provisions and dates. The pipeline stages it;
   nothing is published during the run.
6. **Judge the run.** The health evaluator first compares the run's own statistics with
   its source's 28-day baseline, and rejects a run that fails there. For any other run the
   pipeline computes the change set against the published state, and the evaluator gives
   its verdict from both. A run that changes too much at once is held for the owner, and so is one
   that brings a new source above its first batch of documents.
7. **Publish.** For a `publishable` run, the pipeline stores new expressions and
   provision versions, decides changes by content hash, and appends change events.
   Withdrawn items become tombstones and emit a `withdrawn` event.
8. **Deliver.** Change events feed the API's change cursor and the webhook jobs.

A source that only keeps daily copies stops after step 4
([collectors §6.6](collectors.md#66-keeping-daily-copies-without-publishing-collect_only)).

A quarantined or held run stops after step 6. Its staged and raw data are kept,
nothing is published, and the API keeps serving the last good data. A held run is
published by `lawc release` ([pipeline](pipeline.md#8-held-and-quarantined-runs)).

## 5. The self-healing loop

Portals change, so the collectors break. The loop below detects that, tries to fix
it, and tells the owner what it could not fix.

1. **Signals.** Each run records volume, null rate per required field, parse and
   schema failures, the mix of HTTP status classes, the share of documents changed
   (unless step 6 rejected the run first), and any change in the declared schema version.
2. **Detection.** Rules judge the run. A run that lacks documents which earlier runs
   listed is published, and the next run reads the same days again
   ([health §4](health.md#4-did-the-run-get-everything)).
3. **Triage.** Transient errors are retried. A `blocked` source backs off and alerts.
   Drift quarantines the run, and triage asks for a fallback run and an incident
   together.
4. **Fallback.** The collector tries its next API route, for example SRU only when
   the NL event files fail. Only a person adds a route
   that reads web pages ([ADR-0022](adr/0022-web-pages-as-a-fallback.md)).
5. **Investigation.** The incident opens on the first drift, alongside the fallback
   run, and the repair agent receives a bundle: the failing raw file, the last good
   one, the collector code, its fixtures and the logs. If the source publishes again
   first (the fallback worked, or the owner fixed it), the incident closes as `healed`
   with no fix.
6. **Patch.** The agent replays the fixtures offline and proposes a patch with an
   evidence report. Host code opens a pull request on `heal/<source>/<incident>`.
7. **Gates.** CI replays the golden fixtures, comparing field values. The owner
   reviews and merges, or rejects.
8. **Alerts.** Grafana sends a Pushover alert for each state that needs the owner.

| Incident state | Meaning | Alert |
| --- | --- | --- |
| `open` | Waiting for a repair session | none |
| `investigating` | A repair session is running | only if it lasts over an hour (the session was lost) |
| `fix_proposed` | A fix pull request waits for review | yes |
| `partly_healed` | The fix passes for some fixtures only, or is not proven | yes |
| `unhealed` | The agent gave up, often with a report for the owner, or its budget is spent | yes |
| `healed` | The source published again, whoever fixed it (final) | none |

Grafana also alerts on a source with no good run for 36 hours, a blocked source, a
quarantined or held run, an exhausted agent budget and a lost repair session
([health checks §8](health.md#8-grafana-dashboard-and-alert-rules)).

The repair agent runs with no secrets. Its only network route is a proxy that
reaches `api.anthropic.com` and adds the API key on the way out. It can read pages
from the incident source's hosts only through a host-side tool, and its only output
is a patch. The budget cap is $50 a month ([ADR-0010](adr/0010-agent-budget-cap.md)).

## 6. Deployment and cloud portability

M1 runs on the owner's Proxmox home server, in a VM of its own, under Docker Compose
(W18): Postgres, Garage, a one-shot migration, the worker and the API, from
[`deploy/compose.prod.yml`](../deploy/compose.prod.yml). The repair agent
runs there too, since 2026-12-30. The worker never has Docker access: a small service, the
agent gate, starts the agent's containers for it, from a second Compose file that switches
the agent on ([ADR-0021](adr/0021-agent-gate.md), [operations §7](operations.md#7-the-repair-agent)).
The API is reached through a Cloudflare Tunnel into Traefik. Prometheus scrapes the
metrics on the VM's LAN address, on ports of their own (the API's port answers 404 at
`/metrics`), Alloy ships the logs to Loki, and Grafana routes
alerts to Pushover. What's Up Docker deploys the image that `latest` names on `ghcr.io`, which
a merge moves only while `AUTO_DEPLOY` is `true` ([ADR-0023](adr/0023-deploy-on-request.md)), and Proxmox
Backup Server backs up the VM with its Postgres and Garage volumes. The runbook is
[operations](operations.md).

These choices keep a later move to a cloud cheap:

- **Object storage through the S3 API only.** Garage becomes R2 or S3 by
  configuration.
- **Plain Postgres.** The queue, search and data all run on any managed Postgres that
  offers pgvector.
- **Configuration from the environment** through pydantic-settings, with secrets
  injected from the host's secret store and never baked into the image.
- **Stateless containers.** State lives in Postgres and the object store only.
- **Standard telemetry.** JSON logs to stdout and Prometheus metrics fit any hosted
  monitoring.
- **One image, roles by command,** so a cloud runs the same artefact the home server
  runs.

The home-server specifics stay in the deployment files: the Traefik router, the
tunnel route, the scrape targets and the backup job. Kubernetes and a cloud
deployment are out of scope for M1.
