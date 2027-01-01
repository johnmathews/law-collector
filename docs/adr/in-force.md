# Decisions in force

> Purpose
>
> The architecture decisions in force now, grouped by topic. Read this first to
> learn what is decided about something, then open only the ADRs it names. The
> digest is authoritative for nothing: the ADR wins on why, and the code and the
> living docs win on what the system does. If the digest disagrees with either,
> fix the digest.
>
> Every ADR in this directory appears on exactly one accounting line below, and
> CI fails if one is missing (`scripts/check_adr_digest.py`). A new ADR updates
> this file in the same pull request.

Written 2026-12-14 against ADRs 0001 to 0015; updated 2026-12-15 for 0016 and 0017, and
2026-12-28 for 0020,
2026-12-29 for 0021, 2026-12-31 for the product's name (0013), 2027-01-01 for 0022 and 0023,
and 2027-01-02 for 0024.

## 1. Toolchain and code

- **Python 3.13, uv, ruff, mypy strict on `src/`, pytest and coverage.** ([0001](0001-python-and-uv-toolchain.md))
- **SQLAlchemy 2 in async mode, Alembic migrations with tested downgrades, psycopg 3.** One linear chain of migrations. ([0002](0002-sqlalchemy-and-alembic.md))
- **The package and CLI are `lawc`.** The repository and image keep the working name law-collector. The product has been called Constanto since 2026-12-31, and renaming them has not been decided. ([0013](0013-package-name-lawc.md))

- **In force:** 0001, 0002, 0013

## 2. Jobs and storage

- **procrastinate runs periodic jobs, retries and per-source locks in Postgres.** No separate broker. ([0003](0003-procrastinate-job-queue.md))
- **Raw snapshots go to Garage over the S3 API,** keyed by SHA-256 and written once. ([0004](0004-garage-raw-snapshots.md))

- **In force:** 0003, 0004

## 3. Collection

- **Every collector goes through the fetch layer `lawc.fetch`.** ([0005](0005-httpx-fetch-layer-official-apis.md))
- **The official interface comes first; web pages are a fallback** when there is none or it is inconsistent. Never around bot protection or a login, never against `robots.txt` or terms. A person decides on each page route, and the repair agent adds none. No page route is built yet. Replaced: 0005 (never read web pages) → 0022. ([0022](0022-web-pages-as-a-fallback.md))
- **The fetch layer's HTTP client is httpx2,** the maintained successor of httpx; tests mock it with `MockTransport`. Replaced: 0005 §2 (httpx) → 0014. ([0014](0014-httpx2-http-client.md))
- **Every process keeps one pace per portal, in Postgres.** `source.toml` holds the start rate and a ceiling, a refusal closes the portal for every process, and only the owner raises a rate. ([0020](0020-shared-pace-per-portal.md))
- **NL gazettes: national collections and parliamentary papers only.** Municipal, provincial and water board gazettes are excluded. ([0011](0011-nl-gazette-scope-national.md))
- **EU: metadata in all 24 languages, full text in nl, en, de and fr.** ([0012](0012-eu-languages.md))

- **In force:** 0011, 0012, 0014, 0020, 0022
- **In force in part:** 0005

## 4. Data and change

- **Own relational model on Akoma Ntoso concepts:** work, expression, provision, provision version, with validity, efficacy, publication and observed dates per expression. ([0006](0006-document-model-four-date-kinds.md))
- **A change is a different hash of normalised provision text.** Source timestamps never decide it. Only `publishable` runs emit change events, and failing runs are quarantined. ([0007](0007-change-detection-content-hash.md))

- **Jev (`jev-1.16.0`, TypeSafe AI) gives each document its topics,** from one list of 31, at a cut-off of 0.90. Every probability is stored. A source shows topics only after a check on it has passed. Not built yet. ([0024](0024-law-topics-by-jev.md))

- **In force:** 0006, 0007, 0024

## 5. API

- **FastAPI under `/v1`, Scalar reference at `/docs` with self-hosted assets, Standard Webhooks signed with ed25519.** ([0008](0008-api-fastapi-scalar-standard-webhooks.md))
- **The API guides are built with Zensical (pinned exactly) and served by the API under `/guides`,** with one coverage page per registered source generated at build time and nothing loaded from another host. ([0016](0016-guides-site.md))

- **Subscriber web sign-in uses server-side sessions on the API's origin.** A random token in an `HttpOnly`, `SameSite=Strict`, `Path=/app` cookie, only its SHA-256 in Postgres; argon2id passwords; a CSRF header and an `Origin` check on every change; the web app's endpoints under `/app/api`, outside the `/v1` contract. ([0017](0017-web-sign-in-server-side-sessions.md))

- **In force:** 0008, 0016, 0017

## 6. Repair agent

- **Claude Agent SDK in an owned container.** Egress only through a proxy that allows `api.anthropic.com` and injects the key. No secrets in the container. Output is a patch, host code opens the PR, and the owner approves. ([0009](0009-repair-agent-agent-sdk-owned-container.md))
- **Hard cap of $50 a month, checked before each session, with a Pushover alert at the cap.** ([0010](0010-agent-budget-cap.md))
- **The sandbox: a runner with no network at all, one egress proxy per session, and a stdio tool channel.** The proxy alone holds the key, forwards only `/v1/messages` to `api.anthropic.com`, refuses server-side tools and meters the session's spend; each session reserves its cap in Postgres before it starts. ([0015](0015-repair-agent-sandbox.md))
- **Only the agent gate may use Docker.** A small service without network or secrets, which accepts `repair` and `replay`, decides everything about the containers itself, and keeps its own count of the month's money. The worker has no access to Docker. ([0021](0021-agent-gate.md))

- **In force:** 0009, 0010, 0015, 0021

## 7. Deployment

- **Merging builds, and a deploy is a step of its own.** `release.yml` tags each build `main` and `sha-<short sha>`. `latest`, which the home server deploys, moves on a merge only while the repository variable `AUTO_DEPLOY` is `true`; otherwise `deploy.yml` moves it on request. ([0023](0023-deploy-on-request.md))

- **In force:** 0023
