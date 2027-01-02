# Fetch layer and raw snapshot store

**Status:** active. **Last updated:** 2027-01-02. **Last verified:** 2027-01-02 ([§3.5](../tests/fetch/test_fetch_silence.py), [POST](../tests/fetch/test_fetch_post.py), [keys](../tests/fetch/test_fetch_keys.py), [the shared pace](../tests/runs/test_shared_pace.py)); 2026-12-31 ([the fetch tests](../tests/fetch/test_fetcher.py), [classification](../tests/fetch/test_fetch_classify.py), [two processes](../tests/runs/test_two_processes.py)). **Covers:** `src/lawc/fetch/**`, `src/lawc/blobstore/**`. **Supersedes:** none.

> Purpose
>
> How law-collector downloads documents and keeps the original bytes: `lawc.fetch`,
> the only code that makes HTTP requests to a source, and `lawc.blobstore`, the
> write-once store for raw snapshots. Read this before writing a collector. The
> decisions behind them are [ADR-0004](adr/0004-garage-raw-snapshots.md),
> [ADR-0005](adr/0005-httpx-fetch-layer-official-apis.md) and
> [ADR-0020](adr/0020-shared-pace-per-portal.md).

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
  negotiation. They cannot set the User-Agent or `Authorization` ([§2.2](#22-a-key-for-a-portal)).
  An address with a user name or a password in it is refused too.
- `incomplete_if` names response headers that mark an answer as cut short (CELLAR's
  `X-SQL-State` on a partial SPARQL answer). A success that carries one is an `error`,
  retried as a `5xx` is, under the host's retry policy; a later whole answer is `ok`.
  One fetch is one result, so a cut answer that a retry gets whole counts once, as
  `ok`; cut on every try, it counts once, as `error`, and nothing is stored.

Keep `result.etag` and `result.last_modified` with the snapshot, so the next run can
send them back. `result.headers` holds the final response's headers (names lower-cased)
for a collector to read a header no field carries, such as CELLAR's `x-sql-state`; it is
left out of the result's equality and repr, and nothing stores or logs it.

### 2.1 A POST that only reads

Some portals answer a question only to a POST with a JSON body. `Fetcher.post_json(url, body)` sends
one, and a collector uses `self.http.post_json(url, body)`:

```python
fetched = await self.http.post_json(ref.url, {"chapterId": ref.native_id})
return fetched.snapshot(ref)  # a RawSnapshot, or FetchFailedError
```

Pace, retries, outcomes, the size limit, metrics and storage are those of a GET. What differs:

- **It is for questions only.** A POST is sent again after a server error or a broken connection, so
  the portal can get it twice. That is safe only when it changes nothing there.
- **No redirect is followed.** It is an `error`, and the reason gives the address that the portal named.
- **It is never conditional.** No validators are sent, so each answer is downloaded whole.
- **Its stored state has a key of its own.** `fetch_state.url` holds the address for a GET. For a POST it
  holds `POST <address> sha256:<hash>`, with the hash of the body as it is sent: JSON with sorted keys
  and no spaces. So two bodies at one address have two states, and the order of the keys does not
  matter, nor whether a key is the number 1 or the text "1", which JSON sends alike.
  `lawc.fetch.request_key(url, body)` makes the key, and `FetchResult.request_key` carries it.
  That form is no address, so code that takes it for one fails at once.
- **The key does not know the form that a GET asked for.** Two requests to one address with different `Accept` or
  `Accept-Language` share one state. `SourceHttp.get` therefore sends no validators with a request for another form than
  the host's own. A source that publishes and asks for both has to ask for the usual form with `conditional=False` too:
  otherwise "not changed" can be said of the other one. Daily copies have a key of their own
  ([collectors §6.6](collectors.md#66-keeping-daily-copies-without-publishing-collect_only)).
- **A re-parse finds the stored answer by that key**
  ([collectors §6.1](collectors.md#61-re-parsing-a-runs-failures-lawc-reparse)). A document's own recorded file
  answers the POST to its address. A `fetch` that sends two different ones there fails: nobody can tell which
  of the two the file answers. It looks for an address in the form in which it is sent, so a list or a second file whose
  address the collector writes otherwise (with a space, say) is not found.

### 2.2 A key for a portal

A portal can ask for a key: `Authorization: Bearer <key>`. `source.toml` names the setting that holds it,
never the key: `bearer_setting = "uk_fca_handbook_api_key"` under the host. Only the names in
`lawc.config.PORTAL_KEYS` are accepted, so that no source can send the password of another system. A wrong
name is refused when the file is loaded. `PORTAL_KEYS` also lists the hosts that may get each key. Any other host
stops the run before its first request, so a change in `source.toml` alone never sends a key somewhere else.
`lawc.fetch.keys` reads the key:

- **Spaces and line ends around the key are removed.** A key that is missing, shorter than 8 signs, or has a
  sign that no bearer key can have (RFC 6750: letters, digits and `-._~+/=`) gives a `PortalKeyError` when
  the Fetcher is built. So the run fails before any request. Its reason names the setting and never shows a
  part of the key. Other sources, the worker and the API go on.
- **The key goes to its own host only,** over `https` only (plain `http` is for a test on this machine), and never
  after a redirect, also not back at the same host. The setting is the only way: `Authorization` is refused in
  `headers` and in `default_headers`.
- **A `401` to a request with the key** gives the reason `the key has expired or is refused`, and the host closes
  as after any 401 ([what to do](operations.md#23-a-portals-key)).
- **A portal that sends the key back,** for example in an error page, gets it no further. In the answer's headers, its
  body and every reason, `[key hidden]` stands in its place. An answer that would be stored is an `error`
  instead, a redirect to an address with the key in it is not followed, and a cookie with the key in it is
  dropped. The key is recognised as it was sent, percent-encoded and as JSON may escape it, in UTF-8 and
  UTF-16. A part of it, or another encoding, is not.
- **The log never shows it.** httpcore2 writes every header of an answer at DEBUG, so the log's formatter also puts
  `[key hidden]` in place of each key that this process has read (`lawc.logging.hide_in_logs`).
- **Its end is known beforehand when it is a JWT.** Only `exp` is read, without a check of the signature. The
  worker exports it ([§6](#6-metrics)), and an alert fires from 14 days before it
  ([health §8](health.md#8-grafana-dashboard-and-alert-rules)).
- **The repair agent has no key,** and its `fetch_page` refuses a host that needs one.

### 2.3 Who we say we are

Every request to a portal has the same honest User-Agent, with an address where a person answers:
`Constanto/<version> (+https://constanto.eu; <contact>)`. `<contact>` is `LAWC_FETCH_CONTACT`, an e-mail
or web address. Without it, or with a value that is not safe in a header (then the log has a warning), it is
the project's page, `https://github.com/johnmathews/law-collector`.

## 3. Host policy and pace

`HostPolicy` is a pydantic model. W5's `source.toml` maps onto it, one per host.

| Field | Default | Meaning |
| --- | --- | --- |
| `accept` | required | The Accept header. Required because BWB SRU answers `406` without one. |
| `rate_per_second`, `crawl_delay_seconds` | 1, 0 | The start rate: the slower of the two, in whole requests per minute, at least 1. |
| `ceiling_per_minute` | the start rate | The highest rate the owner can set ([§3.1](#31-one-pace-per-host)). |
| `max_concurrency` | 2 | The most requests in flight at once, per process. |
| `burst` | 1 | How many requests may start at once after a quiet spell. Counts only for a pace in memory. |
| `default_headers` | none | Extra headers. `User-Agent`, `Accept` and `Authorization` are refused here. |
| `bearer_setting` | none | The setting that holds the host's key ([§2.2](#22-a-key-for-a-portal)). |
| `only_paths` | all | The only paths that may be asked, for a host whose `robots.txt` forbids others. One that ends in `/` stands for all below it. An address outside them raises `ValueError`, a redirect to one is an `error`, and nothing is sent. An address with a part `.` or `..` is refused too, however it is encoded. |
| `accept_statuses` | none | Statuses other than 200 that this host's API uses for real content. |
| `max_body_bytes` | 512 MiB | A larger body is an `error`, and is not stored ([§3.4](#34-large-bodies)). |
| `timeouts` | 10 / 60 / 30 / 30 s | Connect, read, write and pool timeouts. |
| `retry` | 3 attempts | Retry policy: 1 s base, 60 s cap, retrying statuses 429, 500, 502, 503 and 504. |

Retries use full-jitter exponential backoff: before attempt *n*+1 the Fetcher waits
a random fraction of `min(cap, base × 2^(n−1))`. A `Retry-After` header replaces that
wait ([§3.3](#33-pauses)). Network errors are retried too.

### 3.1 One pace per host

Every process that asks a host shares one pace ([ADR-0020](adr/0020-shared-pace-per-portal.md)):
scheduled runs, backfill containers, `lawc discover`, `count` and `compare`, and the repair agent.
The Fetcher asks a `Pace` before each request and tells it each answer.

- **The state is one row of `fetch_host`.** One `UPDATE` takes the host's turn when the host is
  open, no pause runs, and the gap since the last request of any process is over
  (`lawc.fetch.shared.SharedPace`). Postgres's clock decides, and requests are evenly spaced.
- **A turn that arrives late is not used.** When the answer or the commit takes longer than the gap,
  the next process may have its turn already, so the first one asks for a new turn. After three late
  turns in a row it goes on until one is in time: then every commit is slow, and each turn holds the
  row until its commit.
- **A change counts at the next request.** A process that waits looks again every 5 seconds, so a
  new rate, a pause or a closed host reaches it within that time.
- **The rate in force:** the rate the owner set, or the start rate when none is set. A value below 1
  or above the ceiling counts as the start rate, with a warning in the log.
- **No database, no request.** The turn tries again for 10 minutes, with growing waits. Then it
  raises `PaceUnavailableError`, and the run stops. Only the pace waits like this: when Postgres goes
  away during another query of a run, such as one that stores a document, the run fails at once.
- **A run checks its run lock before each request and each document it stores,** because Postgres
  drops the lock with its connection, and the run outlives that
  ([collectors §7](collectors.md#7-scheduling-locking-and-the-job-queue)).
- **`MemoryPace`** knows one process only. Tests with their own clock use it, and a re-parse, which
  sends no request. Outside production, `lawc discover` and `lawc count` fall back to it with a
  warning when they reach no database. Wrong settings stop them.

[Operations](operations.md#21-a-portals-request-rate) has the commands.

### 3.2 What slows a host down or closes it

`lawc.fetch.rules` holds these rules, and `SharedPace` applies them after each answer.

| Sign | What happens | How it ends |
| --- | --- | --- |
| a bot check, a login page, or a 401, 402 or 403 | the host closes for every process, and an alert goes out | `lawc rates open` |
| 429 | the rate goes back, and every process pauses as long as the host asks, if it names a time | by itself |
| a server error with a `Retry-After`, such as a 502, 503 or 504 | every process pauses as long as the host asks, and the rate stays | by itself |
| at least 3 other server errors or requests without an answer, and at least 1 in 5 requests, in this five-minute slot and the one before | the rate goes back | by itself |

- **"Goes back" in a trial:** to the last rate that held. The trial ends.
- **"Goes back" outside a trial,** until an hour has passed without a sign. More signs start the hour again.
  - **After a 429:** by 20%. A rate of 60 goes to 48. A further one in that hour takes 20%
    off again: 38, then 30. It never goes below half. The owner chose this on 2027-01-01, for every portal.
  - **After server errors or no answers:** to half at once.
- **After a change, signs count again after 10 minutes,** so one problem counts once. Two always count: a refusal, and
  server errors while the host is slow but above half. Those take it to half at once.
- **A server error with a `Retry-After` is only waited for.** It lowers no rate, ends no trial and is none of the 3 server
  errors. The owner chose this on 2027-01-02: in the FCA's first copy such answers took the rate from 60 to 30, while
  the FCA's server was slow by itself. The record keeps the pause and the answer. A `Retry-After` of 0, or a date that
  has passed, asks for no pause, so that answer is a server error like any other.
- **HTTP 300, 204, 404 and 410 are no signs.** They say something about a document.
- **A redirect that is followed is no problem,** and not in `fetch_issue`. One that is not followed is
  there, with the reason: a portal may send its visitors to a check on another host.
- **The repair agent chooses addresses itself,** and a page it reads can influence that. So a 401, a 402,
  a 403 or a login page ends its session only, and its server errors are recorded but are no sign. A bot check, a 429 and a
  `Retry-After` count for everyone.
- **A trial holds** after 288 slots of five minutes, which is 24 hours of collecting, each with at
  least 75% of the possible requests. Quiet hours do not count.

**A refusal is never lost to something else:**

- It counts from its status and headers. Its body is evidence only: it gets 5 seconds, and may break off.
- It is written to the log first, and then stored. The first try uses an open connection. When that
  takes more than a second, new connections are tried beside it: after a network fault the open ones
  can be dead without a sign, and at Postgres's connection limit only the open ones work. For as
  long as the database is away, both ways try again each second.
- **Once Postgres is back,** a run or command that noticed the outage sends nothing for 25 seconds. The
  refusal is stored first: a last try can hang for up to 20 seconds, and the next follows a second later.
  After an error that Postgres itself answered with, such as a full disk, it is 3 seconds: no try hangs
  then. A try that got no answer in 10 seconds counts as an outage, also when it only waited for a lock.
- **What remains:** until the refusal is stored, a run that did not notice the outage, such as one
  that just started, can send requests. That is about a second after a restart of Postgres. When a
  network fault cut the last try off in its query, it was 16 seconds, or 32 requests at 120 a minute
  (measured), and it can be 21.
- Postgres can also hold the rows of a try whose answer was lost. The refusal then waits for them,
  and that can take longer than 25 seconds.
- **A process that is stopped meanwhile** tries for 10 more seconds: the worker, `lawc run`,
  `lawc backfill` and `lawc compare`. If that fails, the log names the command that closes the host by
  hand. It does so too when Postgres refuses the record itself, for instance while it takes no writes: that
  is not tried again. The line can be a false alarm when the process is stopped a second time in the moment
  of the commit: `lawc rates` shows whether the host is closed.
- **A second SIGTERM** ends `lawc run`, `backfill` and `compare` at once on a host. As the first process of a
  container they do not notice it. Docker kills a container 10 seconds after `docker stop`, so give it a
  minute (`-t 60`).

A closed host raises `HostClosedError` before any request. A run then stops at once
([collectors §6](collectors.md#6-runs)). A request already on its way cannot be called back.

**The record.** `fetch_slot` counts the answers per host, five minutes and rate. `fetch_issue` keeps
each answer that was a problem, and `fetch_host_event` each change with who and why. Migration
`0009` added what was known before, each entry with its origin
([data model §7](data-model.md#7-tables)).

### 3.3 Pauses

A server that is down can say when to come back: on 2026-12-26 CELLAR answered a page of
discovery with `503` and `Retry-After: 1800`, which ended a backfill after 3.5 hours. Now a
`Retry-After` pauses the whole host, and each caller has its own patience:

| Caller | Longest pause | All pauses over 60 s together, per host |
| --- | --- | --- |
| a run (`RUN_PATIENCE`) | 1 hour | 3 hours |
| `lawc discover`, `count`, `compare` and the repair agent (`SHORT_PATIENCE`) | 60 seconds | none |

- **Within its patience a caller waits,** and the wait uses up one of the 3 attempts. The log says so
  once, at WARNING: `waiting 1800s, as <host> asks (...); 9000s left of 10800s for such waits`.
- **Past it, the answer is `throttled`,** and the next request raises `PauseTooLongError`, so a run
  stops instead of failing every later document.
- **Pauses of up to 60 s do not use the total.**
- **A `Retry-After` counts for at most 7 days.** One that is no number and no date is ignored.
- **A pause or a 429 needs only the answer's headers.** The connection can break in the body, or the run
  can be stopped there: the other processes still hear of it. They hear of it when the answer ends, breaks
  off or is given up, so a body that stalls holds it up for as long as the read timeout. A stopped run
  has 10 seconds to record it: it tries each second, but one try that hangs can take them all. When it
  fails, the log says so.
- **An answer that broke off is never a good one,** also with a status that the host declares in
  `accept_statuses`. It is an `error`, and tried again.
- **Only the owner ends a pause early,** with `lawc rates resume` and a reason. A caller that waits goes
  on within 5 seconds, but the whole pause stays counted in its total. No run, job or repair agent
  can end one. When the host asks for a longer pause while the command runs, nothing changes and the
  command says so. The record keeps when the pause would have ended, and the host's reason.
- **A refusal is never waited out**, whatever its status or `Retry-After`.

### 3.4 Large bodies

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

### 3.5 A host that stays silent

A portal can accept each connection and never answer. Every document then takes minutes of timeouts, and the
worker makes one run at a time, so all other sources wait. So a run gives a host up (`lawc.fetch.silence`):

- **What counts:** a request that ended, after its retries, in a timeout, a broken connection or a 5xx. Any other
  answer sets the count back to 0, also a 404, a 400 or a 429: the host is there. A refusal closes the host as always.
  Two answers are special:
  - **A `Retry-After` of more than 60 seconds** is no silence: the host says when it will be back. A run waits up to 3
    hours for that in all ([§3.3](#33-pauses)). Shorter waits are part of the time below.
  - **A redirect that is followed on the same host** counts as neither. The EU's portal gives one for each document,
    at once, also when no document follows. One to another host shows that the first is there.
- **The limit (`RUN_SILENCE`):** at least 5 such requests in a row, which together took at least 30 minutes,
  with their retries and waits.
- **Then an address that answered before is asked once more,** in one try, at the host's pace, as it was asked the
  first time. Any answer shows that the portal is there: the run goes on, and the whole limit counts again. Without
  one, `NoAnswerError` is raised in place of the next request, and the run stops ([collectors §6](collectors.md#6-runs)).
  - **Why:** a copying run that goes on from another ([collectors §6.6](collectors.md#66-keeping-daily-copies-without-publishing-collect_only))
    asks only what has no answer yet, so broken documents that were scattered follow each other.
  - **Which address:** the one with the smallest answer in this run, often a list.
  - **At most twice in a row.** The third time that the limit is reached, the run stops without that question. So a
    portal that answers its list and none of its documents ends the run after 1.5 to 2 hours. Any other answer of the
    host starts both counts again.
  - **In a copying run it is a document,** when one came: the smallest file that this run got or took over from an
    earlier one. As long as that address still gives its file, the others can come too, so the run stops at the
    twelfth time, after 6 to 7 hours without any other answer. What such a run does not ask today is lost for good, so
    it has to reach the good documents behind a row of broken ones.
    When only a list ever answered, or a 404, the third time ends the run.
  - **Its answer goes nowhere:** it is not stored, and is in no count of the run and no row of a copy. The pace and the
    record of the host (§3.2) know it as any other request. A refusal ends the run as `blocked`.
- **Why both a number and a time:** a broken document gets its 5xx at once and costs about 10 seconds with its
  retries, 20 at most, so half an hour holds at least 90 of them in a row (181 in a trial at the EU's settings). One
  that times out costs up to 6 minutes, and a few of those say nothing either. A dead portal reaches both after 30 to
  40 minutes, at the settings of every source, also when it sends a `Retry-After` of up to 60 seconds.
- **Each host has its own count,** the one that gave the last answer after a redirect. Requests side by side
  share it, and time that two of them waited together counts once.
- **Known limits:**
  - **A copying run** stops when its first 30 or so slow documents are all broken, before any document came. Its next
    try asks the same ones first and can stop at the same place.
  - **Good documents behind a row of more than about 6 hours of broken ones** are never asked, wherever the row stands:
    each try stops in it. At the FCA that would be 108 broken chapters next to each other.
  - **The extra question gets one try.** At a portal that answers only some of the time, a run can therefore end early more often.
  - **While one document still answers,** a copying run goes on for 6 to 7 hours, also when a cache gives that one and
    all others are dead. The other sources wait that long.
  - **A portal that sends a few bytes at a time** never reaches the read timeout, so it is not seen.
  - **A portal that dies near the end of a daily run** costs that day's publishing until a later try succeeds.
    Without the limit the run would have ended with those documents missing.
- **Only a run has this limit, and a backfill has none.** A backfill can have days behind it, and an outage of 35
  minutes would end it. So one that is given to the worker (`--defer`) still holds up the other sources while its portal
  is silent. `lawc discover`, `count` and `compare` have a person who can stop them. The repair
  agent chooses addresses itself, so a few that give a 5xx say nothing about the portal, and its number of
  requests is limited anyway. A re-parse asks no portal.

## 4. Outcomes

| Outcome | When | Stored? |
| --- | --- | --- |
| `ok` | status 200, or a status listed in `accept_statuses` | yes |
| `not_modified` | 304 to a conditional request | the prior blob is returned |
| `blocked` | a WAF or bot challenge (`x-amzn-waf-action`, `cf-mitigated: challenge`, the "Even geduld" page), whatever its status; a 401, 402 or 403; or a login page ([§4.2](#42-a-web-page-in-place-of-a-document)) | no |
| `not_found`, `gone` | 404, 410 | no |
| `throttled` | 429 once the retries are spent, or a retried status (a 503, say) whose `Retry-After` is longer than the caller waits ([§3.3](#33-pauses)) | no |
| `no_content` | 204 from a host that does not list `204` in `accept_statuses`; not retried | no |
| `error` | anything else: another status (such as a 406 the host does not declare), a network error, an oversize body, a web page in place of a document ([§4.2](#42-a-web-page-in-place-of-a-document)), a redirect to a host without a policy, to another port, to an address with a user name or a password, or to a path outside `only_paths`, any redirect of a POST, too many redirects, an answer that holds our key | no |

Only `ok` and `not_modified` are successes (`FetchOutcome.is_success`). Three rules come
from the sources' behaviour:

- **A valid-looking body under a non-success status is not success.** The BWB SRU
  `406` carries a valid SRU body. It counts as success only if the host's policy lists
  `406` in `accept_statuses`.
- **Blocked is not gone.** A challenge says nothing about the document. A blocked
  response is never retried, and it closes the host for every process until the owner
  opens it ([§3.2](#32-what-slows-a-host-down-or-closes-it)). Getting past a challenge is
  never an option.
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

### 4.2 A web page in place of a document

A portal can answer 200 with a page for people: a login, a request to pay, a notice of maintenance. No
source sends its documents as `text/html`, so such a page is recognised and never stored (W80).

| Answer with a success status | Outcome | Reason |
| --- | --- | --- |
| a web page with a password field | `blocked` | `HTTP 200 with a login page` |
| any other web page | `error` | `HTTP 200 with a web page (title '...') in place of a document` |

- **What a web page is:** a body whose first tag is `<html>` or its DOCTYPE, unless the request's `Accept`
  header names `text/html` or `*/*`. An XML declaration, comments and UTF-16 are read past. The first megabyte
  is searched.
- **A body of type `text/html`** is also a web page when it starts with another element of HTML (`<title>`,
  `<h1>`) or with no tag. With any other root it is XML that the portal names wrongly: 16 of nl_op's stored files
  came so.
- **A password field** is an `<input>` whose first `type` is `password`. The tags are read as a browser reads them,
  so a `>` in a quoted value hides none, and `data-type="password"` or a piece of a script is none. Where a quote, a
  comment or a script never ends, the rest of the page is searched as it is. In a body of type `text/html` a
  password field closes the portal whatever the root is.
- **When the request asked for XHTML,** an XHTML page can be the document. It is a web page only with a
  `<form>` or an `<input>`: of the 5,329 stored by 2026-12-31, none has either. The others go to the
  collector, which looks for a mark of its own source
  ([EU, §5](sources/eu-cellar.md#5-from-a-formex-or-xhtml-file-to-a-document)) and says when a page has none
  (`WebPageError`).
- **A login page closes the portal,** as a 401 does, so a run does not ask for hundreds of them. After a
  mistake the owner opens it by hand: look at the page, then `lawc rates open`.
- **Another web page is a passing error,** whoever recognised it. The run counts it at a failure stage of its
  own (`web_page`), and no repair session starts for it. An alert names the source from the first run
  ([health §8](health.md#8-grafana-dashboard-and-alert-rules)).
- **Not every document is asked for again.** The next run reads what changed in the `overlap_hours` (48)
  before this one, and the EU's runs look back 14 days. An older change, and a document of a backfill, comes
  only when a person collects those days again: `lawc run <key> --since` or `lawc backfill`.
- **The title is the portal's text.** It stands in reasons only, on one line and at most 80 characters, never
  in a label or an alert.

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
- **Nothing in the package deletes** an object, and only a damaged one is written over: one that `get` found to be
  damaged, or whose size in the `HEAD` is not that of the bytes at hand. The bytes written are always those whose
  hash is the key. A file that is damaged at the same size shows only when it is read.
- **A damaged file behind a 304** is downloaded again, without validators (`SourceHttp.get`). So is one that the collector
  calls no good (`usable`, [collectors §6.6](collectors.md#66-keeping-daily-copies-without-publishing-collect_only)).
- **`InMemoryBlobStore`** is the fake for tests. It follows the same rules, and counts
  the writes it makes.

## 6. Metrics

| Metric | Labels | Counts |
| --- | --- | --- |
| `lawc_fetch_requests_total` | `host`, `status_class` | every HTTP exchange, retries included. `status_class` is `2xx` to `5xx`, or `network` when no response came. |
| `lawc_fetch_request_duration_seconds` | `host`, `status_class` | latency of those exchanges (histogram) |
| `lawc_fetch_results_total` | `host`, `outcome` | one per `fetch`, by outcome |
| `lawc_fetch_unverified_total` | `source` | documents a run kept as `unverified` ([§4.1](#41-declared-hashes-and-integrity)); set by the run (`lawc.runs.service`), which knows the source |
| `lawc_fetch_host_closed` | `portal` | 1 while the host is closed, else 0 |
| `lawc_fetch_host_rate` | `portal` | the rate set, in requests a minute. A host that is slowed is asked at less, and the state says so |
| `lawc_fetch_host_reached` | `portal` | requests a minute over the last 24 hours' five-minute slots that had any; 0 without |
| `lawc_fetch_host_ceiling` | `portal` | the highest rate the owner can set |
| `lawc_fetch_host_state` | `portal`, `state` | 1 for one of `normal`, `trial`, `half speed until …` (or `80% speed until …`), `paused until …` and `closed` |
| `lawc_fetch_host_problems` | `portal`, `kind`, `day` | the problems in the record (`fetch_issue`) of each of the last seven days in Amsterdam, today included, each counted once: `server_error`, `no_answer`, `told_to_wait` (a 429), `refused` or `other`; 0 for a day without |
| `lawc_fetch_host_pause_seconds` | `portal`, `until` | what is left of a pause the host asked for; absent without one |
| `lawc_fetch_trial_result` | `portal`, `said` | 1 from six minutes until three hours after a trial held or ended, with the message for the owner; absent while the host is closed |
| `lawc_fetch_portals_read_timestamp_seconds` | `what` | when the worker last read the portals from the tables: `closed`, and `pace` for the others. 0 from the worker's start until its first reading. While a reading fails, they keep their old values |
| `lawc_fetch_key_end_timestamp_seconds` | `portal`, `setting`, `ends` | when the portal's key ends, as the key says; `ends` is the same in words. Set when the worker starts; absent without a key, or for a key that states no end |

The eight before the last come from the tables of the shared pace. The worker reads them every 30 seconds
(`lawc.runs.rates_metrics`), so they also show what a backfill container did. It reads the requests
per day and when each portal was last asked from them too ([health §7.2](health.md#72-metrics-from-other-parts)).

Hosts come only from configured policies, so the number of label values stays small.

## 7. Testing collectors

No test may reach a real source. Tests build a Fetcher with three stand-ins:

- `transport=httpx2.MockTransport(handler)`, where the handler scripts each response
- `clock=ManualClock()`, a clock that moves only when something sleeps on it, so
  rate limits and backoff are exact and take no time (the default pace is then in memory)
- an `InMemoryBlobStore`

`tests/fetch/test_fetcher.py` shows the pattern. `tests/runs/test_shared_pace.py` tests the shared
pace, and `tests/runs/test_two_processes.py` runs two real processes against a server on the test
machine. The Garage tests in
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
