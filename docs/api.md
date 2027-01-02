# API

**Status:** active. **Last updated:** 2027-01-02. **Last verified:** 2027-01-02 ([tests](../tests/api/) against Postgres 17; §8.1: [guides](../tests/api/test_api_guides.py); §7: [amendments](../tests/api/routes/test_unapplied_effects.py), [class](../tests/api/routes/test_class_kind_extent.py), [state](../tests/api/routes/test_state.py)); 2026-12-31 (§7.6: [deletions](../tests/api/routes/test_deleted.py)); 2026-12-30 (§10: [requests](../tests/api/test_api_traffic.py)); 2026-12-21 (§8's policies; [the landing tests](#12-verification)). **Covers:** `src/lawc/api/**`. **Supersedes:** none.

> Purpose
>
> How law-collector's paid API works: API keys, daily quotas and usage, the error
> format, provenance, the data endpoints (coverage, works as of a date, versions,
> provisions, diffs, the change feed, publications and search), watches, the reference
> page at `/docs` and the `lawc keys` command. Read it before adding an endpoint or
> deploying the API (W18). The landing page at `/` is in [landing page](landing-page.md). The subscriber web app at `/app`, its sign-in and its own
> endpoints under `/app/api` are in [web app](web-app.md). Why FastAPI and
> Scalar: [ADR-0008](adr/0008-api-fastapi-scalar-standard-webhooks.md).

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
| `GET /v1/resolve?id=` | yes | yes | the works an identifier names (BWB id, CELEX, ELI, any alias) |
| `GET /v1/works` | yes | yes | works, filtered by jurisdiction, source, type, title words, date in force and language |
| `GET /v1/works/{id}?as_of=&lang=` | yes | yes | the work's text valid on a date: its version, provisions and provenance |
| `GET /v1/works/{id}/versions` | yes | yes | every version of the work, with its four kinds of date |
| `GET /v1/works/{id}/provisions/{path}?as_of=` | yes | yes | one provision valid on a date |
| `GET /v1/works/{id}/diff?from=&to=` | yes | yes | what changed between two dates: per provision, with a redline |
| `GET /v1/changes?cursor=` | yes | yes | the change feed, in order, withdrawals included |
| `GET /v1/publications?date=` | yes | yes | what an official gazette published on a date |
| `GET /v1/search?q=` | yes | yes | full-text search of the provisions valid on a date |
| `POST /v1/watches` | yes | yes | creates a watch: changes matching its filters are POSTed, signed, to its URL ([webhooks](webhooks.md)) |
| `GET /v1/watches` | yes | yes | the key's watches |
| `GET /v1/watches/{id}`, `DELETE /v1/watches/{id}` | yes | yes | one of the key's watches; deleting it stops its deliveries (204) |
| `GET /v1/watches/{id}/deliveries` | yes | yes | the watch's deliveries, newest first, with every attempt |
| `GET /v1/usage?days=30` | yes | no | the caller's quota and requests per day |
| `GET /v1/openapi.json` | no | no | the OpenAPI 3.1 description |
| `GET /` | no | no | the landing page, in English or Dutch, with links to the reference, the guides and the web app ([landing page](landing-page.md)) |
| `GET /how-it-works` | no | no | the how-it-works page, in English or Dutch: what the service does and how it stays reliable, in plain words ([landing page](landing-page.md)) |
| `GET /updates` | no | no | the updates page, in English or Dutch: how much Constanto holds and how fast it grows ([landing page §7](landing-page.md#7-the-updates-page)) |
| `GET /docs` | no | no | the Scalar reference |
| `GET /static/...` | no | no | the pages' files: Scalar and `docs.js` for `/docs`, and `landing/` for the public pages |
| `GET /guides/...` | no | no | the API guides, a static site ([section 8.1](#81-the-guides-at-guides)) |
| `/app/api/...` | no (a session) | no | the web app's own endpoints, behind a session cookie; not in the OpenAPI description ([web app §8](web-app.md#8-the-appapi-endpoints)) |
| `GET /app/...` | no | no | the subscriber web app, a single-page app ([web app §9](web-app.md#9-serving-the-web-app-at-app)) |
| `GET /problems/{type}` | no | no | a page describing one error type |
| `GET /readyz` | no | no | 200 when the API can do its work, 503 when the database or the worker does not answer (below) |
| `GET /healthz`, `GET /metrics` | no | no | liveness for Compose, Prometheus metrics (on the metrics port; below) |

- **Every `/v1` data endpoint needs a key.** Coverage (`/v1/jurisdictions`,
  `/v1/sources`) is data too: keying it keeps one rule for clients and meters every
  call. Prospects read coverage in the guides (W16).
- **The reference and the OpenAPI file are public,** so a prospect can read the
  contract before asking for a key.
- **`/healthz` and `/metrics` stay at the root, outside `/v1`.** The Compose
  healthcheck calls `/healthz`. `lawc api` ([`src/lawc/roles.py`](../src/lawc/roles.py))
  answers 404 at `/metrics` on the app port, which the public hostname reaches, and
  serves the metrics on `LAWC_API_METRICS_PORT` (9102) instead (W18). Only the local
  stack (`LAWC_ENV=local`, published on 127.0.0.1) keeps them on the app port too.
- **`/healthz` says that the process runs; `/readyz` says that it can answer** (W53,
  [`readiness.py`](../src/lawc/api/readiness.py)). `/healthz` never asks the database, so it
  stays 200 while every request hangs. Point an alert at `/readyz`, and leave Compose's
  healthcheck on `/healthz`: restarting the API does not mend a database.
  - **200** `{"status": "ok"}` when Postgres answers and the newest worker heartbeat is at
    most 60 seconds old. Postgres can answer reads from memory while its disk hangs; the
    heartbeat is a write every 10 seconds.
  - **503** `{"status": "unavailable"}` otherwise. The reason goes only to the log, as
    `not ready: ...`, when it changes; `ready again` follows.
  - **It answers within about 5 seconds** whatever the database does: a check gets 4
    seconds. One check runs at a time, on a connection of its own, and its result counts for
    5 seconds. An outage costs one thread and one connection.
  - **It is also 503 while the worker is down,** as during a deploy, and without a worker,
    as when only `lawc api` runs. An alert should wait 5 minutes.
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
- **A key may belong to an account** (`api_key.account_id`): the keys a subscriber
  creates in the web app do ([web app §8](web-app.md#8-the-appapi-endpoints)). The
  account changes nothing on `/v1`: a key is checked, counted and owns its watches the
  same way with an account or without one, as every operator-issued key is.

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
| A counted endpoint, key within its quota, whatever the response (200, or any 4xx or 5xx after the key check: 404, 410, 422, 500, 503) | yes | no |
| A counted endpoint, key over its quota (429) | no | yes |
| `GET /v1/usage`, whatever the response | no | no |
| A path with no endpoint (404 `not-found`) | no (no key is read) | no |

A request is counted when it is admitted, before its endpoint runs, so **any 4xx or 5xx
answered after admission counts toward the quota**: an unknown work's 404, a withdrawn
work's 410, a bad parameter's 422, a 500, and a 503 such as a read that ran past its
time limit (`query-timeout`, section 7.2). Only the refusals before admission are free:
a 401 and a 429, and a 503 when the database cannot be reached to check the key. A path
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
zero for a day without requests, so it charts as is (the [web app](web-app.md) draws it).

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
  "detail": "This request has no API key, so Constanto cannot tell who is calling. Send your key in the Authorization header: `Authorization: Bearer <your key>`. Constanto is in an invite-only beta: to get a key, ask the person who invited you to the beta.",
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
opened, documents the problem. The API answers at more than one address
([brand §1.1](brand.md#11-the-name-and-the-taglines)), so an absolute URL would tie the
clients that match on it to one of them. A relative URL is the same on every host and resolves to that host's `GET /problems/{type}` page.

| Type | Status | When |
| --- | --- | --- |
| `missing-api-key`, `invalid-api-key`, `revoked-api-key` | 401 | section 3.3 |
| `quota-exceeded` | 429 | the key's daily quota is used up (section 4) |
| `not-found` | 404 | no endpoint at that path |
| `unknown-source` | 404 | `/v1/sources/{key}/status` with a key no source has |
| `unknown-work`, `no-version-on-date`, `unknown-provision` | 404 | no work has that id or identifier; the work has no version valid on the date in the language; the version has no provision at the path (section 7.2) |
| `work-withdrawn` | 410 | the work was withdrawn by its source or taken down (section 7.2) |
| `unknown-watch` | 404 | the key has no watch with that id: none, deleted, or another key's ([webhooks §2](webhooks.md#2-watches)) |
| `watch-limit-reached` | 409 | the key already has 25 watches |
| `webhooks-unavailable` | 503 | the server has no signing key of its own (the public local key, anywhere `LAWC_ENV=local` is not set explicitly), so the watch endpoints are off; a request without a valid key gets its 401 first |
| `method-not-allowed` | 405 | the endpoint exists but not for that method (an `Allow` header lists the right ones) |
| `invalid-request` | 422 | a parameter is missing or invalid; `errors` lists each one |
| `service-unavailable` | 503 | the database cannot be reached; `Retry-After: 30` |
| `query-timeout` | 503 | a database query of a law endpoint ran past its 5-second limit (section 7.2); `Retry-After: 30` |
| `internal-error` | 500 | an unexpected error; logged with the `request_id` |
| `about:blank` | other 4xx | any other HTTP error, titled by its status: a body over 1 MiB gets a 413 |

**Adding a type.** Define it where it is raised, with
`lawc.api.errors.problem_type(slug, status, title, description)`, and raise
`ProblemError(type, detail)`. The type joins the `/problems/{type}` pages by itself.
Each `detail` names what failed, why, and the next step.

## 6. Provenance

Every text comes from an official source, and customers must be able to show which, so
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
| `authoritative` | whether the source gives its own publication legal force (the Official Journal does; consolidations are for information only). It describes the source's publication, not the API's copy |
| `authentic_url` | the publication with legal force, such as the Official Journal PDF, when the source names one |
| `integrity` | whether the bytes matched the hash the source declared for them: `verified`, `unverified` or `none` (below) |

The first four, `authoritative`, `authentic_url` and `integrity` come from the
`expression` row ([data model §5](data-model.md#5-provenance)); licence and attribution
come from the source's `source.toml`. `Provenance.for_expression(expression,
source_config)` builds it.

**`integrity`.** Some sources declare a hash for each file (the BWB's manifests give a
SHA-512 and a size), and the fetch layer checks the bytes against it
([fetch layer §5](fetch-layer.md#41-declared-hashes-and-integrity)):

- `verified`: the bytes match the declared hash.
- `unverified`: the source declared a hash and a size, and the file it serves matches
  neither. Its record is stale: it describes an older rendering of the file (the BWB
  re-rendered many files in 2017 without updating their manifests,
  [nl_bwb §4.1](sources/nl-bwb.md#41-stale-manifest-entries)). The text is what the
  source serves now, but no declared hash vouches for it; a client that needs that can
  filter on it or flag it. A file whose size matches but whose hash does not is never
  served: law-collector refuses it.
- `none`: the source declares no hash (eu_cellar and nl_op), or the copy was collected
  before law-collector recorded the check (2026-12-18), and has not been fetched since.

**Where it appears.** Every `version` object (section 7.2) has a `provenance` member,
built from the expression it describes, and every response that carries a document's
text, title or dates carries such a version: a work's document, its versions, a
provision, both sides of a diff, each list item and each search hit. A change event
carries the provenance of the version it reports, except a `withdrawn` event, whose
version is no longer served.

**How public text describes it.** `provenance` is how a response names its official source
(F17). Customer-facing text presents that as a strength and carries no disclaimer (the
owner's rule, 2027-01-01: [voice](../brand/design-system/project/voice.md#limits-and-disclaimers));
legal exclusions belong in the terms of service.

**The coverage endpoints carry no document provenance:** their data is
law-collector's own description of its sources, not a document. `GET /v1/sources`
carries the source-level part instead: each source's `licence` and `attribution`.

## 7. Data endpoints

Every data endpoint is a `GET` under `/v1` that needs a key and is counted (section 4).
Section 7.1 describes law-collector's coverage; the rest serve the law it collected.

### 7.1 Coverage

They read the registry (each source's `source.toml`), so a source appears as soon as
its package exists, before its first run; `enabled: false` means it does not collect
yet. One that only keeps daily copies is left out
([collectors §6.6](collectors.md#66-keeping-daily-copies-without-publishing-collect_only)),
until its copies are read and published (`read_copies = true`).
Lists are wrapped as `{"data": [...]}`.

- **`GET /v1/jurisdictions`:** each jurisdiction code, its name, and its sources' keys.
- **`GET /v1/sources`:** key, name, jurisdiction, description, `enabled`, `extents`,
  licence, attribution and the URL of its status. `extents` are the codes and names of the
  parts of the country that the source gives as `extent` (`[extents]` in `source.toml`), in
  that file's order. It is empty for a source that gives none.
- **`GET /v1/sources/{key}/status`:** read from the `run` table:

| Member | The run it describes |
| --- | --- |
| `last_run` | the latest run that is made to publish, maybe still running |
| `last_judged_run` | the latest run with a verdict |
| `last_published_run` | the latest `publishable` run, by when it finished: the data clients see is from it (the rule `lawc.health.last_good_runs` uses) |

Each gives the run's kind, status, start, end, verdict and a `reason` written for
clients, one fixed sentence per verdict. The operator's own reason (`run.verdict_reason`)
stays internal: it can quote internal errors. Grafana alerts when a source has had no
published run for 36 hours ([health checks §8](health.md#8-grafana-dashboard-and-alert-rules)).

### 7.2 Conventions of the law endpoints

The routes are in `lawc.api.routes` (`works`, `changes`, `publications`, `search`) and
their response models in `lawc.api.schemas`.

- **Works, versions, provisions.** A *work* is a law or a publication; a *version* is one
  text of it in one language, valid for a period (the data model's *expression*); a
  *provision* is an article or another unit, under a `path` that stays the same across
  versions ([data model §1](data-model.md#1-concepts)).
- **Ids.** The `id` of a work, a version or a change event is law-collector's own
  number, never reused. Paths take a work's `id`. To find it from a source's identifier
  (a BWB id, a CELEX number, an ELI), call `GET /v1/resolve?id=` (section 7.3).
- **Dates** are `YYYY-MM-DD`; times are RFC 3339, in UTC.
- **`as_of` and "today".** A read as of a date gets the version valid on that date: the
  one whose validity contains it, and when several do, the latest start, then the
  latest observation ([data model §4](data-model.md#4-reading-a-version-as-of-a-date)).
  Without `as_of`, the date is **today in the work's jurisdiction** (`NL`:
  Europe/Amsterdam, `EU`: Europe/Brussels, `DE`: Europe/Berlin, `GB`: Europe/London,
  any other: the zone of its source), because a law takes effect at local midnight, not at 00:00 UTC.
  Every response states the `as_of` it used.
- **Languages.** `lang` is an ISO 639-1 code (`nl`, `en`) in any case. Without it, a
  work's document is in English when the work has an English version valid on the
  date, else in the first language, by code, that has one.
- **What a text is, and where it applies.** The accepted note is
  [law, rules and guidance](specs/270101-law-rules-and-guidance.md).

  | Field | On | Holds |
  | --- | --- | --- |
  | `class` | a work, also in events and hits | `legislation`, `regulator_rules`, `guidance` or `publication`, the same for every source. It is worked out for each answer from `[classes]` in `source.toml` (`lawc.collectors.classes.class_of`) and is stored nowhere, so it can change without an event. Null for a type without a class, and in an event of a source whose package is gone |
  | `kind` | a provision, also in hits and events | `rule`, `guidance`, `evidential_provision` or `other`, where one document mixes them. Null when the class says it. In an event it is `provision.kind`, as it was then |
  | `extent` | a version and a provision, also in hits | a list of the source's own codes (`GET /v1/sources`). Null on a version: the source does not say. Null on a provision: the version's extent applies |
  | `source_changed_on` | a version and a provision | the source's own date of last change, or null |
  | `state` | a version and a provision | `no_longer_current` on a version, `not_in_force` on a provision, else null. The text stays |
  | `state_since`, `page_url` | a version, also in events | the day the source gives for the state; the official page, for people |

  For a source that gives only its text of today: This source publishes its
  current text. `valid_from` is the day Constanto first read this version.
  `source_changed_on` is the day the source last changed it.
- **The four kinds of date** (F3) are on every `version` object: validity
  (`valid_from`, `valid_to`), efficacy (`efficacy_from`, `efficacy_to`; null means the
  same as validity), publication (`published_on`, `gazette_ref`) and `observed_at`
  (when law-collector first saw the version), with `source_declared` (false when
  law-collector inferred the validity dates). **Every `*_to` date is exclusive:** the
  first day the version no longer holds, so BWB's inclusive end date 2026-12-04 is
  `valid_to` 2026-12-05. When law-collector last fetched the text is
  `provenance.retrieved_at`.
- **Provenance** is on every version (section 6).
- **Unapplied effects** (F9, W11). Every document, list item and search hit carries
  `unapplied_effects`, the amendments that the source knows of and has not put in the text yet, and
  `unapplied_effects_total`, their number. Both are of the language of the version shown, and of today, also with an
  older version.
  - `GET /v1/works/{id}` gives them all (`Repository.unapplied_effects_of`). Every other answer gives the
    newest three, because a law can have 1,500. One query reads them for a whole page
    (`lawc.api.routes.works.effects_out`). For 100 laws with 1,500 each it took 19 ms after a vacuum, and 54 ms
    while the rows were freshly written.
  - The newest are those first seen last, then those that start last (without a day after those with one).
  - `/versions` without `lang` shows several languages: the newest three of each, and the number of all. Each
    amendment has its `language`.
  - `in_force_on` is the first day on which the amendment is in force. `dates` has every day with its `part`, because an
    amendment can be in force for some purposes only. `date_to_come` is true when the source says that a day is still to
    be fixed. With both empty and `date_to_come` false, the source says nothing of the day.
  - `requires_applied` is whether the source will put the amendment in the text, and null when it does not say.
  - A change of the list sends no event, to the feed or to a watch.
- **Missing versions** (W75). The same answers carry `missing_versions`: versions that
  law-collector knows of and does not have, so that an old text is never taken for the newest.
  Each has its `language`, `valid_from`, `name` (a CELEX number, to find the text at the source)
  and `reason`: `not_readable` (the file is too large or could not be read), `not_delivered` (the
  source lists it and gave no file) or `not_collected` (law-collector has no record of trying it).

  | Answer | Names |
  | --- | --- |
  | a work, a provision | every one in the language shown, newer than the version shown, that started by `as_of` |
  | a list item, a search hit | the newest of those, by `in_force_on`, `as_of` or today |
  | a diff | those of either side, each by its own date |
  | a work's versions | every one of the work, in `lang` when given, future ones included; not one that starts on the same day as a version we have (the source may list a version under two ids) |

  **An empty list means that law-collector knows of none, not that there is none.** A law without
  any version here is not in the API at all. The rows are in `missing_version`
  ([data model §6](data-model.md#6-change-withdrawal-and-quarantine)); they come with the work's
  source in one query for every work of a response (`lawc.api.routes.works.works_out`).
- **Every read has a time limit.** Each response is read in one read-only transaction
  (`lawc.api.routes.works.read_session`), whose database queries may run for 5 seconds
  each (`READ_STATEMENT_TIMEOUT_MS`: Postgres's `statement_timeout`, set for that
  transaction only, as `SET LOCAL` does). `jit` is off there too: compiling a query takes up
  to 200 ms, more than a page needs. A query stopped at the limit answers
  `503 query-timeout` with `Retry-After: 30`, never a 500: the detail says to retry,
  and for search how to narrow the query. Like any error after the key check, it counts
  toward the quota (section 4.2).
- **Withdrawn works** (F6). A work its source withdrew, or that was taken down, answers
  `410 work-withdrawn` on every path under `/v1/works/{id}` and on `/v1/resolve`, and is
  left out of every list and every search. The problem body adds `work_id`,
  `withdrawn_at` and `reason` (`source_withdrawn` or `takedown`). The change feed keeps
  the work's `withdrawn` event (section 7.6). A withdrawn version of a live work is left
  out the same way: `as_of` reads serve the versions that remain.
- **Paged lists** answer `{"data": [...], "has_more": ..., "next_cursor": ...}`. Send
  `next_cursor` back as `cursor` for the next page; `limit` sets the page size. Lists
  that are short by nature (`/v1/resolve`, a work's versions) are not paged:
  `{"data": [...]}`.
- **Cursors are opaque** strings: send them back unchanged and never build or parse
  one. They stay valid (none expires), and each works only on the endpoint that issued
  it; any other gets a 422. Opaque, so law-collector can change what a cursor holds
  without a `/v2`. Under the hood a cursor names a position: the last id seen, or for
  search an offset.
- **Invalid parameters** get `422 invalid-request`, with `errors` naming each one
  (section 5): a malformed date, a damaged cursor, an unknown `source`,
  `jurisdiction`, `class`, `kind`, `extent` or `state` (the detail lists the known ones; an
  extent is known when a public source declares it), `from` after `to`, and a NUL
  character (`%00`) in any query or path value, which no law text or identifier holds
  and Postgres text can't store.

| Problem type | Status | When |
| --- | --- | --- |
| `unknown-work` | 404 | no work has the `id`, or no work is named by the identifier given to `/v1/resolve` |
| `work-withdrawn` | 410 | the work was withdrawn or taken down |
| `no-version-on-date` | 404 | the work has no version valid on the date in the language; the detail gives the languages and the first start date it has |
| `unknown-provision` | 404 | the version valid on the date has no provision at the path |
| `query-timeout` | 503 | a database query of the read ran past 5 seconds; retry after `Retry-After` (30 seconds) |

A `version` object:

```json
{
  "id": 3, "native_id": "BWBR0039792_2026-12-05_0", "language": "nl",
  "title": "Regeling vergoedingen militairen DSI",
  "valid_from": "2026-12-05", "valid_to": null,
  "efficacy_from": null, "efficacy_to": null,
  "published_on": null, "gazette_ref": null,
  "observed_at": "2026-12-14T15:24:43Z", "source_declared": true,
  "extent": null, "source_changed_on": null,
  "state": null, "state_since": null, "page_url": null,
  "provenance": {"source": "nl_bwb", "source_url": "https://repository.officiele-overheidspublicaties.nl/bwb/...",
                 "retrieved_at": "2026-12-14T15:24:43Z", "sha256": "490e35a1...",
                 "licence": {"name": "...", "url": "..."}, "attribution": "...",
                 "authoritative": false, "authentic_url": null, "integrity": "verified"}
}
```

A `work` object: `id`, `source`, `jurisdiction`, `class`, `type` (as the source names it:
`wet`, `ministeriele-regeling`, `staatsblad`), `native_id`, `identifiers` (each
`scheme` and `value`), `languages` and `url`.

### 7.3 Finding works: `/v1/resolve` and `/v1/works`

**`GET /v1/resolve?id=&scheme=`** matches `id` exactly (case-sensitive, no shape
check, F23) against every work's native id and aliases, or only the aliases of
`scheme` when it is given (`bwb`, `celex`, `eli`, `juriconnect`). It answers the works
it names as `{"data": [item, ...]}`; usually one. No match is `404 unknown-work`; a
match only among withdrawn works is `410 work-withdrawn`.

**`GET /v1/works`** lists works by `id`, oldest first, paged (up to 1,000 a page,
default 100). Filters, all optional and combined with AND:

| Parameter | Keeps works... |
| --- | --- |
| `jurisdiction` | of this jurisdiction (`NL`, `EU`) |
| `source` | from this source (`nl_bwb`) |
| `class` | of this class (`legislation`) |
| `type` | of this type, exactly as the source names it |
| `q` | with a version whose title contains every word of `q`, in any case (a substring match; up to 10 words) |
| `in_force_on` | with a version valid on this date |
| `lang` | with a version in this language |
| `kind` | whose version in force has a provision of this kind (`rule`) |
| `extent` | whose version in force applies here, or a provision of it. With `kind`, one provision has both, and its own extent goes before its version's |
| `state` | whose version in force has this state (`no_longer_current`) on that day. A mark without a day (`state_since` null) counts for every day |

The filters on a version test one version: a work is kept when one of its versions passes
them all. For `kind`, `extent` and `state` that is the version in force on `in_force_on`, or
today in the work's jurisdiction. Null never matches. `kind` and `extent` look only at
sources that declare the value (`provision_kinds` and `[extents]` in `source.toml`), so they
never read the provisions of the others.

Each item of both is `{"work": {...}, "version": {...}, "unapplied_effects": [...],
"unapplied_effects_total": 0, "missing_versions": [...]}`.
`version` is the one the work is listed by, so its title names the work: in `lang`
when given; preferably valid on `in_force_on` (else today); then English, then by
language code; and when none is valid on that date, the latest. With `kind`, `extent` or
`state` it is a version that passed. It is null only for a
work with no version left to serve.

### 7.4 A work as of a date, its versions and a provision

**`GET /v1/works/{id}?as_of=&lang=`** answers the text valid on `as_of`:

```json
{
  "work": {"id": 1, "source": "nl_bwb", "jurisdiction": "NL", "class": "legislation",
           "type": "ministeriele-regeling", "native_id": "BWBR0039792", "identifiers": [{"scheme": "bwb", "value": "BWBR0039792"}],
           "languages": ["nl"], "url": "/v1/works/1"},
  "as_of": "2026-12-05",
  "language": "nl",
  "version": {"id": 3, "valid_from": "2026-12-05", "valid_to": null, "provenance": {...}},
  "provisions": [
    {"path": "/Artikel1", "number": "1", "heading": "Begripsomschrijving",
     "text": "In deze regeling wordt verstaan onder: ...", "sha256": "5c0e...",
     "deleted_by": null, "kind": null, "extent": null, "source_changed_on": null, "state": null}
  ],
  "unapplied_effects": [],
  "unapplied_effects_total": 0,
  "missing_versions": []
}
```

`provisions` are in document order. `sha256` is the hash of the provision's normalised
number, heading and text ([pipeline §4](pipeline.md#4-normalisation-and-the-hash)):
equal hashes mean equal text, so a client can tell what changed without comparing
text.

**`GET /v1/works/{id}/versions?lang=`** lists every version still served, by language,
then validity start, then observation; with the work, its unapplied effects and its missing
versions.

**`GET /v1/works/{id}/provisions/{path}?as_of=&lang=`** answers one provision of the
version valid on `as_of`, with that version and the work. `{path}` is a provision's
`path`; its leading slash is optional, so `/Hoofdstuk1/Artikel1` is
`/v1/works/1/provisions/Hoofdstuk1/Artikel1`.

### 7.5 Diffs: `GET /v1/works/{id}/diff?from=&to=&lang=`

Compares the version valid on `from` with the one valid on `to` (default: today), in
one language, with the alignment the pipeline uses to emit change events
([pipeline §5](pipeline.md#5-aligning-provisions)), so a diff and the feed agree
(except in a large diff, below):

```json
{
  "work": {...}, "language": "nl",
  "from": {"as_of": "2026-12-04", "version": {...}},
  "to": {"as_of": "2026-12-05", "version": {...}},
  "summary": {"added": 0, "removed": 0, "modified": 1, "renumbered": 0, "unchanged": 7},
  "redline": "fine",
  "changes": [
    {"kind": "modified", "path": "/Artikel1", "previous_path": "/Artikel1",
     "number": "1", "previous_number": "1", "heading": "...", "previous_heading": "...",
     "text": "...", "previous_text": "...", "similarity": null, "redline": "fine",
     "redline_html": "1 Begripsomschrijving\n... van de afdeling <del>operaties 2</del><ins>opsporing</ins> en ..."}
  ],
  "unapplied_effects": [],
  "unapplied_effects_total": 0,
  "missing_versions": []
}
```

- **`changes`** lists the provisions that differ, in `to`'s document order, then the
  removed ones in `from`'s order. `kind` is `added`, `removed`, `modified` or
  `renumbered`. Members without `previous_` describe the provision in `to` (null for
  `removed`); `previous_` members describe it in `from` (null for `added`). A
  `renumbered` provision has a `similarity` (1.0 when only its number or path moved;
  below 1.0 when its text changed too).
- **`from` must not be after `to`.** Equal dates, or two dates with the same version,
  give no changes.
- **The language** is `lang` when given. Without it, the diff compares the preferred
  language (English, else the first by code) among the languages with a version valid
  on both dates. When no language has a version on both, it takes the preferred
  language on `to` (else on `from`), and the date without a version in it answers
  `404 no-version-on-date`.
- **The redline is a member, `redline_html`, of each change,** not a second
  representation of the whole diff by content negotiation: one request gives the
  structured diff and something to show, JSON stays the endpoint's only media type, and
  no cache has to vary on `Accept`. Each is an HTML fragment of the provision: its
  number and heading on the first line, then its text, with deleted words in `<del>`
  and inserted words in `<ins>`. **Every character of source text is escaped**
  (`&`, `<`, `>`, `"`, `'`): the text is third-party content, and the two tags are the
  only markup, so a client may insert the fragment into a page as is. Line breaks
  stay `\n`; show it with `white-space: pre-wrap`.
- **`redline`** says how a redline was made: `fine` marks the deleted and inserted
  words; `coarse` is the whole old text in one `<del>` and the whole new text in one
  `<ins>`. Each change has one, and the diff has one: `coarse` when the whole diff is
  coarse (below), so every change's is too.

**Large diffs are bounded.** Matching word by word, and pairing a moved provision with
its old text by similarity, both grow with the square of the text compared. So a diff
does a bounded amount of work, in a worker thread (`asyncio.to_thread`) so that other
requests are not held up while it runs, however large the law:

- **A long provision gets a coarse redline:** when its old or its new text has more
  than 2,000 tokens (`REDLINE_MAX_TOKENS`). A token is a word or a run of punctuation;
  spaces and line breaks are not counted.
- **A large diff is coarse:** when the provisions that differ (every provision in
  `changes`: numbers, headings and texts, old and new together) hold more than 50,000
  tokens (`DIFF_MAX_TOKENS`), the diff's `redline` is `coarse`, so is every change's,
  and the alignment skips its similarity pass.
- **The similarity pass stops at 2,500 pairs** (`DIFF_MAX_FUZZY_PAIRS`; the pipeline
  allows 100,000): when the provisions left unpaired after the exact passes would make
  more pairs than that (more than 50 removed by 50 added, say), the pass is skipped for
  that diff.
- **Without the similarity pass,** a provision that moved *and* whose text changed is
  shown as `removed` plus `added`, not `renumbered`. Provisions that moved with their
  heading and text unchanged are still `renumbered`. Only there does the diff's
  alignment differ from the pipeline's, which has no token budget and allows 100,000
  pairs, so the feed can say `renumbered` where such a diff says `removed` and `added`.
- The structured fields (`text`, `previous_text`, paths, numbers, the summary) are
  never cut.

### 7.6 The change feed: `GET /v1/changes`

Every change law-collector published, in the order it was published, as change events
([pipeline §6](pipeline.md#6-change-events)): `added`, `modified`, `removed`,
`renumbered`, `withdrawn` and `state_changed`. New kinds can be added, and a client ignores
one it does not know. It is append-only: an event never changes and nothing is
inserted behind it. Only runs that passed their health checks publish events
(ADR-0007), so a broken run never reaches the feed.

| Parameter | |
| --- | --- |
| `cursor` | where to continue: a `next_cursor`, or an event's `cursor` |
| `start` | without `cursor`: `earliest` (default), the first event; or `latest`, the end of the feed (an empty page whose `next_cursor` follows only new events) |
| `jurisdiction`, `source`, `class`, `type`, `work` | only events of works that match; `work` is a work's `id`, and `class` is the class the work has now, which can change without an event |
| `corrections` | `false` leaves out the events with `correction: true`; default `true` |
| `limit` | events per page, 1 to 1,000, default 100 |

**The cursor never repeats or skips an event, even while runs publish.** The database
serialises event writers, so ids become visible in increasing order, and a writer's
ids are visible only once every lower id is ([data model §6](data-model.md#6-change-withdrawal-and-quarantine)).
Each page is read in one snapshot (a repeatable-read, read-only transaction): the
events after the cursor, and the highest event id the snapshot sees. When the page holds
everything after the cursor (`has_more` false), `next_cursor` is that highest id, so a
filtered reader moves past the events it does not match; otherwise it is the page's last
event. An event that commits while a page is read has a higher id than the snapshot
saw, so the next page has it. (`lawc.api.routes.changes.events_after` is
`Repository.changes_after` with the `source` filter added, on the same tombstone
filters.)

- **`next_cursor` is always set,** even on an empty page: keep it, and poll with it.
  When `has_more` is false you are at the end; sources publish once a day, so polling
  more than hourly gains nothing.
- **A cursor holds a position in the whole feed,** so it works with any filters, and
  each event's own `cursor` resumes the feed right after it (for example, after the
  last event a webhook delivered, W15). A cursor ahead of the feed (not issued by this
  deployment) gets a 422.
- **Apply the events of one version together, removals first.** A path can go and be in use again in
  one version, as when Article 5 becomes Article 4: the events come with the removals first, and a
  `renumbered` one takes its text from `previous_path` in the version before.
- **A withdrawn work** keeps only its `withdrawn` events in the feed, which tell
  clients to delete their copies: one for the work, and one for each version withdrawn
  before it. Its earlier events are no longer served
  (F6), so a client that reads past them later sees only the withdrawal.
- **A withdrawn work that the source serves again** comes back with its earlier history
  and one `added` event of scope `work`:
  [pipeline §3](pipeline.md#3-publishing-a-staged-document) and
  [§7](pipeline.md#7-withdrawals-and-tombstones) have the rule.

An event (`lawc.api.schemas.changes.ChangeEvent`):

```json
{
  "id": 42, "cursor": "YzE6NDI", "kind": "renumbered", "scope": "provision",
  "recorded_at": "2026-12-14T05:02:11Z",
  "work": {"id": 7, "source": "nl_bwb", "jurisdiction": "NL", "class": "legislation",
           "type": "wet", "native_id": "BWBR0001886", "url": "/v1/works/7"},
  "version": {"id": 19, "native_id": "BWBR0001886_2027-01-01_0", "language": "nl",
              "valid_from": "2027-01-01", "state": null, "state_since": null, "page_url": null},
  "previous_version_id": 12,
  "provision": {"path": "/Artikel4", "number": "4", "previous_path": "/Artikel3",
                "previous_number": "3", "kind": null, "text_changed": false,
                "similarity": 1.0, "deleted_by": null, "deleted_since": null},
  "change_class": "moved",
  "correction": false,
  "state_change": null,
  "withdrawal": null,
  "provenance": {...}
}
```

| Member | Holds |
| --- | --- |
| `kind`, `scope` | what happened, and to what: `work` (a new or withdrawn work), `expression` (a new or withdrawn language or version, or one whose state changed), `provision` |
| `version` | the version the event is about: the new one, or the withdrawn one (its ids stay in the event; its text is no longer served). `state`, `state_since` and `page_url` are from the event, as they were then, and null in an event without them |
| `previous_version_id` | the version it was compared with; equal to `version.id` for an in-place correction and for `state_changed` |
| `provision` | provision events: `path`/`number` after the change (null for `removed`), `previous_path`/`previous_number` before it (null for `added`); `kind`, what the provision was then (null in an event from before the kinds); `text_changed` and `similarity` for `renumbered`; `deleted_by` and `deleted_since` for a deletion (below) |
| `change_class` | what kind of change it is: `text`, `added`, `removed`, `repealed`, `figures`, `reference`, `moved`, `formatting`, `punctuation` or `correction` ([the rules](pipeline.md#61-the-class-of-a-change)). Null for an event about a whole work or version, for a kind without rules, when no class could be given, and for events from before the classes. It filters nothing |
| `correction` | the text was corrected and the law did not change: the source changed a version in place, or we read the same file better. The second can also come with a new version, for what was in the version before already |
| `state_change` | for `state_changed`: the version's state `before` and `after`, null on a side without a mark |
| `withdrawal` | for `withdrawn`: `reason`, `source_withdrawn` or `takedown` |
| `provenance` | the version's provenance; null for `withdrawn` |

**A text that is no longer current** stays served, and its event is `state_changed`, once per
change of the mark:

```json
{"kind": "state_changed", "scope": "expression",
 "work": {"class": "guidance", "...": "..."},
 "version": {"native_id": "2026-03-02.5c1f77ab", "state": "no_longer_current",
             "state_since": "2027-01-11", "page_url": "https://www.example.org/guidance/page",
             "...": "..."},
 "state_change": {"before": null, "after": "no_longer_current"}}
```

A mark taken back gives one with `after: null`. A document that has the mark when it is first
read has only its `added` event, which carries the state. A change of only the class, a kind,
an extent, a source date or a provision's `not_in_force` gives no event.

**A deleted article** (`eu_cellar`, [§5](sources/eu-cellar.md#5-from-a-formex-or-xhtml-file-to-a-document))
keeps its path and number, and its text says which act deleted it. So its event is `modified`, with:

- `deleted_by`: the act's number in the source, such as the CELEX number `32025D1096`; null
  when the source does not name the act. The
  provision itself has it too, in every version from then on (§7.2).
- `deleted_since`: the start of the first version with the deletion. It is null when that cannot
  be told: we do not have the version just before it, one between the two is known to be missing or
  was withdrawn, or the one before was not read for deletions. It is worked out for each request, so it can
  appear later.

### 7.7 Publications: `GET /v1/publications?date=`

The versions an official gazette published on `date` (`published_on`), such as one
day's Staatsblad, Staatscourant and parliamentary papers (`nl_op`), by version id,
paged (up to 1,000, default 100). Filters: `source`, `jurisdiction`, `class`, `type`,
`lang`. Each item is `{"work": {...}, "version": {...}, "unapplied_effects": [...],
"unapplied_effects_total": 0, "missing_versions": [...]}`, where
`version` is the published one. Consolidations (`nl_bwb`) have no publication date, so
they never appear here.

### 7.8 Search: `GET /v1/search?q=`

Full-text search of the provisions valid on `as_of` (default: today in each work's
jurisdiction), one hit per provision, best first. Filters: `lang`, `jurisdiction`,
`source`, `class`, `type`, `work`, and of the provision itself `kind` and `extent`, where a
provision's own extent goes before its version's; `limit` 1 to 100, default 20.

- **The query** is web-search syntax (Postgres `websearch_to_tsquery`): words are
  ANDed, `"quoted words"` are a phrase, `or` between words, `-word` excludes.
- **A query needs a word to find.** In a language, a query has no word to find when it
  holds only excluded words (`-huur`, or `huur or -pacht`), only words too common to be
  indexed (Dutch `de`, English `the`), or no words at all. Such a query would match
  nearly every row and cannot use the index, so before searching, the endpoint asks
  Postgres (`querytree`, which answers `T` or nothing for such a query) in each
  configuration it would test, and tests only those in which the query has a word to
  find: `de -huur` searches no Dutch row, because Dutch drops `de`. When no
  configuration is left (with `lang`, only that language's), the request is
  `422 invalid-request` naming `q`, and the detail says to add a word to find.
- **Each row is stemmed in its own language** (F21): a Dutch provision matches the query
  as Dutch stems it, so "huurovereenkomsten" finds "huurovereenkomst". Every
  `provision_version` row stores its text-search configuration
  ([data model §8](data-model.md#8-search)). A query that takes the configuration from
  the row (`text_search @@ websearch_to_tsquery(search_config, :q)`) gives the same
  matches but cannot use the GIN index: the query changes from row to row, so Postgres
  scans every row. The endpoint instead builds one test per configuration,
  `search_config = 'dutch' AND text_search @@ websearch_to_tsquery('dutch', :q)`, joined
  with OR (only the language's own with `lang`). Each test has a constant query, so
  each can scan the GIN index and Postgres ORs the results (`BitmapOr`). What the tests
  found on about 1,000 real provisions, analysed: with sequential scans discouraged, the
  condition is a `BitmapOr` of 16 GIN index scans (one with `lang`), while the per-row
  form still reads and filters every row (a pin test keeps that finding). At that size
  reading the table is cheaper than 16 index scans, so the planner does; the index
  pays once the table holds a few sources. The configurations are those of
  `lawc.db.search`; changing one there needs the stored rows recomputed.
- **Ranking:** `ts_rank_cd`, normalised by length, with headings weighted above text.
- **Snippets:** `ts_headline` is expensive (it re-parses the text), so it runs only on
  the page's hits, in a second query. A snippet is up to 35 words around the matches
  (the whole text when it is short), on one line. `snippet` is plain text;
  `snippet_html` is the same text escaped, with the matched words in `<mark>`, the only
  markup. (`ts_headline` drops what looks like a tag; the escaping covers the rest.)
- **Paging:** the cursor holds an offset into the ranked hits, so if a run publishes
  between two pages, a hit can move across the page boundary.
- **Search serves the first 1,000 hits** of a query (`SEARCH_MAX_HITS`): to answer a
  page, Postgres sorts every hit up to it and skips the ones before it, so the deeper
  the page, the more it sorts. The page that reaches the 1,000th hit ends there; when
  more hits follow, it still has `has_more` and a `next_cursor`, and that cursor
  answers `422 invalid-request` saying to narrow the query (more words, a phrase, or a
  filter), so a client never mistakes the 1,000th hit for the last one.
- **A slow search** answers `503 query-timeout` like any read past its time limit
  (section 7.2). A query that matches a large share of the law can reach the limit
  every time, so its detail adds how to narrow it.

Each hit: `work`, `version`, `provision` (`path`, `number`, `heading`, `kind`, `extent`,
`state`: a hit in a provision that is not in force says so), `as_of`,
`snippet`, `snippet_html`, `rank`, `url` (the provision's endpoint, as of the same
date), `unapplied_effects`, `unapplied_effects_total` and `missing_versions`.

Languages without a Postgres stemmer (nine EU languages) match words only exactly
(F21). M1's full-text languages (nl, en, de, fr) all have one.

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

### 8.1 The guides at `/guides`

The API guides are a static site built by Zensical from `docs-site/`
([ADR-0016](adr/0016-guides-site.md)): getting started, keys and quotas, versions and
`as_of`, changes and cursors, webhooks, provenance, and one coverage page per source.

- **Build:** `uv run python docs-site/build.py` writes the site to
  `src/lawc/api/guides/` (git-ignored). It generates each source's coverage page from
  its `source.toml`, puts the updates page's figures and portals chart on the coverage page
  ([landing page §7](landing-page.md#7-the-updates-page)), runs `zensical build --strict`, and fails (exit 1) if a registered
  source lacks its page, licence or attribution, or a page loads a file from another
  host. It moves every inline script the theme writes into a file under
  `assets/javascripts/inline/`, named by its SHA-256, and fails on an inline script it
  cannot move, an `on*=` attribute or a `javascript:` URL. The image builds the site in
  its `site` stage and ships it in the package.
- **Serving:** `app.py` mounts the folder at `/guides` (`/guides` redirects to
  `/guides/`). Every file gets a Content-Security-Policy that allows only this origin,
  so no inline script runs (`script-src 'self'`; styles may be inline), plus `nosniff` and
  `Cache-Control: no-cache`. A missing page is a `404 not-found` problem.
- **Addresses:** a page is at `/guides/<page>/`, such as `/guides/provenance/`; without the
  last slash it redirects there (307). The `.html` addresses used before 2027-01-01
  redirect too (301), so old links keep working. Each redirect names no host or scheme and
  keeps the query.
- **Look:** the theme's own, with system fonts. `docs-site/docs/assets/guides.css` holds our
  one change to it: a darker blue for the current page in the menu, as the theme's is too
  light to read (3.75:1, now 6.06:1). A test measures it in the built styles.
- **Without a build** (a fresh checkout), the API still starts, and every `/guides`
  path answers `404 not-found` with a detail that says how to build the guides.
- **Tests:** `tests/api/test_api_guides.py` builds the real site and checks the
  coverage pages, the absence of external requests, the mount, and the webhooks
  sample (`docs-site/examples/verify_webhook.py`) against the spec's worked example.
  `.github/workflows/docs-site.yml` also checks every link and anchor of the built site.

## 9. Keys from the command line

During the invite-only beta, keys come two ways: the operator issues them with `lawc
keys` (against the database in `LAWC_DATABASE_URL`), or creates an account for the
subscriber (`lawc accounts create`, [web app §2](web-app.md)), who then creates keys at
`/app`. The commands:

| Command | Does |
| --- | --- |
| `lawc keys create --owner EMAIL [--label TEXT] [--quota N]` | creates a key; prints it once on stdout, and what to do with it on stderr |
| `lawc keys list` | every key: prefix, owner, label, quota, created, revoked, last day used |
| `lawc keys revoke PREFIX` | revokes the key with that prefix, at once |
| `lawc keys demo` | seeds the local demo key, once, and prints it; refused (exit 2) unless `LAWC_ENV=local` is set |

`--owner` is a name or an email. A key from `lawc keys create` has no account
(`api_key.account_id` is NULL) and appears in no account's web app; the keys a
subscriber creates at `/app` belong to their account, with its email as owner
([web app](web-app.md)). `lawc accounts demo` seeds the demo key too, and links it to the
demo account.

**The local demo key.** The key
`lawc_demo00000000_LocalDemoKeyNeverAcceptedInProduction000000` belongs to
`demo@example.com` (label `demo`) and has the real key format. It is public on purpose,
like the demo login in `CLAUDE.md`, so it fails closed:

- **It works only where `LAWC_ENV=local` is set explicitly:** in the environment, or in
  `.env` (the local stack's `.env`, copied from `.env.example`, sets it). A missing
  `LAWC_ENV` counts as not local (the setting's default is `production`): a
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
| `lawc_http_requests_total` | `surface`, `answer` (`2xx` to `5xx`) | every request, with a key or not; each counter starts at 0 ([health §7.4](health.md#74-the-machine-the-database-and-the-job-queue)) |
| `lawc_http_request_duration_seconds` | `surface` | the time to the end of each answer |

No metric carries a key or a prefix. Logs name a key by its prefix only; the secret is
never logged, and never reaches the database. A refused key, a 429 and every 500
(with its `request_id`) are logged.

## 11. For later units

- **Any new endpoint:** put its routes in `src/lawc/api/routes/<name>.py` with
  `router = metered_router(tags=[...])` from `lawc.api.metering`. The app includes
  every module in `lawc.api.routes` that defines `router` (or `routers`), in
  module-name order, so `app.py` needs no edit; within a module, declare a fixed path
  before a parameterised one. A test fails if a `/v1` route lacks the key check, or if
  one other than `/v1/usage` is not counted. Response models go in `lawc.api.schemas`.
- **Watches (W15, built):** `routes/watches.py`; their response models are in
  `lawc.webhooks.schemas`, beside the delivery code they describe. A delivery's payload
  is the feed's `ChangeEvent`, built through `lawc.api.routes.changes.events_out`, so a
  delivery and the feed never disagree. [Webhooks](webhooks.md) describes them.
- **W16 (built):** the guides (section 8.1) explain what a client trips over: `as_of`
  means today in the work's jurisdiction, every `*_to` date is exclusive, cursors are
  opaque, the feed's `start=latest`, and the redline fragment (section 7). A new
  endpoint that changes a concept belongs in the guide that explains it.
- **W17 (built):** keys have an optional `account_id` (section 3.1). The
  session-authenticated routes are `lawc.api.routes.account`, mounted at `/app/api` as
  an app of their own, so they are neither `/v1` routes nor in the OpenAPI
  description, and the `/v1` guard test (the first item above) does not see them. The
  demo sign-in is seeded and accepted only when `Settings.demo_credentials_allowed`
  ([web app](web-app.md)).
- **W18:** set `LAWC_API_ACCESS_CONTACT`; `/metrics` is off the public hostname (the
  app port answers 404 there, section 2); the API has no CORS headers and no
  per-minute burst limit, so Traefik's rate limiting is the burst guard.
- **Later, when it gets slow:** `GET /v1/works?q=` matches title substrings with no
  index (`ILIKE` over `expression.title`). A `pg_trgm` GIN index on that column (a
  migration) makes it indexed without changing the API.

## 12. Verification

On 2026-12-21, for the landing pages at `/` and `/how-it-works` only, with
`LAWC_REQUIRE_STACK=1 uv run pytest tests/api/test_api_landing.py tests/api/test_api_docs.py`
(79 passed): both pages in each language, their headers and HEAD, no inline script or
style and nothing from another host, and every `/v1` route needing a key while the public
set (now with `/how-it-works`) needs none.

Verified on 2026-12-17 against Postgres 17 in the local stack (593 passed) with
`LAWC_REQUIRE_STACK=1 uv run pytest tests/api tests/db tests/test_roles.py tests/webhooks`.

The law endpoints (W14) are tested in `tests/api/routes/`, on data published through
the real pipeline from the golden fixtures of `nl_bwb` and `nl_op`, plus small
synthetic toy documents where the fixtures lack a case:

| Criterion | Test |
| --- | --- |
| `as_of` across a validity boundary returns the text valid on each side | `test_works.py::test_as_of_across_a_validity_boundary_returns_the_text_valid_on_each_side` (BWB data; also `test_one_provision_as_of_each_side_of_the_boundary`, `test_as_of_defaults_to_today_in_the_works_jurisdiction`) |
| a withdrawn work answers 410 with a problem body | `test_works.py::test_a_withdrawn_work_is_a_410_problem_on_every_path`, `test_a_taken_down_work_says_so` |
| the change cursor never repeats or skips an event under concurrent inserts | `test_changes.py::test_the_cursor_never_repeats_or_skips_an_event_under_concurrent_publishes` (fails with the serialising trigger dropped), `test_a_page_and_its_next_cursor_come_from_one_snapshot` (fails when the feed's end is read in a later snapshot) |
| a diff of a renumbered article shows `renumbered` | `test_diff.py::test_a_diff_of_a_renumbered_article_shows_renumbered` |
| Dutch "huurovereenkomsten" finds "huurovereenkomst" | `test_search.py::test_a_dutch_search_for_the_plural_matches_the_singular_through_stemming` |

The bounds of sections 7.2, 7.5 and 7.8 (W14's gate review, 2026-12-15), each test seen
failing before its fix:

| Bound | Test |
| --- | --- |
| a large recodified law (2,000 articles, some of 3,000 words, all renumbered) diffs in under 5 s, coarse, while a 10 ms timer on the same event loop is never 0.25 s late, because the diff runs in another thread | `test_diff.py::test_a_large_recodified_law_diffs_in_bounded_time_off_the_event_loop` (before: 8.2 s, the loop stalled for 8.0 s; after: 0.7 s, 19 ms) |
| a provision over 2,000 tokens on a side gets a coarse redline, the rest stay fine; spaces are not tokens | `test_diff.py::test_a_provision_over_the_token_cap_gets_a_coarse_redline_and_spaces_do_not_count`, `test_a_redline_marks_only_the_changed_words` |
| past 50,000 tokens the whole diff is coarse and skips the similarity pass | `test_diff.py::test_a_diff_past_its_token_budget_is_coarse_throughout` |
| the similarity pass stops at 2,500 pairs (51 moved and changed articles are removed and added; the feed says renumbered) | `test_diff.py::test_the_api_stops_pairing_by_similarity_at_its_cap_where_the_feed_does_not` |
| without `lang`, a diff compares a language present on both dates | `test_diff.py::test_without_lang_a_diff_compares_a_language_present_on_both_dates` |
| a query with no word to find is a 422; a language in which it has none is not searched | `test_search.py::test_a_query_with_no_word_to_find_is_refused_and_a_language_without_one_skipped` |
| search serves the first 1,000 hits; the cursor past them is a 422 | `test_search.py::test_search_serves_the_first_hits_and_refuses_a_cursor_past_them` |
| a query past the time limit is `503 query-timeout`, not a 500; the limit holds for the read's transaction only | `test_search.py::test_a_search_past_the_time_limit_is_a_503_problem_not_a_500`, `test_works.py::test_every_read_has_a_statement_timeout_and_a_cancelled_query_is_a_problem` |
| a page of works reads its unapplied effects in one query, the same effects `Repository.unapplied_effects_of` reads | `test_works.py::test_a_page_of_works_reads_its_unapplied_effects_in_one_query` |
| a law with 500 amendments gives all of them, and every other answer the newest three and the number 500; each language has its own; a day still to be fixed is not an unknown day | `test_unapplied_effects.py` |
| an answer names the newer versions we do not have, in its language and by its date only; a list and a search read them in one query | `test_read_missing_versions.py` |

`test_read_openapi.py` checks that every law endpoint has a response model and its
problem responses in the OpenAPI description.

The watch endpoints (W15) are tested in `tests/webhooks/test_watches_api.py`: one key
never sees another's watch (its id answers like one that does not exist), every
rejected field is a 422 naming it and saying what to send, the 26th watch gets a 409,
`http://` is accepted only with `LAWC_ENV=local` set, the local signing key answers 503
on every watch endpoint unless `LAWC_ENV=local` is set explicitly (after the key check:
without a key, 401), a watch shows its breaker (`consecutive_failures`, `paused_until`),
and the OpenAPI description documents each field and problem. Delivery, signing and
its acceptance criteria are in [webhooks §9](webhooks.md#9-verification).

W13's tests cover each of its acceptance criteria: a
missing key's 401 body says how to get a key, a revoked key gets its own 401, a key
over quota gets a 429 with `Retry-After`, `api_usage` counts requests per key per day
(also under concurrency), and `/docs` holds no external host. The migration's
upgrade, downgrade and model agreement are in `tests/db/test_db_migrations.py`.
`tests/api/test_api_demo_key.py` proves the demo key fails closed: without `LAWC_ENV`
it is refused like an unknown key, even with its row; no request creates its row; and
a `.env` copied from `.env.example` lets `lawc keys demo` seed it and the API admit it.

The guides' mount (W16) is tested in `tests/api/test_api_guides.py`, against a site the
test builds (section 8.1).
