# API

**Status:** active. **Last updated:** 2026-12-14. **Last verified:** 2026-12-14 ([the API tests against Postgres 17](../tests/api/)). **Covers:** `src/lawc/api/**`. **Supersedes:** none.

> Purpose
>
> How law-collector's paid API works: API keys, daily quotas and usage, the error
> format, provenance, the coverage endpoints, the reference page at `/docs` and the
> `lawc keys` command. Read it before adding an endpoint (W14, W15), building the
> subscriber web app (W17) or deploying the API (W18). The read endpoints for works,
> changes and search are W14's. Why FastAPI and Scalar:
> [ADR-0008](adr/0008-api-fastapi-scalar-standard-webhooks.md).

## 1. In one paragraph

The API is a **FastAPI** app (`lawc.api.app.create_app`), served by uvicorn when the
image runs `lawc api`. FastAPI is a Python web framework: each endpoint is a Python
function whose type annotations declare its parameters and its response, and FastAPI
checks requests against them and writes an **OpenAPI** description (a JSON file that
lists every endpoint, parameter and response) from them. **Scalar** is a JavaScript
page that turns that file into an interactive reference with a "try it" panel; it is
served at `/docs` from files inside the image. Every data endpoint lives under `/v1`
and needs an API key. Each key has a daily quota, every counted request adds one to a
`api_usage` row, and every error is a JSON "problem" body that says what went wrong
and what to do.

## 2. Endpoints

| Method and path | Key | Counted | What it returns |
| --- | --- | --- | --- |
| `GET /v1/jurisdictions` | yes | yes | the jurisdictions covered, with their sources |
| `GET /v1/sources` | yes | yes | every source, its licence and attribution |
| `GET /v1/sources/{key}/status` | yes | yes | the source's latest run, latest verdict and latest published run |
| `GET /v1/usage?days=30` | yes | no | the caller's quota and requests per day |
| `GET /v1/openapi.json` | no | no | the OpenAPI 3.1 description |
| `GET /docs` | no | no | the Scalar reference |
| `GET /static/...` | no | no | the page's scripts (Scalar and `docs.js`) |
| `GET /problems/{type}` | no | no | a page describing one error type |
| `GET /healthz`, `GET /metrics` | no | no | liveness for Compose, Prometheus metrics |

- **Every `/v1` data endpoint needs a key.** Coverage (`/v1/jurisdictions`,
  `/v1/sources`) is data too: keying it keeps one rule for clients and meters every
  call. Prospects read coverage in the guides (W16).
- **The reference and the OpenAPI file are public,** so a prospect can read the
  contract before asking for a key.
- **`/healthz` and `/metrics` stay at the root, outside `/v1`.** The Compose
  healthcheck calls `/healthz`. W18 must not route `/metrics` to the public hostname.
- **`/v1/usage` is not counted,** so a client can check its usage at any time, even
  after its quota is used up.

## 3. Authentication

### 3.1 The key

A key looks like `lawc_k3v9q2m8x1ab_V7cK...` (61 characters):

| Part | Length | Characters | Purpose |
| --- | --- | --- | --- |
| `lawc_` | 5 | fixed | marks a law-collector key, so secret scanners can find a leaked one |
| prefix | 12 | `a-z`, `0-9` | public: shown in `lawc keys list`, logs and errors, used to revoke |
| `_` | 1 | fixed | separator |
| secret | 43 | `A-Z`, `a-z`, `0-9` | 256 bits from Python's `secrets` |

Every character is a letter, a digit or `_`, so a double-click selects the whole key.

- **Only the SHA-256 of the whole key is stored** (`api_key.key_sha256`), never the
  key or its secret. A fast hash is enough because the secret has 256 bits of entropy:
  nobody can guess a key from its hash. The prefix finds the row, and the hashes are
  compared with `hmac.compare_digest`, in constant time.
- **The key is shown once,** by `lawc keys create` (section 9). A lost key cannot be
  recovered: revoke it and create another.
- **Revocation is immediate.** Every request reads the key's row, with no cache.

### 3.2 Sending it

Send the key in the `Authorization` header as a bearer token:

```bash
curl -H "Authorization: Bearer lawc_k3v9q2m8x1ab_V7cK..." https://<host>/v1/sources
```

