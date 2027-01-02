# Webhooks

A **watch** asks Constanto to POST each change that matches its filters to your URL,
signed so you can prove the request came from Constanto. Each request carries one
event of the [change feed](changes.md), in the same shape.

## 1. Create a watch

```bash
curl -s -X POST -H "Authorization: Bearer $LAWC_KEY" -H "Content-Type: application/json" \
  -d '{"url": "https://<your-receiver>/law", "description": "rent law", "jurisdiction": "NL", "type": "wet"}' \
  "$LAWC_API/v1/watches"
```

The answer is `201` with the watch:

```json
{"id": 3, "url": "https://<your-receiver>/law", "description": "rent law",
 "jurisdiction": "NL", "source": null, "class": null, "type": "wet", "work_ids": null,
 "status": "active", "disabled_at": null, "disabled_reason": null,
 "consecutive_failures": 0, "paused_until": null,
 "created_at": "2026-12-14T17:00:00Z", "last_delivered_at": null,
 "starts_after": "YzE6NDI",
 "endpoint_id": "ep_7d2kq5ux3mb6wz4hr2ny8tfa3c", "public_key": "whpk_...",
 "signature_scheme": "v2a", "deliveries_url": "/v1/watches/3/deliveries"}
```

- **Store `endpoint_id` and `public_key`.** You need both to verify each delivery
  (section 3). `GET /v1/watches/<watch-id>` shows them again.
- **The filters** are optional and combine with AND: `jurisdiction`, `source`, `class`
  (`legislation`, `regulator_rules`, `guidance` or `publication`), `type` (a work type as
  the source names it) and `work_ids` (1 to 100 work ids, which `GET /v1/resolve` finds).
  A watch without filters gets every event.
- **A document's [class](versions.md#9-what-a-text-is-class-and-kind) can change** without
  an event, so a watch on a class can start or stop matching it.
- **The URL** must be `https://` on a public host name or address. Addresses in private
  networks are refused.
- **`starts_after`** is a change-feed cursor. The watch is sent every matching event
  after it. For older events, read `GET /v1/changes` up to that cursor.
- A key may have 25 watches. The 26th gets `409`.

## 2. What a delivery looks like

```http
POST /law HTTP/1.1
Host: <your-receiver>
Content-Type: application/json
webhook-id: msg_2c4fjq7a6v3xkw5n8hr2dm4ytb
webhook-timestamp: 1797224531
webhook-signature: v2a,kG9XaxZjAEpKB8KeQQb5G1Xp73YH5Rf5...

{"type":"change.modified","timestamp":"2026-12-14T05:02:11Z","watch_id":3,"data":{...}}
```

- `type` is `change.` plus the event's kind: `added`, `modified`, `removed`,
  `renumbered`, `withdrawn` or `state_changed`. New kinds can be added: answer `2xx` to
  one you do not know, and ignore it.
- `data` is the event exactly as `GET /v1/changes` serves it, with its
  [`change_class`](changes.md#what-kind-of-change-it-is). Its `cursor` resumes the
  feed right after it.
- The headers follow [Standard Webhooks](https://www.standardwebhooks.com/), an open
  specification with verifier libraries in many languages.

## 3. Verify the signature

Constanto signs each request with its ed25519 private key, and you verify with the
public key from your watch. Use the official Standard Webhooks library (Python:
`pip install 'standardwebhooks[asymmetric]'`, version 1.4.2 or later):

<!-- fmt: off -->
```python
--8<-- "examples/verify_webhook.py:verify"
```
<!-- fmt: on -->

- **Pass the raw body,** the bytes exactly as received. Parsing and re-serialising the
  JSON changes the bytes, and the signature no longer matches.
- **Take `endpoint_id` and `public_key` from your watch,** never from the request.
- **The endpoint id is part of what is signed.** The signature covers
  `endpoint_id.webhook-id.webhook-timestamp.body`. One key signs for every watch, so
  without the endpoint id a delivery to one watch could be replayed to another watch's
  URL, and would verify there. With it, the delivery verifies only for the watch it was
  sent to.
- **The timestamp must be recent.** The library refuses a `webhook-timestamp` more than
  five minutes from your clock, which stops an old delivery being replayed. Keep your
  server's clock in sync.
- **A failed check raises `WebhookVerificationError`.** Answer `400` and do nothing with
  the body.

## 4. Check your verifier against a known delivery

The Standard Webhooks spec publishes a worked example of a `v2a` signature, and
Constanto's signer is tested against it. Your verifier should accept it:

| Value | |
| --- | --- |
| endpoint id | `ep_2fVZdC8Kx9TR4ZoCqHWt3NnLgRb` |
| public key | `whpk_uWKK13PfwqyOgrqT0OrWKcS2uVD7e89+oUKnkoPjx7w=` |
| `webhook-id` | `msg_2KWPBgLlAfxdpx2AI54pPJ85f4W` |
| `webhook-timestamp` | `1674087231` |
| `webhook-signature` | `v2a,kG9XaxZjAEpKB8KeQQb5G1Xp73YH5Rf5gxoWe7cg1kYMiyspdtZXe9w+dAwKeOurAwxfqmlOG/QR4m9s37DzAg==` |
| body | `{"type":"contact.created","timestamp":"2022-11-03T20:26:10.344522Z","data":{"id":"1f81eb52-5198-4599-803e-771906343485"}}` |

The example was signed in January 2023, so the check runs the library's clock at that
moment. Save both parts of this page's code as `verify_webhook.py` and run
`python verify_webhook.py`:

<!-- fmt: off -->
```python
--8<-- "examples/verify_webhook.py:check"
```
<!-- fmt: on -->

It prints:

```text
verified contact.created
refused for another endpoint id
```

## 5. Answer, retries and disabling

- **Answer `2xx` quickly,** then do the work. Any other status, a redirect, or no answer
  within 10 seconds counts as a failure.
- **One request at a time.** A watch has at most one delivery in flight, so a slow
  receiver slows only its own watch.
- **A failing receiver is paused.** After five failed requests in a row, the watch gets
  nothing for a minute, then for longer after each further failure, up to an hour. The
  watch's `consecutive_failures` and `paused_until` show this. The first success ends
  the pause, and waiting during a pause uses none of a delivery's attempts.
- **Delivery is at least once.** A failed delivery is retried, up to ten attempts over
  about three days, with the same `webhook-id` each time. Keep the ids you have
  processed and skip a repeat.
- **Order is not guaranteed** across retries. Each event's `id` gives the feed's order.
- **Answer `410 Gone` to stop.** The watch is disabled at once.
- **A watch whose URL fails for about three days is disabled:** its deliveries all fail
  their ten attempts, with no success in between. `status` becomes `disabled` and
  `disabled_reason` says why. A disabled watch stays disabled. Create a new one (it gets
  a new endpoint id), then read the events you missed from `GET /v1/changes`, starting
  at the `cursor` of the last event you received.

## 6. Manage your watches

| Request | Does |
| --- | --- |
| `GET /v1/watches` | lists your watches |
| `GET /v1/watches/<watch-id>` | shows one |
| `DELETE /v1/watches/<watch-id>` | deletes it at once (`204`) and cancels its pending deliveries |
| `GET /v1/watches/<watch-id>/deliveries` | its deliveries, newest first, each with every attempt: time, HTTP status, error and duration |

Each of these requests counts toward your quota, like any `/v1` request. A watch belongs
to the key that created it: another key gets `404` for it.
