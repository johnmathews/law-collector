# Keys and quotas

Every `/v1` endpoint needs an API key, and each key may make a fixed number of requests
a day. The API reference at `/docs`, the OpenAPI description at `/v1/openapi.json` and
these guides need no key.

## 1. Sending your key

Send the key in the `Authorization` header, as a bearer token:

```bash
curl -H "Authorization: Bearer $LAWC_KEY" "$LAWC_API/v1/sources"
```

The API reads no other place. A key in an `X-API-Key` header or an `api_key` query
parameter gets a `401` that says to use `Authorization`. A key in a URL ends up in
access logs, so if you sent one that way, ask for a new key.

**Keep the key secret.** law-collector stores only a hash of it and cannot show it again.
If it leaks or you lose it, ask the operator to revoke it and issue another. A revoked
key stops working at once.

## 2. When a key is refused

A refused key gets a `401` with a `WWW-Authenticate: Bearer realm="law-collector"`
header and a problem body. The `type` tells you what to fix:

| `type` | Means |
| --- | --- |
| `/problems/missing-api-key` | the request had no `Authorization` header |
| `/problems/invalid-api-key` | the header is not a bearer token, the key is not shaped like one, or no such key exists. Check you copied the whole key |
| `/problems/revoked-api-key` | the key was revoked. The detail says when |

## 3. The daily quota

Each key may make a number of **counted** requests per **UTC day**: 1,000 by default,
or the number the operator set for your key. The day starts at 00:00 UTC for every
client.

- Every request with an accepted key to a `/v1` endpoint counts, whatever its answer: a
  `404` or a `422` counts too.
- `GET /v1/usage` does not count, so you can check your usage at any time.
- A request over the quota gets a `429` and does not count, so retrying costs you
  nothing but time.

## 4. Rate-limit headers

Every response to a request with an accepted key carries three headers:

| Header | Value |
| --- | --- |
| `RateLimit-Limit` | your daily quota |
| `RateLimit-Remaining` | counted requests left today |
| `RateLimit-Reset` | seconds until 00:00 UTC, when the quota resets |

A `429` adds `Retry-After`, with the same number of seconds. Wait that long, then go on.

## 5. Your usage

```bash
curl -s -H "Authorization: Bearer $LAWC_KEY" "$LAWC_API/v1/usage?days=7"
```

```json
{
  "key": {"prefix": "k3v9q2m8x1ab", "owner": "ana@example.com", "label": null},
  "quota": {"requests_per_day": 1000, "used_today": 12, "remaining_today": 988,
            "resets_at": "2026-12-15T00:00:00Z"},
  "days": [{"date": "2026-12-14", "requests": 12, "throttled": 0}]
}
```

`days` lists the last `days` UTC days (1 to 366, default 30), oldest first, with a zero
for a day without requests. `throttled` counts the requests refused with a `429`.

## 6. Errors

Every error is an RFC 9457 problem, with `Content-Type: application/problem+json`:

```json
{
  "type": "/problems/quota-exceeded",
  "title": "Daily quota used up",
  "status": 429,
  "detail": "This API key (lawc_k3v9q2m8x1ab_...) has used all 1000 requests of its daily quota for 2026-12-14 (UTC). ...",
  "instance": "/v1/sources"
}
```

- **Match on `type`.** It is a relative URL, the same on every host, and opening it on
  the API's host shows a page about that problem.
- **Show `detail` to a person, and never parse it.** It says what went wrong and what to
  do, and its wording can change.
- A `422` adds `errors`, one entry per invalid parameter. A `500` or `503` adds
  `request_id`: quote it when you report the problem.
- A `503` of type `/problems/service-unavailable` means law-collector could not reach
  its database. It usually passes within minutes: retry after the `Retry-After` delay.

The API reference lists each endpoint's problem types.
