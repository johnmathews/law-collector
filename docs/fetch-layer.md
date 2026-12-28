# Fetch layer and raw snapshot store

**Status:** active. **Last updated:** 2026-12-28. **Last verified:** 2026-12-28 ([the fetch tests](../tests/fetch/test_fetcher.py), [the classification tests](../tests/fetch/test_fetch_classify.py)). **Covers:** `src/lawc/fetch/**`, `src/lawc/blobstore/**`. **Supersedes:** none.

> Purpose
>
> How law-collector downloads documents and keeps the original bytes: `lawc.fetch`,
> the only code that makes HTTP requests to a source, and `lawc.blobstore`, the
> write-once store for raw snapshots. Read this before writing a collector. The
> decisions behind them are [ADR-0004](adr/0004-garage-raw-snapshots.md) and
> [ADR-0005](adr/0005-httpx-fetch-layer-official-apis.md).

## 1. In one paragraph

A collector builds one `Fetcher` per run and gives it a `HostPolicy` for every API
host the run may contact. `fetch(url)` paces the request, retries transient failures,
sends conditional headers when it can, and decides what the response means. A success
is stored in the blob store under the SHA-256 of its bytes. The result names its
outcome explicitly, so a WAF challenge can never pass for a missing document or for
content. The Fetcher refuses any host it has no policy for, redirects included.

## 2. Using it

```python
from lawc.blobstore import S3BlobStore
from lawc.config import get_settings
from lawc.fetch import ExpectedDigests, Fetcher, FetchOutcome, HostPolicy, PriorSnapshot

policies = {
    "zoekservice.overheid.nl": HostPolicy(accept="application/xml", rate_per_second=1),
    "repository.officiele-overheidspublicaties.nl": HostPolicy(accept="application/xml"),
}
store = S3BlobStore.from_settings(get_settings())

async with Fetcher(policies, store) as fetcher:
    result = await fetcher.fetch(
        url,
        prior=PriorSnapshot(sha256=last.sha256, etag=last.etag, last_modified=last.last_modified),
        expected=ExpectedDigests(sha512=manifest_sha512, size=manifest_size),
    )
if result.outcome is FetchOutcome.OK:
    parse(result.body)  # result.blob.sha256 and result.blob.key go into raw_snapshot
```

- `prior` makes the request conditional. A `304` comes back as `not_modified`, carrying
  the stored blob, with nothing downloaded. If the prior blob is no longer in the store,
  no validators are sent, so the document is downloaded again.
