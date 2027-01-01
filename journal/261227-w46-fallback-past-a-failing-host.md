# A source moves to a route that avoids a failing host

> Purpose: record what happens now when a source's host keeps failing, and why a fallback run no longer moves the next run's window.

## 1. What was wrong

SRU, the Dutch search service, failed on 2026-12-24 and 2026-12-25. `nl_op` retried the same route three times and then waited for the next day, although its `event-files` route does not need SRU. The fallback was only tried after drift, and it took the next route in order without looking at its hosts: `sru`, on the host that was down.

## 2. What was decided

- **A second transient failure falls back** to the next route that does not contact the failing host. The number of automatic runs and their delays are unchanged.
- **The failing host comes from counts, not from error texts.** Each run now stores its fetch outcomes per host. With no single worst host, the source is only retried.
- **No fallback when the file host fails.** The plan expected `sru` there. Every Dutch route downloads its documents from that host, so `sru` would fail the same way.
- **No fallback after a block.** With a refused run in the window, a transient failure stays on its route. The review found the sequence transient, blocked, transient, which fell back.
- **A route that does not reach the window is skipped.** `event-files` keeps 31 days, and would have left out the rest without a sign.
- **Only the primary route moves the next window.** Found while reading for this unit: `event-files` misses a change to the metadata alone, and `nl_bwb`'s `manifests` misses a repeal without a new version. A published fallback run moved the window, so an outage of three daily runs would have lost those changes for good. The next primary run now reads from the last primary run. Hand runs on another route follow the same rule. The two functions that set the window share one query.

## 3. What this costs

- After an outage the first primary run is longer.
- Once the last primary run is more than 29 days old, the window passes 31 days and `event-files` stops being a fallback. New and changed publications are still found when SRU returns. Withdrawals come only from event files, so they are read 31 days back.
- A source whose primary route never succeeded reads from its first run on any route, so its window grows until the primary works. Renaming or reordering the primary route has the same effect until its first success.

## 4. How it was checked

19 new tests, 18 of them seen failing first; the other guards the window check after drift, and fails when that check is removed. One runs `nl_op` twice against an SRU that answers 500 and sees the second failure queue `event-files`. Ten deliberate faults in the new code each fail a test. No fault was injected in production.