Only the `Authorization` header is read. An `X-API-Key` header or an `api_key` query
parameter gets a 401 that says to use `Authorization` instead. Why:

- HTTP caches treat `Authorization` as a credential: a shared cache does not store a
  response to a request that carries it (RFC 9111 §3.5). A custom header gets no such
  protection.
- A key in a URL lands in access logs (uvicorn, Traefik, Loki). The 401 for a key in
  the query string says so, and that the key should be replaced.
- One way to send a key is one way to document, test and audit.

### 3.3 When a key is refused

Every refusal is a 401 with a `WWW-Authenticate: Bearer realm="law-collector"` header
and a problem body (section 5). The three types differ, so a client can tell what to
fix:

| Type | When | `detail` says |
| --- | --- | --- |
| `/problems/missing-api-key` | no `Authorization` header | how to send a key, and how to get one in the beta |
| `/problems/invalid-api-key` | not a bearer token, not shaped like a key, or no such key | check the whole key was copied; how to get a new one |
| `/problems/revoked-api-key` | the key exists and was revoked | when it was revoked; how to get a new one |

A revoked answer needs the whole key, secret included. A key with a real prefix and a
wrong secret gets exactly the answer an unknown key gets, so a refusal never says
whether another key exists.

The "how to get a key" sentence names `LAWC_API_ACCESS_CONTACT` (default: "the person
who invited you to the beta"). W18 sets it to a real address.

## 4. Quotas, usage and rate-limit headers

### 4.1 The quota

Each key may make a number of counted requests per **UTC day**:
`api_key.daily_quota`, or `LAWC_API_DEFAULT_DAILY_QUOTA` (1,000) when the key has
none. The day starts at 00:00 UTC for every client: one boundary worldwide, and a
day is always 24 hours (an Amsterdam day would be 23 or 25 hours at the clock
changes).

### 4.2 What counts

| Request | Counted in `requests` | Counted in `throttled` |
| --- | --- | --- |
| No key, or a refused key (401) | no (there is no key to count against) | no |
| A counted endpoint, key within its quota, whatever the response (200, 404, 422, 500) | yes | no |
| A counted endpoint, key over its quota (429) | no | yes |
| `GET /v1/usage`, whatever the response | no | no |
| A path with no endpoint (404 `not-found`) | no (no key is read) | no |

A request is counted when it is admitted, before its endpoint runs, so an error after
admission still counts: an unknown source's 404, a bad parameter's 422, a 500. A path
that matches no endpoint never reaches the key check, so it is neither counted nor
given the rate-limit headers. **A 429 does not count toward the quota:** a client that keeps
retrying is refused, not billed. `throttled` records those refusals for the operator.
Billing (later, not M1) reads `api_usage`.

### 4.3 The usage table

`api_usage` has one row per key per UTC day: `requests` and `throttled`. A request
increments it with one statement:

```sql
INSERT INTO api_usage (api_key_id, day, requests) VALUES (:key, :day, 1)
ON CONFLICT (api_key_id, day) DO UPDATE SET requests = api_usage.requests + 1
WHERE api_usage.requests < :quota
RETURNING requests
```

Postgres locks the row for the update, so concurrent requests are counted one at a
time and exactly `quota` of them are admitted, however many arrive at once. When no
row comes back, the quota is used up: the request adds one to `throttled` and gets a
429.

### 4.4 Headers

Every response to a request with an accepted key carries three headers, a 500 included,
from the IETF draft [draft-ietf-httpapi-ratelimit-headers-06](https://datatracker.ietf.org/doc/html/draft-ietf-httpapi-ratelimit-headers-06)
(December 2022):

| Header | Value |
| --- | --- |
| `RateLimit-Limit` | the key's daily quota |
| `RateLimit-Remaining` | counted requests left today |
| `RateLimit-Reset` | seconds until 00:00 UTC, when the quota resets |

A 429 adds `Retry-After` with the same number of seconds.

**Why draft -06, not the latest draft.** The current draft (-12, November 2026)
replaces these three fields with `RateLimit` and `RateLimit-Policy`, whose syntax has
changed twice since -06. The three fields of -06 are what most client libraries read,
and they cannot change under a client. When the draft becomes an RFC, adding its
fields is additive; the three stay for the life of `/v1`.

### 4.5 `GET /v1/usage`

```json
{
  "key": {"prefix": "k3v9q2m8x1ab", "owner": "ana@example.com", "label": null},
  "quota": {"requests_per_day": 1000, "used_today": 12, "remaining_today": 988,
            "resets_at": "2026-12-15T00:00:00Z"},
  "days": [{"date": "2026-12-14", "requests": 12, "throttled": 0}]
}
```

`days` lists the last `days` UTC days (1 to 366, default 30), oldest first, with a
zero for a day without requests, so it charts as is (W17).

## 5. Errors

Every error the app returns is an RFC 9457 problem: `Content-Type:
application/problem+json`, with these members:

| Member | Holds |
| --- | --- |
| `type` | the problem type, a relative URL such as `/problems/quota-exceeded`; match on it |
| `title` | a short summary of the type, the same for every occurrence |
| `status` | the HTTP status |
| `detail` | this occurrence: what went wrong and what to do. Written for people; never parse it |
| `instance` | the path that was requested |

Some types add members: `errors` (422) lists each invalid parameter, and
`request_id` (500, 503) is a reference to quote when reporting the problem. A body
never holds a stack trace, SQL or a secret.

```json
{
  "type": "/problems/missing-api-key",
  "title": "API key missing",
  "status": 401,
  "detail": "This request has no API key, so law-collector cannot tell who is calling. Send your key in the Authorization header: `Authorization: Bearer <your key>`. law-collector is in an invite-only beta: to get a key, ask the person who invited you to the beta.",
  "instance": "/v1/sources"
}
```

```json
{
  "type": "/problems/quota-exceeded",
  "title": "Daily quota used up",
  "status": 429,
  "detail": "This API key (lawc_k3v9q2m8x1ab_...) has used all 1000 requests of its daily quota for 2026-12-14 (UTC). The quota resets at 00:00 UTC, in 24310 seconds (the Retry-After header); requests refused until then do not count. To raise the quota, ask the person who invited you to the beta.",
  "instance": "/v1/sources"
}
```

**Why relative type URLs.** RFC 9457 wants a `type` to be a stable URI that, when
opened, documents the problem. The product name and hostname are still open, so an
absolute URL would change at launch and break clients that match on it. A relative
URL is the same on every host and resolves to that host's `GET /problems/{type}` page.

| Type | Status | When |
| --- | --- | --- |
| `missing-api-key`, `invalid-api-key`, `revoked-api-key` | 401 | section 3.3 |
| `quota-exceeded` | 429 | the key's daily quota is used up (section 4) |
| `not-found` | 404 | no endpoint at that path |
| `unknown-source` | 404 | `/v1/sources/{key}/status` with a key no source has |
| `method-not-allowed` | 405 | the endpoint exists but not for that method (an `Allow` header lists the right ones) |
| `invalid-request` | 422 | a parameter is missing or invalid; `errors` lists each one |
| `service-unavailable` | 503 | the database cannot be reached; `Retry-After: 30` |
| `internal-error` | 500 | an unexpected error; logged with the `request_id` |
| `about:blank` | other 4xx | any other HTTP error, titled by its status: a body over 1 MiB gets a 413 |

**Adding a type.** Define it where it is raised, with
`lawc.api.errors.problem_type(slug, status, title, description)`, and raise
`ProblemError(type, detail)`. The type joins the `/problems/{type}` pages by itself.
Each `detail` names what failed, why, and the next step.

## 6. Provenance

Publishers disclaim accuracy, and law-collector is never the authentic source, so
every response that carries a document's data carries its provenance
(`lawc.api.provenance.Provenance`):

| Field | Holds |
| --- | --- |
| `source` | the source's key, such as `nl_bwb` |
| `source_url` | where law-collector fetched the original file |
| `retrieved_at` | when it fetched it |
| `sha256` | the SHA-256 of the original bytes, kept in the raw snapshot store |
| `licence` | the source's licence: `name` and `url` |
| `attribution` | the text a client must show with the data |
| `authoritative` | whether the source says this text has legal force (the Official Journal does; consolidations are for information only). Even when true, the API's copy is not the authentic version |
| `authentic_url` | the authentic version, such as the Official Journal PDF, when there is one |

The first four and the last two come from the `expression` row ([data
model §5](data-model.md#5-provenance)); licence and attribution come from the source's
`source.toml`. `Provenance.for_expression(expression, source_config)` builds it.

**How W14 attaches it.** Each object in a response that carries a document's text or
dates has a `provenance` member, built from the expression it came from; a list gives
each item its own.

**The coverage endpoints carry no document provenance:** their data is
law-collector's own description of its sources, not a document. `GET /v1/sources`
carries the source-level part instead: each source's `licence` and `attribution`.

## 7. Coverage endpoints

They read the registry (each source's `source.toml`), so a source appears as soon as
its package exists, before its first run; `enabled: false` means it does not collect
yet. Lists are wrapped as `{"data": [...]}`.

- **`GET /v1/jurisdictions`:** each jurisdiction code, its name, and its sources' keys.
- **`GET /v1/sources`:** key, name, jurisdiction, description, `enabled`, licence,
  attribution and the URL of its status.
- **`GET /v1/sources/{key}/status`:** read from the `run` table:

| Member | The run it describes |
| --- | --- |
| `last_run` | the latest run, maybe still running |
| `last_judged_run` | the latest run with a verdict |
| `last_published_run` | the latest `publishable` run, by when it finished: the data clients see is from it (the rule `lawc.health.last_good_runs` uses) |

Each gives the run's kind, status, start, end, verdict and a `reason` written for
clients, one fixed sentence per verdict. The operator's own reason (`run.verdict_reason`)
stays internal: it can quote internal errors. Grafana alerts when a source has had no
published run for 36 hours ([health checks §8](health.md#8-grafana-dashboard-and-alert-rules)).

## 8. The reference at `/docs` and `openapi.json`

`/docs` is an HTML page that loads Scalar from the app itself:

- **Version:** `@scalar/api-reference` **1.88.0**, published on npm on 2026-12-10 and
  still the latest release on 2026-12-14. File:
  `dist/browser/standalone.js`, which carries its own CSS. Source:
  `https://registry.npmjs.org/@scalar/api-reference/-/api-reference-1.88.0.tgz`
  (npm integrity `sha512-YCsuG/t1H2oHbbngjCa+cv1bXCMc4EHewQOEhrTSLnu7G4bZ3ZCaSCwbbwh0leqK2aE6NbNyF1fU8H3vwouPCg==`).
  It is vendored at `src/lawc/api/static/scalar/1.88.0/`, with its `LICENSE` (MIT),
  `THIRD_PARTY_NOTICES` and a `SOURCE` file giving the file's SHA-256, which a test
  checks.
- **No third-party requests.** The page's scripts come from `/static/`, and
  `static/docs.js` turns off Scalar's telemetry, its AI agent, its MCP button and its
  developer tools, which would call scalar.com. The page's Content-Security-Policy
  allows only the page's own origin for scripts, connections, images and fonts, so a
  browser blocks any other request. A test parses the page and fails on any external
  URL or CDN host.
- **Caching:** the bundle is served under a path with its version, cached for a year
  (`immutable`); `docs.js` is revalidated on every load.
- **The source map.** `standalone.js` is byte for byte the npm file, so its last line
  still names `standalone.js.map`. The map is not vendored: a browser's developer
  tools ask this app for it and get a 404. No other host is involved.
- **Upgrading Scalar:** download the npm tarball, check its integrity against
  `npm view @scalar/api-reference@<v> dist.integrity`, copy `dist/browser/standalone.js`,
  `LICENSE` and `THIRD_PARTY_NOTICES` into `static/scalar/<v>/`, update `SOURCE` and
  `SCALAR_VERSION` in `lawc/api/app.py`, delete the old folder, and load `/docs` in a
  browser with its developer tools open: no request may leave the origin.

`/v1/openapi.json` is generated from the code on the first request for it. CI's
`types` job runs `lawc openapi --output openapi.json`, which exits 1 when the
description cannot be built (`tests/api/test_api_cli.py` proves it). Operation ids are
the endpoint functions' names (`list_sources`), so they must be unique; a test checks
that. Errors are described as `application/problem+json` with the `Problem` schema,
FastAPI's own validation-error schema is replaced, and each operation lists the
`apiKey` bearer scheme.

## 9. Keys from the command line

During the invite-only beta, the operator issues keys with `lawc` (against the
database in `LAWC_DATABASE_URL`):

| Command | Does |
| --- | --- |
| `lawc keys create --owner EMAIL [--label TEXT] [--quota N]` | creates a key; prints it once on stdout, and what to do with it on stderr |
| `lawc keys list` | every key: prefix, owner, label, quota, created, revoked, last day used |
| `lawc keys revoke PREFIX` | revokes the key with that prefix, at once |
| `lawc keys demo` | seeds the local demo key, once, and prints it; refused (exit 2) unless `LAWC_ENV=local` is set |

`--owner` is a name or an email. W17 adds accounts: `api_key` then gains an
`account_id`, filled from `owner`, and nothing else in this design changes.

**The local demo key.** The key
`lawc_demo00000000_LocalDemoKeyNeverAcceptedInProduction000000` belongs to
`demo@example.com` (label `demo`) and has the real key format. It is public on purpose,
like the demo login in `CLAUDE.md`, so it fails closed:

- **It works only where `LAWC_ENV=local` is set explicitly:** in the environment, or in
  `.env` (the local stack's `.env`, copied from `.env.example`, sets it). A missing
  `LAWC_ENV` counts as not local, although the setting's default is `local`: a
  deployment that forgets `LAWC_ENV` refuses the key. The rule is
  `Settings.demo_credentials_allowed`.
- **`lawc keys demo` seeds it,** once; running it again changes nothing. A request
  never creates its row: until it is seeded, the key is unknown (`invalid-api-key`).
- **Anywhere else, the key is refused before the database is read,** with the answer an
  unknown key gets, even when a copied local database holds its row.

```bash
uv run lawc keys demo   # from the host, with the stack's .env; prints the key
curl -H "Authorization: Bearer lawc_demo00000000_LocalDemoKeyNeverAcceptedInProduction000000" \
  http://localhost:8100/v1/sources
```

Inside Compose, `docker compose exec api python -m lawc keys demo` does the same.

## 10. Metrics and logs

| Metric | Labels | Counts |
| --- | --- | --- |
| `lawc_api_requests_total` | `outcome` (`served`, `throttled`) | requests with an accepted key |
| `lawc_api_auth_failures_total` | `problem` (the 401 type) | refused keys |

No metric carries a key or a prefix. Logs name a key by its prefix only; the secret is
never logged, and never reaches the database. A refused key, a 429 and every 500
(with its `request_id`) are logged.

## 11. For later units

- **W14:** put routes in `src/lawc/api/routes/<name>.py` with
  `router = metered_router(tags=[...])` from `lawc.api.metering`. The app includes
  every module in `lawc.api.routes` that defines `router` (or `routers`), in module-name
  order, so `app.py` needs no edit; within a module, declare a fixed path such as
  `/v1/works/search` before `/v1/works/{id}`. A test fails if a `/v1` route lacks the key check, or if one other
  than `/v1/usage` is not counted. Attach `Provenance` to each document; a withdrawn
  work's 410 is a problem type of W14's own.
- **W15:** the same for `routes/watches.py`. A body larger than 1 MiB gets a 413
  problem (`lawc.api.app.BodyLimit`), whether or not it declares its length.
- **W17:** keys gain `account_id` (section 9). Session-authenticated routes are not
  `metered_router`s; the guard test lists them when they arrive. Seed and accept the
  demo sign-in only when `Settings.demo_credentials_allowed` (section 9), not
  `demo_login_allowed`, which is also true when `LAWC_ENV` is missing.
- **W18:** set `LAWC_API_ACCESS_CONTACT`; keep `/metrics` off the public hostname; the
  API has no CORS headers and no per-minute burst limit, so Traefik's rate limiting
  is the burst guard.

## 12. Verification

Verified on 2026-12-14 against Postgres 17.12 in the local stack with
`LAWC_REQUIRE_STACK=1 uv run pytest tests/api tests/db tests/test_roles.py`, which
covers each acceptance criterion of W13: a
missing key's 401 body says how to get a key, a revoked key gets its own 401, a key
over quota gets a 429 with `Retry-After`, `api_usage` counts requests per key per day
(also under concurrency), and `/docs` holds no external host. The migration's
upgrade, downgrade and model agreement are in `tests/db/test_db_migrations.py`.
`tests/api/test_api_demo_key.py` proves the demo key fails closed: without `LAWC_ENV`
it is refused like an unknown key, even with its row; no request creates its row; and
a `.env` copied from `.env.example` lets `lawc keys demo` seed it and the API admit it.
