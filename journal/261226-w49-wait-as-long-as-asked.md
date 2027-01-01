# A run waits as long as the source asks

> Purpose: record why a run now waits out a long `Retry-After`, what bounds it, and how a real 30 minutes of silence was checked.

## 1. Why

The rerun of the EU backfill (W48) ended on 2026-12-26 at 18:59 CET, after 3.5 hours and 37,131 documents. A page of discovery had been answered `503` with `Retry-After: 1800`. The fetch layer waited 60 seconds at most, so it did not try again, and a failed page of discovery ends a run. The consolidated texts still to come take about three days, so the same answer would very likely have ended that run too.

## 2. What was decided

- **Do what the header asks, up to an hour.** Three tries a request, as before. Pace, ordinary backoff and the WAF rules did not change.
- **Three hours a run.** A failed document does not end a run. With only an hour's limit, a host that kept answering 503 would have cost two hours a document. A wait that does not fit in what is left is not started.
- **Two new settings, not a higher `max_delay_seconds`.** The old cap still decides what an ordinary wait is, and those do not use the budget. The Dutch sources set neither, so they behave as before.
- **Only a run waits.** The repair agent's session ends after 30 minutes, and `lawc discover` and `lawc count` have someone sitting in front of them.
- **`throttled`, whatever the status.** The code called an over-long `Retry-After` on a 503 an `error`, and the docs called it `throttled`. A server that says when to come back is throttling. Health reads both as transient, so no verdict changes.

## 3. What a silent run was checked against

- **A real half hour.** A run in a 1 GiB container, on a real clock with its own Postgres and Garage, was told to come back in 1,800 seconds after its first document. The real worker did its housekeeping on the same database meanwhile: seven passes of stalled-job and dead-publish recovery, and one of staging retention. In 30 checks a minute apart the lock was held, the staged rows were there and no transaction was open. The run then fetched the rest and was published.
- **In production already:** the database there has no idle limit of any kind, and the EU run of 17 to 19 December held its lock on a connection that carried nothing for 41 hours.
- **In the suite:** `tests/runs/test_long_waits.py` looks at the database while a run waits. The lock holds, a second run is refused, housekeeping deletes nothing, and no transaction is open.

## 4. What it costs

The worker runs one source at a time, so an eu_cellar run waiting there holds up the other sources' queued runs, for three hours at most. The Dutch runs are scheduled before it each morning.