- `expected` checks the hashes a source declares, such as the SHA-512 in a BWB
  manifest. A mismatch raises `HashMismatchError`, and nothing is stored, unless the
  source declared a size too and that disagrees as well: then the body is kept as
  `unverified` ([§4.1](#41-declared-hashes-and-integrity)).
- Per-request `headers` can change `Accept`, for example for CELLAR content
  negotiation. They cannot change the User-Agent.
- `incomplete_if` names response headers that mark an answer as cut short (CELLAR's
  `X-SQL-State` on a partial SPARQL answer). A success that carries one is an `error`,
  retried as a `5xx` is, under the host's retry policy; a later whole answer is `ok`.
  One fetch is one result, so a cut answer that a retry gets whole counts once, as
  `ok`; cut on every try, it counts once, as `error`, and nothing is stored.

Keep `result.etag` and `result.last_modified` with the snapshot, so the next run can
send them back. `result.headers` holds the final response's headers (names lower-cased)
for a collector to read a header no field carries, such as CELLAR's `x-sql-state`; it is
left out of the result's equality and repr, and nothing stores or logs it.

## 3. Host policy

`HostPolicy` is a pydantic model. W5's `source.toml` maps onto it, one per host.

| Field | Default | Meaning |
| --- | --- | --- |
| `accept` | required | The Accept header. Required because BWB SRU answers `406` without one. |
| `rate_per_second`, `burst` | 1, 1 | A token bucket: the sustained rate, and how many requests may start at once after a quiet spell. |
| `crawl_delay_seconds` | 0 | The minimum gap between two request starts. |
| `max_concurrency` | 2 | The most requests in flight at once. |
| `default_headers` | none | Extra headers. `User-Agent` and `Accept` are refused here. |
| `accept_statuses` | none | Statuses other than 200 that this host's API uses for real content. |
| `max_body_bytes` | 512 MiB | A larger body is an `error`, and is not stored ([§3.2](#32-large-bodies)). |
| `timeouts` | 10 / 60 / 30 / 30 s | Connect, read, write and pool timeouts. |
| `retry` | 3 attempts | Retry policy: 1 s base, 60 s cap, retrying statuses 429, 500, 502, 503 and 504. No long waits ([§3.1](#31-long-waits)). |

Retries use full-jitter exponential backoff: before attempt *n*+1 the Fetcher waits
a random fraction of `min(cap, base × 2^(n−1))`. A `Retry-After` header replaces that
wait. If the server asks for longer than the cap, the Fetcher stops retrying and
reports `throttled`, unless the host has long waits (§3.1). Network errors are retried
too.

Every request carries the same honest User-Agent:
`law-collector/<version> (+https://github.com/johnmathews/law-collector)`.

### 3.1 Long waits

A server that is down can say when to come back: on 2026-12-26 CELLAR answered a page of
discovery with `503` and `Retry-After: 1800`, which ended a backfill after 3.5 hours. Two
settings of a host's `retry` let a run wait that long. Both are 0 (off) by default, and
only eu_cellar sets them.

| Field | eu_cellar | Meaning |
| --- | --- | --- |
| `max_long_wait_seconds` | 3600 | The longest `Retry-After` above the 60 s cap that is waited out. It uses up one of the 3 attempts. |
| `long_wait_budget_seconds` | 10800 | The most one run spends in such waits on this host. |

- **The budget bounds a run.** A failed document does not end a run, so without a budget a
  host that keeps answering 503 would cost two hours a document. A wait that does not fit
  in what is left is not started: the answer is `throttled`, and each later document is
  asked once. Waits of up to 60 s do not use the budget.
- **Only a run waits.** `run_source` builds its Fetcher with `long_waits=True`. The repair
  agent's page tool, `lawc discover`, `lawc count` and `lawc compare` use the same policies
  without it, and get the answer at once.
- **A blocked answer is never waited out**, whatever its status or `Retry-After`.
- **The log says so**, at WARNING: `waiting 1800s, as <host> asks (...); 9000s left of the
  run's 10800s for such waits`.

### 3.2 Large bodies

A body counts against `max_body_bytes` unpacked. The Fetcher keeps large ones out of memory:

- **A stated size over the limit** (`Content-Length`) is refused before the body is read.
- **Any other body is counted while it is read:** the stated size can be missing, wrong, or that
  of a compressed body.
- **Above 32 MiB (`SPOOL_BYTES`)** the body goes to a temporary file in `/tmp`. The file has no
  name, so nothing is left after a refusal, a retry, a cancelled run or a killed process.
- **An accepted body is in memory once,** as whole bytes, because collectors parse bytes. So a
  document of 500 MiB still takes 500 MiB.
- **A full disk** makes that one document an `error`, not retried.
- **A bot check stays `blocked`,** whatever size it states.

Measured on 2026-12-28 in a container of 1 GiB, over real HTTP: a refused 600 MiB answer took 1 MiB
of memory with a stated size and 33 to 35 MiB without one or compressed (513 to 515 MiB before). An
accepted 200 MiB took 201 MiB (401 before), and an accepted 500 MiB no longer kills the process.

## 4. Outcomes

| Outcome | When | Stored? |
| --- | --- | --- |
| `ok` | status 200, or a status listed in `accept_statuses` | yes |
| `not_modified` | 304 to a conditional request | the prior blob is returned |
| `blocked` | a WAF or bot challenge (`x-amzn-waf-action`, `cf-mitigated: challenge`, the "Even geduld" page), whatever its status; or a 403 | no |
| `not_found`, `gone` | 404, 410 | no |
| `throttled` | 429 once the retries are spent, or a retried status (a 503, say) whose Retry-After is not waited out: over the cap, over the longest long wait, or over what is left of the budget | no |
| `no_content` | 204 from a host that does not list `204` in `accept_statuses`; not retried | no |
| `error` | anything else: another status (such as a 406 the host does not declare), a network error, an oversize body, a redirect to a host without a policy, too many redirects | no |

Only `ok` and `not_modified` are successes (`FetchOutcome.is_success`). Three rules come
from the sources' behaviour:

- **A valid-looking body under a non-success status is not success.** The BWB SRU
  `406` carries a valid SRU body. It counts as success only if the host's policy lists
  `406` in `accept_statuses`.
- **Blocked is not gone.** A challenge says nothing about the document. A blocked
  response is never retried. The Fetcher also stops contacting that host for the rest
  of its life (one run), so it never hammers a WAF. W10 turns `blocked` into a back-off
  and an alert. Getting past a challenge is never an option.
- **An empty answer is not an error.** A day without a BWB event file answers 301 to
  the repository root, which answers 204 (plan §10). `no_content` says so: W10's triage
  does not read it as a transient failure, and nothing is retried or stored. The nl_bwb
  collector still recognises the empty day by the redirect to the root (`final_url`).
  Run stats and `fetch_state.last_outcome` record it as `no_content`.

For failures, `result.body` keeps what the server sent, as evidence for an incident
bundle. Only `ok` bodies go into the blob store.

### 4.1 Declared hashes and integrity

Some sources declare a hash for each file: the BWB manifest gives every toestand's
SHA-512 (`hashcode`) and size in bytes. A collector passes them as
`ExpectedDigests(sha256=..., sha512=..., size=...)` (through `DocRef.sha256`, `sha512`
and `size`), and `verify_body` checks an `ok` body against them. The result's
`integrity` (`lawc.fetch.result.Integrity`) says what it found:

| Declared | The body | `integrity` | What happens |
| --- | --- | --- | --- |
| no hash | anything | `none` | stored; nothing to check |
| a hash | matches it | `verified` | stored |
| a hash and a size | matches neither | `unverified` | stored; `result.mismatch` holds the declared and served hash and size |
| a hash and a size | the same size, another hash | (raises) | `HashMismatchError`; nothing is stored |
| a hash, no size | another hash | (raises) | `HashMismatchError`; nothing is stored (as before W34) |

**Why both must disagree.** A body of the declared length whose hash differs looks
like corruption, in transit or at the source, and is refused. A body whose length *and*
hash both differ is a different file: the source changed the file and not its record.
The BWB did so for many toestanden it re-rendered, most in October 2017: a sample of 50
refused files all had a different size (served/declared 0.36 to 20.5, median 6), none
the same size with another hash, and each served the same bytes on every request
([nl_bwb §4.1](sources/nl-bwb.md#41-stale-manifest-entries)). The bytes are what the
source serves now; refusing them would leave those versions out for good.

**A 304 is checked too.** After `not_modified`, `SourceHttp.get` loads the stored bytes
and applies the same rule to them, so a file kept as `unverified` stays `unverified` on
every later run, until the source corrects its record (then it is `verified`).

**What records it.** The raw snapshot (`RawSnapshot.integrity`, `mismatch` and
`source_last_modified`); the run, which counts it in `run.stats["unverified"]` and
`lawc_fetch_unverified_total` and never as a failure ([health §2](health.md#2-signals));
the staged document and, once published, `expression.source_metadata["integrity"]`
([data model §5](data-model.md#5-provenance)); and the API's `provenance.integrity`
([API §6](api.md#6-provenance)). A run whose share of unverified documents is over its
limit is held for review ([health §3](health.md#3-checks-and-the-order-of-the-rules)).

## 5. Raw snapshot store

`lawc.blobstore` keeps each file under `sha256/ab/cd/<hash>`, where `ab` and `cd` are
the first four hex digits of the hash. Code depends on the `BlobStore` protocol, which
has four operations: `put`, `head`, `get` and `key_for`.

- **`S3BlobStore`** talks to Garage locally, and to any S3 API in a cloud, configured
  by the `LAWC_S3_*` settings. It uses boto3, running each call in a worker thread.
- **`put`** checks first with a `HEAD`, and skips the write when the key exists. So
  storing the same bytes twice writes one object.
- **The PUT also sends `If-None-Match: *`.** AWS S3 then refuses a second writer
  outright. Garage v2.6.0 ignores the header (checked on 2026-12-14), so two writers
  racing on Garage can both write. Both write identical bytes to the same key, because
  the key is the hash of the bytes.
- **`get` re-hashes the bytes,** and raises `BlobIntegrityError` if they no longer
  match their key.
- **Nothing in the package overwrites or deletes** an object.
- **`InMemoryBlobStore`** is the fake for tests. It follows the same rules, and counts
  the writes it makes.

## 6. Metrics

| Metric | Labels | Counts |
| --- | --- | --- |
| `lawc_fetch_requests_total` | `host`, `status_class` | every HTTP exchange, retries included. `status_class` is `2xx` to `5xx`, or `network` when no response came. |
| `lawc_fetch_request_duration_seconds` | `host`, `status_class` | latency of those exchanges (histogram) |
| `lawc_fetch_results_total` | `host`, `outcome` | one per `fetch`, by outcome |
| `lawc_fetch_unverified_total` | `source` | documents a run kept as `unverified` ([§4.1](#41-declared-hashes-and-integrity)); set by the run (`lawc.runs.service`), which knows the source |

Hosts come only from configured policies, so the number of label values stays small.

## 7. Testing collectors

No test may reach a real source. Tests build a Fetcher with three stand-ins:

- `transport=httpx2.MockTransport(handler)`, where the handler scripts each response
- `clock=ManualClock()`, a clock that moves only when something sleeps on it, so
  rate limits and backoff are exact and take no time
- an `InMemoryBlobStore`

`tests/fetch/test_fetcher.py` shows the pattern. The Garage tests in
`tests/blobstore/` follow the stack convention: they connect at the settings
defaults, skip when Garage is down, and fail instead when `LAWC_REQUIRE_STACK=1`. Each
test writes under its own `w4-tests/<uuid>/` prefix and deletes only what it wrote.

## 8. Libraries

- **httpx2** is the HTTP client. It is the Pydantic-maintained continuation of httpx,
  with the same API under the import name `httpx2`. Starlette's test client already
  requires it. Upstream httpx has had one minor release since December 2024 (0.29.0, November 2026).
  respx cannot mock httpx2 yet, so tests use httpx2's built-in `MockTransport`.
  [ADR-0014](adr/0014-httpx2-http-client.md) records the choice.
- **boto3** is the S3 client, called through `asyncio.to_thread`. It has the widest
  S3 compatibility, it is released weekly, and the `types-boto3` stubs give mypy full
  types. aiobotocore pins botocore tightly and brings aiohttp as a second HTTP stack.
