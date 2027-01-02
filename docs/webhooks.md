# Watches and signed webhooks

**Status:** active. **Last updated:** 2027-01-02. **Last verified:** 2027-01-02 ([the webhook tests against Postgres 17](#9-verification), with [the class filter and `state_changed`](../tests/webhooks/test_dispatch.py)); 2027-01-01 ([a source that only keeps copies](../tests/api/test_api_copied_sources.py)). **Covers:** `src/lawc/webhooks/**`, `src/lawc/api/routes/watches.py`, `src/lawc/db/models/webhooks.py`. **Supersedes:** none.

> Purpose
>
> How a client is told that the law it cares about changed: watches (`/v1/watches`),
> how published change events become webhook deliveries, how each request is signed
> (Standard Webhooks, ed25519 `v2a`), retries, how one failing receiver is kept from
> holding up the others, when an endpoint is disabled, the guard against requests to
> internal addresses, and how to verify a delivery. Read it
> before changing delivery, writing the webhooks guide (W16) or deploying the worker
> (W18). Why Standard Webhooks with ed25519:
> [ADR-0008](adr/0008-api-fastapi-scalar-standard-webhooks.md).

## 1. In one paragraph

A **watch** is a client's subscription: a URL plus filters (jurisdiction, source, class,
work type, work ids), owned by the API key that created it. Once a minute the worker's
**dispatcher** reads the change events published since its stored cursor, matches them
to active watches and writes one **delivery** per (watch, event). A **delivery job**
POSTs the event to the watch's URL, signed with law-collector's ed25519 key. A delivery
that fails is retried with jitter for about three days, under the same `webhook-id`
each time. A watch has at most one request in flight, and one whose requests keep
failing is **paused** for a while (a circuit breaker), so a slow or dead receiver never
holds up other watches; a watch whose deliveries keep failing for days is disabled.
Change events exist only
for runs whose verdict is `publishable` ([pipeline §1](pipeline.md#1-stage-judge-publish)),
so a quarantined or held run never reaches a webhook.

## 2. Watches

| Method and path | What it does |
| --- | --- |
| `POST /v1/watches` | creates a watch; answers 201 with the watch, its `endpoint_id` and the `public_key` to verify with |
| `GET /v1/watches` | the caller's watches, oldest first (`{"data": [...]}`) |
| `GET /v1/watches/{id}` | one of the caller's watches |
| `DELETE /v1/watches/{id}` | deletes it at once: 204; its pending deliveries are cancelled |
| `GET /v1/watches/{id}/deliveries` | its deliveries, newest first, each with every attempt (paged) |

Every one needs a key and is counted, like any `/v1` endpoint ([API §4](api.md#4-quotas-usage-and-rate-limit-headers)).
The key is checked first: a request without a valid key gets its 401 even where the
server cannot sign, so only a key holder ever sees `503 webhooks-unavailable`
(section 5).

**A watch belongs to its key.** Another key's watch, or a deleted one, answers
`404 unknown-watch`, exactly as an id that never existed: a key cannot learn that
another key's watch exists. A revoked key's watches stop at once: the dispatcher skips
them, and the next claim of one cancels all its pending deliveries. A key may have 25 watches
(deleted ones do not count); the 26th gets `409 watch-limit-reached`.

The body of `POST /v1/watches`:

```json
{"url": "https://hooks.example.com/law", "description": "rent law",
 "jurisdiction": "NL", "source": null, "class": "legislation", "type": "wet",
 "work_ids": [7, 12]}
```

| Field | Rule |
| --- | --- |
| `url` | required. `https://`, at most 2,048 characters, no user name or password, no `#fragment`. Its host must be a public name or address (section 6), a valid DNS name: labels of 1 to 63 characters, 253 in all. An internationalised name (`müller.de`) is fine. `http://` is accepted only where `LAWC_ENV=local` is set explicitly |
| `description` | optional, at most 200 characters; for the client's own use |
| `jurisdiction`, `source`, `type` | optional, as in the change feed ([API §7.6](api.md#76-the-change-feed-get-v1changes)): a jurisdiction or source law-collector covers, and a work type as the source names it |
| `class` | optional: `legislation`, `regulator_rules`, `guidance` or `publication` ([API §7.2](api.md#72-conventions-of-the-law-endpoints)). The class is worked out from the work and `source.toml` when the dispatcher reads the event, so a document's class can change without an event, and a watch on a class then starts or stops matching it |
| `work_ids` | optional, 1 to 100 work ids (`GET /v1/resolve` finds them); each must be a work law-collector serves |

Filters combine with AND; a watch without filters gets every event. Each rejected
field is a `422 invalid-request` whose `errors` name the field (`body.url`) and whose
`detail` says what to send instead. Bodies over 1 MiB get a 413
([API §5](api.md#5-errors)).

A watch object:

```json
{"id": 3, "url": "https://hooks.example.com/law", "description": "rent law",
 "jurisdiction": "NL", "source": null, "class": "legislation", "type": "wet",
 "work_ids": [7, 12], "status": "active", "disabled_at": null, "disabled_reason": null,
 "consecutive_failures": 0, "paused_until": null,
 "created_at": "2026-12-14T17:00:00Z", "last_delivered_at": null,
 "starts_after": "YzE6NDI",
 "endpoint_id": "ep_7d2kq5ux3mb6wz4hr2ny8tfa3c", "public_key": "whpk_...",
 "signature_scheme": "v2a", "deliveries_url": "/v1/watches/3/deliveries"}
```

- **`starts_after`** is a change-feed cursor: the watch is sent every matching event
  after it. It is where the dispatcher stood when the watch was created, so a watch may
  also receive events published in the minute before. To catch up on older events, page
  `GET /v1/changes` with the same filters up to this cursor.
- **`endpoint_id` and `public_key`** are what a receiver verifies with (section 5).
  The endpoint id is law-collector's, unique to the watch and fixed for its life.
- **`status`** is `active` or `disabled`; `disabled_reason` says why (section 4).
- **`consecutive_failures`** counts the watch's failed requests since its last success;
  **`paused_until`**, when set, is the time before which law-collector sends the watch
  nothing, because its last requests all failed (section 4, "One watch at a time"). The
  attempts in `GET /v1/watches/{id}/deliveries` say what went wrong.

A disabled watch stays disabled. To start again, create a new watch (it gets a new
endpoint id) and read the events you missed from `GET /v1/changes`, starting at the
`cursor` of the last event you received.

## 3. From a published event to a delivery

```mermaid
flowchart LR
  P[publish_run: publishable] --> E[(change_event)]
  E -->|every minute, after its cursor| D[dispatcher]
  D --> R[(webhook_delivery)]
  D -->|one job per idle watch: its oldest due delivery| J[delivery job]
  J -->|signed POST| C[client URL]
  J --> A[(webhook_attempt)]
  J -->|done: the watch's next due delivery| J
```

**The dispatcher** (`lawc.webhooks.dispatch.dispatch`, procrastinate task
`lawc.webhooks.dispatch` on its own queue, `webhook-dispatch`, every minute, with a
`queueing_lock` so at most one waits) works in batches of 500 events, each in one
transaction, up to 20 batches a run (the next run goes on from there):

1. Lock its cursor row (`webhook_dispatch_state`, `FOR UPDATE`), so one dispatcher
   matches at a time. This row lock, not procrastinate's job `lock`, keeps dispatchers
   apart: procrastinate leaves the job of a killed worker `doing` for good, and a job
   lock held by it would stop every later dispatcher, and so every webhook.
2. Read the events after the cursor, in id order. The database makes event ids visible
   in increasing order ([data model §6](data-model.md#6-change-withdrawal-and-quarantine)),
   so an event committed later never has an id at or below one already read: nothing
   is skipped.
3. Match each event to the active, undeleted watches of unrevoked keys whose
   `starts_after` is below it and whose filters it passes. Events the feed no longer
   serves (of a work withdrawn since; F6) are skipped, as the feed skips them; a
   `withdrawn` event is always sent.
4. Write one `webhook_delivery` per match: its `webhook-id`, and the payload, built once
   with the feed's own event object, so a delivery and `GET /v1/changes` never disagree.
   It is due at once, or at the end of its watch's pause (section 4).
   The rows go in statements of at most 1,000, all in the batch's transaction: Postgres
   takes at most 65,535 values in one statement, and a batch of 500 events for many
   watches can make far more (25 catch-all watches and 375 events already do).
5. Move the cursor to the last event read, **in the same transaction**. A crash before
   the commit loses both the deliveries and the move; after it, both stand. A unique key
   on (watch, event) makes a repeat a no-op all the same.

When no watch is active, the cursor jumps to the newest event, so a new watch never
inherits a backlog.

**Creating a watch** reads the cursor with `FOR SHARE`, which waits for a running
dispatcher to commit and keeps the next one waiting until the watch commits. So every
event after `starts_after` is matched against the new watch: none slips past between the
two.

**Then one job per watch.** After the batches, the dispatcher queues a delivery job
(`lawc.webhooks.deliver`, queue `webhooks`, with the queueing lock
`lawc.webhook:<delivery id>`, so at most one waits per delivery) for every watch that has
a pending delivery due and is neither sending nor paused (section 4): one job, for the
watch's oldest due delivery (by id, so in event order). When a job has recorded its
attempt, it queues the job for its watch's next due delivery (it **hands the watch
on**), so a backlog goes out one request after another without waiting for the
dispatcher. One job per watch, not per delivery: a watch with thousands of pending
deliveries puts one job in the queue, not thousands. Run every minute, the same step is
the safety net: a delivery whose job was lost (a crash between the commit and the defer,
a worker that died mid-request, after its two-minute lease) is picked up within a
minute. Each run queues at most 500 watches.

**First attempts go ahead of retries.** A delivery's first attempt is queued with
procrastinate priority 10, a retry with 0, and procrastinate starts the highest
priority first, then the oldest job. So a new event for a healthy watch never waits
behind the retries of failing ones.

**The worker runs one procrastinate worker per queue.** `lawc worker` runs them in one
process on the same app; the queue table in
[collectors.md §7](collectors.md#7-scheduling-locking-and-the-job-queue) lists every
queue. The webhook tasks have two: `webhooks`, the delivery jobs,
`LAWC_WEBHOOK_CONCURRENCY` at a time (4 by default); and `webhook-dispatch`, the
dispatcher alone, one at a time. So a slow receiver never holds up law collection or the
dispatcher, and a long run never holds up webhooks. The dispatcher has a worker of its
own rather than a place on the `runs` worker, because that one takes one job at a time
and a run can take an hour: every new delivery would wait as long. An attempt holds a
delivery slot for at most `LAWC_WEBHOOK_TIMEOUT_SECONDS` (10 seconds) in all, DNS
included. SIGTERM or SIGINT stops every worker: each finishes the jobs in hand, then the
process exits.

## 4. Delivery, retries and disabling

A delivery job first **claims** the delivery, in one transaction that takes the watch's
advisory lock, then locks the watch's row, then the delivery's (the order deleting a
watch takes them in, so the two never deadlock). It goes on only while the delivery is
pending and due and the watch is neither sending nor paused; it counts the attempt and
sets a two-minute lease on both: the delivery's next attempt and the watch's
`sending_until`. Two jobs for one delivery can't both send; a worker that dies
mid-request leaves the lease to expire, and the dispatcher's next run sends again with
the same `webhook-id`. A second transaction records the attempt, the delivery's next
state and the watch's: its lease cleared, its breaker moved (below). A job that finds
its delivery not due yet (a pause moved it later since the job was queued) sends
nothing and keeps a job for the new time. The claim ends a delivery instead of sending
it when:

- its watch was deleted or disabled, or its key revoked: `cancelled`, and with it every
  other pending delivery of the watch;
- its event's work or version has been **withdrawn since** the event was published:
  `cancelled`, with a reason saying so. The change feed no longer serves that event
  (F6), so the stored payload is not sent; the work's `withdrawn` event is delivered
  instead, as its own delivery;
- all ten attempts were used, the last never recorded (the worker died mid-request, or
  the database went away before the result was written): `failed`, and the disabling
  rule below applies as after a tenth failed attempt.

Anything that goes wrong while sending is a failed attempt, never a stuck delivery: an
error law-collector did not foresee (a bug, say) is recorded as a failed attempt whose
error names the exception's type (never its message, which could carry request data),
and the schedule goes on.

The request:

```http
POST /law HTTP/1.1
Host: hooks.example.com
Content-Type: application/json
User-Agent: law-collector-webhooks/0.1.0
webhook-id: msg_2c4fjq7a6v3xkw5n8hr2dm4ytb
webhook-timestamp: 1765731600
webhook-signature: v2a,kG9XaxZjAEpKB8KeQQb5G1Xp73YH5Rf5...

{"type":"change.modified","timestamp":"2026-12-14T05:02:11Z","watch_id":3,"data":{...}}
```

- **`webhook-id`** is fixed per delivery and sent on every attempt: a receiver that sees
  an id twice has seen the event before. Delivery is at least once.
- **`webhook-timestamp`** is set per attempt (Unix seconds), as the spec requires.
- **The body** is compact JSON: `type` is `change.` plus the event's kind (`added`,
  `modified`, `removed`, `renumbered`, `withdrawn`, `state_changed`; new kinds can be added, and a
  receiver ignores one it does not know), `timestamp` when the event was
  published, `watch_id`, and `data`, the change feed's event object
  ([API §7.6](api.md#76-the-change-feed-get-v1changes)), `change_class` included. Its `cursor`
  resumes the feed right after the event.

**Success** is any 2xx answer. Everything else is a failed attempt: another status
(redirects included: they are not followed, so update the watch's URL), a timeout, a
connection error, or a refusal by the address guard (section 6). **An attempt has 10
seconds in all** (`LAWC_WEBHOOK_TIMEOUT_SECONDS`): resolving the name (at most 5 of
them), connecting (at most 5), TLS, sending and the answer's status line. Each failed
attempt is recorded with an error that says what happened, and the next attempt's job is
deferred for its time.

**Retries.** Ten attempts, on the schedule the spec suggests, each delay with ±10%
random jitter so retries do not arrive in step:

| Attempt | Delay before it | Time since the first attempt |
| --- | --- | --- |
| 1 | none | 0 |
| 2 | 5 seconds | 5 s |
| 3 | 5 minutes | 5 min |
| 4 | 30 minutes | 35 min |
| 5 | 2 hours | 2 h 35 min |
| 6 | 5 hours | 7 h 35 min |
| 7 | 10 hours | 17 h 35 min |
| 8 | 14 hours | 31 h 35 min |
| 9 | 20 hours | 51 h 35 min |
| 10 | 24 hours | 75 h 35 min (about 3 days) |

A `Retry-After` header (on a 429 or 503, say) pushes the next attempt later when it asks
for more than the schedule, never earlier, and by at most 24 hours. It is a number of
seconds in ASCII digits or an HTTP date; any other value is ignored. After the tenth
failed attempt the delivery is `failed`.

**One watch at a time.** Without a bound, a receiver that is slow or never answers takes
every webhook slot: 25 watches on a dead host and 200 events make 5,000 deliveries, each
attempt holding a slot until it times out, for hours, then three days of retries, all
ahead of every other client's deliveries. Three rules bound it:

- **At most one request in flight per watch.** The claim takes a transaction-scoped
  advisory lock on the watch, `pg_try_advisory_xact_lock(1818326888, watch id)` (the id
  folded into 32 bits; two watches 2³¹ ids apart would only take turns), without
  waiting. The first key is "lawh" in ASCII, its own key space: the run lock uses
  "lawc" ([collectors §7](collectors.md#7-scheduling-locking-and-the-job-queue)), the
  publish lock "lawp", and the change feed's writer lock `hashtext('lawc')`. A claim that
  finds the lock taken, or the watch's lease (`sending_until`) still running, ends
  without sending and without counting an attempt; its delivery stays due, and the
  watch's request in flight hands the watch on to its oldest due delivery when it is
  done (should that job die, the dispatcher's run after the lease does). The lock makes
  checking the lease and taking it one step, so two claims can't both find the watch
  idle; the lease is what keeps the watch busy while the request is out, since the lock
  ends with the claim's transaction.
- **A breaker per watch.** After **5 failed requests in a row** (any failure: a status
  other than 2xx, a timeout, a refused address), the watch is paused: `paused_until` is
  set 1 minute ahead, and after each further failure 2, 4, 8, 16 and 32 minutes, then
  an hour at most (each ±10%). While it is paused nothing is sent to it, and every pending
  delivery's `next_attempt_at` moves to the end of the pause: **waiting uses none of a
  delivery's ten attempts.** When the pause ends, one request goes out, for the watch's
  oldest due delivery. A success closes the breaker (`consecutive_failures` back to 0,
  `paused_until` cleared) and the backlog flows again; a failure pauses it again, for
  longer. Any success resets the count.
- **First attempts ahead of retries**, by procrastinate priority (section 3).

So a failing watch holds at most one of the `LAWC_WEBHOOK_CONCURRENCY` slots, for at most
10 seconds a request, and once paused, sends at most one request a pause. Another watch's
new delivery waits at most for the one job of each watch queued ahead of it, never for
another watch's backlog.

**Disabling.** A watch is disabled, with the time and a reason in `disabled_reason`:

- at once, when its URL answers **410 Gone** (the spec's "stop sending"), or
- when a delivery fails its tenth attempt and **no delivery to the watch has succeeded
  since that delivery was created**: the URL has failed every request for about three
  days. A receiver that rejects one event but accepts others stays enabled; that one
  delivery is `failed`.

The breaker does not replace this rule; the two meet like this:

- **A dead URL is still disabled after about three days.** The pauses delay a delivery's
  attempts but do not use them: each attempt goes out at its scheduled time or at the
  end of the pause it falls in, whichever is later, so the oldest delivery's tenth
  attempt fails about three days after its first (plus at most an hour a pause), and the
  watch is disabled.
- **A URL that answers 200 once a day and fails otherwise is not disabled**, as before:
  each delivery's tenth failure finds a success since the delivery was created. But it no
  longer costs other watches anything: one request at a time, five failed requests after
  each success, then one request a pause, at most one an hour. That is about 35 requests,
  about 6 minutes of one slot, a day, however many deliveries it has pending.

Disabling cancels the watch's pending deliveries. So do deleting a watch and revoking its
key. Nothing is sent to a disabled or deleted watch.

**Delivery states:** `pending` (waiting for its next attempt, or for its watch's pause to
end), `succeeded`, `failed`
(ten attempts failed or used, or the receiver answered 410), `cancelled` (the watch was
disabled or deleted, its key revoked, or the event's work or version withdrawn since).
Each finished delivery's `reason` says which. `GET /v1/watches/{id}/deliveries` lists them
newest first, filtered by `status` if given, each with its attempts: number, time,
HTTP status, error, duration.

## 5. Signing, keys and verifying

Every request carries one `v2a` signature (Standard Webhooks 1.0.0, asymmetric):

```text
v2a,base64( ed25519_sign( private_key, SHA-256("endpoint_id.webhook-id.webhook-timestamp.body") ) )
```

- **One key pair per environment**, as the spec recommends: one key signs for every
  watch, and the endpoint id in the signed content stops a delivery for one watch from
  being replayed to another. The private key is `LAWC_WEBHOOK_SIGNING_KEY`
  (`whsk_` plus the base64 of the 32-byte ed25519 seed); its public key (`whpk_...`) is
  in every watch object. The private key is never returned, logged or stored in the
  database.
- **A new key pair:** `python -m lawc.webhooks keygen` prints both halves. The local
  stack uses a public, local-only pair (`.env.example`). **Only a local stack signs with
  it:** unless `LAWC_ENV=local` is set explicitly (a missing `LAWC_ENV` counts as not
  local, as for the demo credentials), a missing or local-only key makes
  `WebhookRuntime.from_settings` raise (so every webhook job fails with an error naming
  `LAWC_WEBHOOK_SIGNING_KEY`) and every `/v1/watches` endpoint answer
  `503 webhooks-unavailable`, so nothing is ever signed with a public key. The settings
  themselves accept it, so the API and the collectors still start.
- **Rotation** is not built yet. The spec allows several signatures in the header; when
  it is needed, law-collector signs with the old and the new key for a while and
  receivers trust both public keys.

**Verifying, as a receiver.** Use the official library with the endpoint id and public
key from your watch, never values taken from the request, and the raw body exactly as
received:

```python
from standardwebhooks import WebhookAsymmetric  # pip install 'standardwebhooks[asymmetric]'

verifier = WebhookAsymmetric("ep_7d2kq5ux3mb6wz4hr2ny8tfa3c", ["whpk_..."])
event = verifier.verify(raw_body, request_headers)  # raises WebhookVerificationError
```

It also refuses a `webhook-timestamp` more than five minutes from now. Then skip any
`webhook-id` already processed.

**Test vectors.** `tests/webhooks/test_signing.py` checks law-collector's signer against
the spec's worked example: secret key `whsk_4uKPjji/dhB8w6GW3YYDnIMYvXcdHrvH6lidTr4Z+EY=`
(public key `whpk_uWKK13PfwqyOgrqT0OrWKcS2uVD7e89+oUKnkoPjx7w=`), endpoint id
`ep_2fVZdC8Kx9TR4ZoCqHWt3NnLgRb`, `webhook-id` `msg_2KWPBgLlAfxdpx2AI54pPJ85f4W`,
timestamp `1674087231` and the body
`{"type":"contact.created","timestamp":"2022-11-03T20:26:10.344522Z","data":{"id":"1f81eb52-5198-4599-803e-771906343485"}}`
sign to
`v2a,kG9XaxZjAEpKB8KeQQb5G1Xp73YH5Rf5gxoWe7cg1kYMiyspdtZXe9w+dAwKeOurAwxfqmlOG/QR4m9s37DzAg==`.

## 6. Requests only to the public internet

A webhook URL is chosen by a client, so a request to it must never reach law-collector's
own network (server-side request forgery):

- **`https://` only,** except where `LAWC_ENV=local` is set explicitly.
- **Public addresses only.** The host is resolved when each request is sent, and the
  request is refused if **any** address it resolves to is not a global unicast address:
  private (10/8, 172.16/12, 192.168/16, fc00::/7), loopback, link-local (169.254/16,
  which holds the cloud metadata address 169.254.169.254, and fe80::/10), shared
  (100.64/10), multicast, reserved or unspecified, including such an IPv4 address inside
  IPv6 (IPv4-mapped `::ffff:0:0/96` and NAT64 `64:ff9b::/96`). Two IPv6 ranges that
  carry an IPv4 address are refused outright, whatever address they carry: 6to4
  (`2002::/16`) and the deprecated IPv4-compatible `::/96`, since a relay or an old
  stack may deliver them to the embedded IPv4 address. Creating a watch already refuses
  such an address literal, `localhost` and names under `.localhost`, `.local` and
  `.internal`.
- **The checked address is the one connected to.** The request goes to the IP the
  check passed, with the original `Host` header and TLS server name, so a DNS answer
  that changes between check and connect (DNS rebinding) cannot redirect it.
- **One name throughout.** A host is checked, resolved and sent (`Host` header, TLS
  server name) in its ASCII form: `https://müller.de/hook` goes to `xn--mller-kva.de`.
  A name DNS cannot carry (a label over 63 characters, an empty label, over 253 in all)
  is refused when the watch is created, and as a refused attempt should one be stored.
- **No redirects** are followed, **no proxy** from the environment is used, the attempt
  times out after 10 seconds in all, resolving the name included
  (`LAWC_WEBHOOK_TIMEOUT_SECONDS`, section 4), and the response body is never read.

A refused request is a failed attempt whose error says which address was refused, so the
client can fix its DNS or URL. For a demo against a receiver on the developer's machine,
`LAWC_WEBHOOK_ALLOW_PRIVATE_TARGETS=true` lifts the address check, only where
`LAWC_ENV=local` is set explicitly; anywhere else it is ignored.

**Never law-collector itself.** Behind a home router, a request to the server's own
public name or address can come back in through the router (hairpin NAT) and reach the
API from inside. `LAWC_WEBHOOK_REFUSED_HOSTS` lists the server's own names and addresses,
comma-separated: a name refuses itself and every name under it (`laws.example.org`
also refuses `api.laws.example.org`), and an address or CIDR range refuses every address
in it, also inside IPv6 as above. A URL naming one is refused when the watch is created
and before its name is resolved; a name that resolves to a listed address is refused at
each attempt, even where `LAWC_WEBHOOK_ALLOW_PRIVATE_TARGETS` is on. The production
Compose file sets it from `LAWC_PUBLIC_HOSTNAME`, `LAWC_HOME_PUBLIC_IP` when set, and
`LAWC_EXTRA_REFUSED_HOSTS` ([operations §8](operations.md#8-owner-steps)). That last one
lists every other hostname the tunnel and Traefik serve (Grafana's and the rest), or
the zone apex, which covers every name under it: a Cloudflare-proxied name resolves to
Cloudflare's public addresses, so the address check lets it through, and the request
comes back in through the tunnel. Empty entries (an unset part, a trailing comma) are
skipped; an entry that is neither a name nor an address stops the settings from
loading.

A request that comes back in through the tunnel reaches Traefik from cloudflared's
address, as all tunnel traffic does. So a Traefik IP allowlist must not trust that
address: a hairpinned webhook, or anyone on the internet, would pass it.

The network half the spec recommends, a worker that reaches only the internet and not
the home network, belongs to the home server's firewall: the VM's rules
([operations §8](operations.md#8-owner-steps)).

## 7. Tables, settings and metrics

Tables (migration `0006`; [data model §7](data-model.md#7-tables)):

| Table | Holds |
| --- | --- |
| `watch` | a watch: key, URL, filters, endpoint id, `starts_after_event_id`, status, `last_delivered_at`, `deleted_at`; `sending_until` (the lease of its request in flight), `consecutive_failures` and `paused_until` (its breaker) |
| `webhook_delivery` | one event for one watch: `message_id` (the `webhook-id`), the exact payload, status, attempt count, next attempt, reason |
| `webhook_attempt` | one request: number, time, `webhook-timestamp`, HTTP status, error, duration |
| `webhook_dispatch_state` | the dispatcher's cursor: one row |

| Setting | Default | |
| --- | --- | --- |
| `LAWC_WEBHOOK_SIGNING_KEY` | the local-only key | the ed25519 private key, `whsk_...`; refused unless `LAWC_ENV=local` is set explicitly (section 5) |
| `LAWC_WEBHOOK_TIMEOUT_SECONDS` | 10 | one attempt in all: DNS (at most 5), connecting (at most 5), TLS and the answer; above 0, at most 30 (section 4) |
| `LAWC_WEBHOOK_ALLOW_PRIVATE_TARGETS` | false | local demos only (section 6) |
| `LAWC_WEBHOOK_CONCURRENCY` | 4 | delivery jobs the worker runs at once, 1 to 50 (section 3) |
| `LAWC_WEBHOOK_REFUSED_HOSTS` | empty | law-collector's own names, addresses and CIDR ranges, comma-separated: never a target (section 6) |

Constants, in `lawc.webhooks.delivery`: the retry schedule (`RETRY_DELAYS`), the lease
(`LEASE`, two minutes), the breaker's threshold (`BREAKER_THRESHOLD`, 5) and pauses
(`BREAKER_FIRST_PAUSE`, one minute, doubling to `BREAKER_MAX_PAUSE`, an hour), and the
watch lock's key space (`WATCH_LOCK_CLASS`).

| Metric | Labels | Counts |
| --- | --- | --- |
| `lawc_webhook_deliveries_created_total` | | deliveries the dispatcher wrote |
| `lawc_webhook_attempts_total` | `outcome` (`succeeded`, `failed`, `refused`) | requests made, or refused by the address guard |
| `lawc_webhook_attempts_held_total` | `reason` (`busy`, `paused`) | delivery jobs that sent nothing because the watch had a request in flight or was paused |
| `lawc_webhook_watches_paused_total` | | times a watch's breaker paused it |
| `lawc_webhook_deliveries_finished_total` | `status` (`succeeded`, `failed`, `cancelled`) | deliveries that ended |
| `lawc_webhook_watches_disabled_total` | `reason` (`gone`, `failing`) | watches disabled |

Logs name a watch and a delivery by id; never a payload, a key or a signature.

## 8. For later units

- **W16:** the webhooks guide quotes section 5's verification snippet and test vectors,
  and explains `starts_after`, at-least-once delivery and catching up from the feed. It
  also tells receivers that an attempt has 10 seconds to be answered, and that a watch
  whose requests keep failing is paused (`paused_until`) before it is disabled
  (section 4).
- **W17:** the web app lists and creates watches through these endpoints with the
  subscriber's key; a disabled watch's `disabled_reason` is written to be shown as is.
- **W18 (done):** the production Compose file requires `LAWC_WEBHOOK_SIGNING_KEY` on
  the worker and the API, and sets `LAWC_WEBHOOK_REFUSED_HOSTS` (section 6). The owner
  generates the key pair (`python -m lawc.webhooks keygen`) into the secret store, and
  keeps the worker's network to the internet in the VM's firewall
  ([operations §8](operations.md#8-owner-steps)).
- **The worker's wiring:** `lawc.runs.jobs.create_app` registers the webhook tasks
  always, and schedules the dispatcher only when given a `webhooks` factory.
  `lawc.runs.worker.run_worker` passes
  `lambda: WebhookRuntime.from_settings(settings, session_factory=..., registry=...)`,
  built when a webhook job first runs. So a production worker without a signing key
  still collects, and its webhook jobs fail with the reason. The worker runs one
  procrastinate worker per queue (section 3).
- **Why not procrastinate's job `lock` for the per-watch bound:** procrastinate leaves the
  job of a killed worker `doing`, holding its lock, until someone retries it, so one
  crash mid-delivery would stop that watch for good (W18's stalled-job recovery now
  retries such a job within 5–10 minutes: 300 s with no heartbeat, then the next
  5-minute tick, [collectors §7](collectors.md#7-scheduling-locking-and-the-job-queue));
  and an `ordered` lock lets a retry due tomorrow hold back today's deliveries. The
  watch's lease ends on its own after two minutes instead.
- **Later:** a way to re-enable a watch, notifying the owner of a disabled watch by
  email (the spec's advice), key rotation, and batching several events into one request
  if a client's volume asks for it.

## 9. Verification

On 2026-12-31 the webhook tests passed again, after the messages took the name Constanto.
The User-Agent, the signature and the headers are unchanged.

Verified on 2026-12-15 against Postgres 17.12 in the local stack with
`LAWC_REQUIRE_STACK=1 make test` (the whole suite). The receiver is an
`httpx2.MockTransport` and DNS a fake resolver, so no test touches the network.

| Criterion | Test |
| --- | --- |
| The official Standard Webhooks verifier accepts the signature | `test_delivery.py::test_the_official_verifier_accepts_a_delivery` (`standardwebhooks` 1.4.2 verifies a real delivery with the watch's endpoint id and public key, and refuses it under another watch's endpoint id); `test_signing.py` reproduces the spec's worked example byte for byte |
| A receiver that fails three times then succeeds gets exactly one successful delivery, with the same `webhook-id` throughout | `test_delivery.py::test_a_receiver_that_fails_three_times_then_succeeds_gets_exactly_one_delivery` (500, 503, a connection error, then 200: four requests, one `webhook-id`, a fresh `webhook-timestamp` and a valid signature on each, one success, nothing sent after it); the same through the real procrastinate worker, each failure queuing the next attempt as a job: `test_webhook_jobs.py::test_a_receiver_that_fails_three_times_then_succeeds_through_the_worker` (each request verified by `standardwebhooks`) |
| A quarantined run triggers no delivery | `test_dispatch.py::test_a_run_that_is_not_publishable_triggers_no_delivery` (quarantined and held runs: no delivery, attempt or request; a publishable run of the same document then delivers once) |

Also tested: the dispatcher's cursor moves in the transaction that writes the deliveries
(a failure between them writes neither, and a rerun creates no duplicates); watch
creation waits for a running dispatcher; filters, revoked keys and deleted or disabled
watches; the retry schedule and `Retry-After`; disabling on 410 and after ten failures,
but not for one failing event; redirects not followed; the response body never read;
two jobs for one delivery sending once; the address guard's refusals
(`test_targets.py`); watches isolated per key, validated with problem bodies, and
refused without a real key unless `LAWC_ENV=local` is set explicitly
(`test_watches_api.py`); and the procrastinate wiring end to end through a worker
(`test_webhook_jobs.py`).

After the review of 2026-12-15, each of these was first seen failing:

| What | Test |
| --- | --- |
| A batch with more matches than one statement takes is written whole, in one transaction | `test_dispatch.py::test_a_batch_with_more_matches_than_one_statement_takes_is_written_whole` (400 watches × 24 events; it failed on the 65,535-value limit), `::test_a_batchs_insert_statements_share_its_transaction` |
| Nothing a client or receiver controls leaves a delivery stuck | `test_delivery.py::test_an_internationalised_host_is_resolved_and_sent_in_its_ascii_form`, `::test_a_stored_url_whose_host_dns_cannot_carry_is_a_refused_attempt`, `::test_a_retry_after_that_is_not_ascii_digits_is_ignored`, `::test_an_unforeseen_error_while_sending_is_a_recorded_failed_attempt`, `::test_a_delivery_whose_attempts_are_all_used_is_failed_not_sent_again`; the guard's side in `test_targets.py` and `test_watches_api.py` |
| A delivery of a work withdrawn since is cancelled, and the withdrawal sent | `test_delivery.py::test_a_pending_delivery_of_a_work_withdrawn_since_is_cancelled_not_sent` |
| One procrastinate worker per queue; a signal stops them all; one that breaks stops the others | `test_worker_wiring.py` (the SIGTERM test runs the real worker on Postgres) |
| A dispatcher job left `doing` by a killed worker does not stop the next | `test_webhook_jobs.py::test_a_dispatcher_killed_mid_run_does_not_stop_the_next` |

After the gate review of 2026-12-15 (one receiver could stall every client's webhooks),
each of these was first seen failing against the code before the fix:

| What | Test | Seen failing |
| --- | --- | --- |
| A dead receiver does not hold up another watch's delivery, through the real worker | `test_fairness.py::test_a_dead_receiver_does_not_hold_up_another_watchs_delivery` (13 jobs for a host that never answers queued ahead of a healthy watch's one, four slots, a 2-second timeout: the healthy request must go out within one timeout, with at most one dead request in flight) | the healthy delivery waited 6.2 s, three rounds of timeouts |
| One request in flight per watch; a busy claim sends nothing and counts no attempt | `test_fairness.py::test_a_watch_with_a_request_in_flight_sends_nothing_else_and_uses_no_attempt` (and the first job hands the watch on), `::test_a_claim_that_finds_the_watch_lock_taken_sends_nothing`, `::test_a_claim_that_finds_the_delivery_row_locked_sends_nothing` | the second delivery was sent while the first was in flight; with the advisory lock held, the claim still sent |
| The breaker pauses a watch after five failures in a row, waiting uses no attempt, a success closes it | `test_fairness.py::test_the_breaker_pauses_a_watch_after_five_failures_and_a_success_closes_it`, `::test_a_due_delivery_of_a_paused_watch_waits_for_the_pause_without_an_attempt` | the sixth delivery was sent |
| A dead URL is still disabled after about three days, with far fewer requests | `test_fairness.py::test_a_watch_whose_requests_keep_failing_is_still_disabled_after_its_retries` (30 deliveries, a moving clock: disabled 66 to 96 hours after the first request, under 150 requests) | no pause existed |
| One job per watch, for its oldest due delivery; none for a watch sending or paused | `test_fairness.py::test_the_dispatcher_queues_one_job_per_watch_for_its_oldest_due_delivery`, `test_dispatch.py::test_each_run_queues_every_idle_watch_whose_jobs_were_lost`, `::test_a_watch_with_a_request_in_flight_or_paused_is_not_queued`, `::test_a_batch_with_more_matches_than_one_statement_takes_is_written_whole` (400 jobs for 9,600 deliveries) | one job per delivery (6 for 2 watches) |
| A revoked key's watch has its whole backlog cancelled by one claim | `test_fairness.py::test_a_revoked_keys_watch_has_every_pending_delivery_cancelled_at_once` | (new with one job per watch) |
| The dispatcher on its own queue and worker | `test_webhook_jobs.py::test_without_a_webhook_runtime_only_the_tasks_are_registered`, `test_worker_wiring.py::test_the_worker_runs_one_procrastinate_worker_per_queue`, `::test_sigterm_stops_every_queue_worker` | the dispatcher shared the `webhooks` queue; two workers |
| First attempts go ahead of retries | `test_webhook_jobs.py::test_first_attempts_are_started_ahead_of_retries` (through the worker: a new event's first attempt is sent before an older delivery's due retry) | both jobs had priority 0 |
| An attempt has 10 seconds in all, DNS included | `test_fairness.py::test_an_attempt_has_ten_seconds_by_default`, `::test_an_attempt_has_its_timeout_in_all_resolving_the_name_included`, `::test_a_name_that_resolves_too_slowly_is_a_failed_attempt_that_says_so` | the default was 15; slow DNS plus a slow answer, each within the timeout, succeeded past it |
| The watch lock has a key space of its own | `test_fairness.py::test_the_watch_lock_has_a_key_space_of_its_own` | (a constant) |
| 6to4 and IPv4-compatible targets refused | `test_targets.py::test_6to4_and_ipv4_compatible_addresses_are_refused`, `::test_a_name_that_resolves_to_6to4_or_ipv4_compatible_is_refused` | `::a00:1`, `::7f00:1`, `::a9fe:a9fe` and `::808:808` passed (6to4 was already refused: Python counts `2002::/16` not global) |
| The local key signs only where `LAWC_ENV=local` is set explicitly | `test_signing.py::test_the_local_key_is_refused_unless_local_is_set_explicitly`, `test_watches_api.py::test_the_local_key_refuses_every_watch_endpoint_unless_local_is_explicit`, `::test_the_local_key_serves_watches_where_local_is_explicit` | with `LAWC_ENV` unset or `test`, the local key signed and the API created watches |
| The key is checked before the signing-key check | `test_watches_api.py::test_the_signing_key_check_needs_a_key_of_its_own`, `::test_a_caller_without_a_key_learns_nothing_about_the_signing_key` | on its own, the check answered a caller without a key with the 503 (on the watch routes the router's key check already ran first) |
| The watch's breaker state is in the API and the schema | `test_watches_api.py::test_a_watch_is_created_with_its_endpoint_id_and_public_key`, `tests/db/test_db_migrations.py::test_0006_gives_each_watch_its_fairness_state` | the fields were missing |

W18 (2026-12-15), first seen failing (`RefusedHosts` did not exist): the server's own
names and addresses are never a target, in `test_targets.py`:
`test_a_url_naming_the_servers_own_host_is_refused` and
`test_other_hosts_pass_the_refused_list` (names, subdomains, case and a trailing dot,
IPv4, an IPv6 range, an IPv4-mapped address),
`test_a_name_resolving_to_the_servers_own_address_is_refused` (also with private targets
allowed), `test_pin_refuses_the_servers_own_name_before_resolving`,
`test_a_refused_host_that_is_neither_a_name_nor_an_address_is_an_error` and
`test_without_a_list_the_guard_reads_the_process_settings`. After the gate review of
2026-12-15, `test_empty_entries_and_trailing_commas_are_skipped` pins what the parser
already did, and
`tests/deploy/test_compose_prod.py::test_the_refused_hosts_compose_builds_parse_with_any_optional_part_empty`
was first seen failing (the Compose file had no `LAWC_EXTRA_REFUSED_HOSTS`).
