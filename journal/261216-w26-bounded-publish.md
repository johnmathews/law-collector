# W26: Bound publish memory, and flag a run whose publish died

> Purpose: record why publishing now streams a run's staged items, how a run whose
> publish died is found and published again, the choices made, and what is left.

## 1. What happened

On 2026-12-16 a hand run of `nl_bwb` on the home server (a 2-day window: 990 law
versions, 361,829 provisions) fetched and parsed in 9 minutes. It was then OOM-killed
while publishing (container limit 1 GiB, python anon-rss 1.04 GB). The run row stayed
`status = succeeded` with `verdict` NULL, and nothing noticed. Backfills are about 100
times larger, so this blocked every backfill.

## 2. Where the memory went

`load_staged` read the run's staged rows into one list: asyncpg buffers the whole result
(every document's JSON), and the list held every parsed `NormalizedDocument` for the
whole publish. That was the growth.

The brief also suspected the session's identity map. Measured, it was not the cause.
SQLAlchemy's identity map holds flushed, unmodified objects weakly, so an applied item's
ORM objects are freed once the applier drops them. A test counting the objects the
session holds when each item starts read 0 before the change too. It stays as a guard
against a future cache of ORM objects across items.

## 3. The change to publishing

- `stream_staged` reads one row at a time by keyset (`id > last ORDER BY id LIMIT 1`,
  on the `(run_id, id)` index), as columns rather than ORM objects. A per-row query costs
  one round trip, small next to the dozen queries that applying a document makes, and
  memory is then one document whatever the documents' sizes. Batches of N rows would
  have held N large laws at once. A server-side cursor would have mixed a long-lived
  portal with the savepoint and the applier's own queries for no gain.
- `Applier.apply` flushes each item. Nothing of an item then waits, strongly held, in
  the session for later items. A flush error now names its item, where before the next
  item's autoflush, or the final flush, raised it.
- No `expunge_all`. Clean objects are already held weakly, so it would add nothing but a
  second way for the savepoint's rollback bookkeeping to go wrong.
- `PendingEvent` uses `slots=True`.

Still one transaction with one savepoint. All W6, W20 and W24 tests pass unchanged.

**Measured** (`tests/pipeline/test_publish_memory.py`: tracemalloc peak during
`publish_run`, above the heap at its start, after a warm-up publish; documents with 40
provisions of 1.5 kB):

| | 8 documents | 80 documents |
| --- | --- | --- |
| before | 1.41 MB | 8.26 MB |
| after | 0.78 MB | 0.87 MB |

The test asserts that the larger run's peak stays below 1.5 times the smaller one's.
Over four runs the ratio was 1.12 to 1.13. tracemalloc counts Python allocations only,
not the process RSS, so it is deterministic in CI.

**Left:** the pending events still grow with the run's changes, at about 0.8 kB per
provision event, measured. The verdict needs the whole change set, the events are
written only after it, and W20's reorder and retract and W24's restore rewrite events
already emitted. A backfill whose window holds many versions of each work emits one
event per changed provision of every version, and a million events would take about
800 MB. Until those events are spooled to a temporary table, collect a large history in
windows. That is the follow-up if a backfill needs one big window.

## 4. Finding a publish that died

**The criterion.** A run is dead when it is `succeeded` with verdict NULL, has staged
items, and nothing is still at it:

1. no session holds the source's run advisory lock (read from `pg_locks` for this
   database, never taken, so the sweep cannot make a starting run fail as busy);
2. and no run job of the source (`lock = lawc.run:<key>`) is `doing` with a worker whose
   heartbeat is younger than `LAWC_WORKER_STALLED_AFTER_SECONDS`.

For (1) to hold, `run_pipeline` now keeps the source's run lock from the start of the
run to the end of its publish (`holding_source`, then `run_source(held=True)`). Before,
the lock was released between collecting and publishing, and a live publish held no
session lock the sweep could see. Postgres drops the lock when the holder's connection
ends, so a publish killed by OOM, SIGKILL or a lost VM shows as free at once, while a
publish that is slow but alive holds it however long it takes. No elapsed time is
involved. Condition (2) is the procrastinate check the coordinator asked for. Both must
say "gone". The inline `lawc run` of the incident has no job, so (1) is what catches it.

Side effect: a second run of a source can no longer collect while the first publishes.
A job waits on procrastinate's lock, as before, and an inline `lawc run` is refused as
busy. Publishes were already serialized per source, so this only removes an overlap
nobody relied on. The test suite agrees.

**The recovery runs on `runs`, not in the maintenance job.** The sweep stays in the
five-minute `lawc.recover_stalled_jobs` job, after the stalled jobs are recovered, so a
dead run job's lock no longer hides the source. It only queues `lawc.publish_run`. A
publish can take long, and the `healer-triage` queue it shares with triage must stay
short. On `runs` the job carries the source's `lock`, so it never runs beside a run of
the source. Its `queueing_lock` is per run (`lawc.publish:<run_id>`): it never takes the
`lawc.run:<key>` queueing slot a scheduled run needs, and the sweep never queues two for
one run.

**Bounded retries.** The job takes the run lock (taken: it does nothing, `busy`),
re-checks the run, then records `run.stats["publish_recoveries"] = n + 1` in its own
committed transaction before it publishes, so a dying publish cannot roll the count
back. With 2 attempts spent (`PUBLISH_RECOVERY_LIMIT`), the next attempt quarantines
the run instead (`quarantine_unpublished`, under the run's row lock and the publish
lock). The reason says the publish died 3 times, nothing is published, and the staged
rows stay: retention keeps a quarantined run's rows. It is recorded through
`record_judged` with `failed_closed="apply"`, so the existing "run quarantined" alert
(`lawc_health_run_verdict{verdict="quarantined"}`) fires and the cause is counted as
`lawc_health_quarantines_total{check="apply"}`. "Source stale" fires anyway while
nothing publishes. Choosing `apply`, an existing label, needed no change to
`src/lawc/health/**` or `docs/health.md`. No column, setting, alert or migration was
added: `run.stats` already exists.

A run whose publish job kills the worker each time ends the same way. The sweep queues
the job (attempt 1), it dies; recover_stalled_jobs retries it (attempt 2), it dies and
is failed; the next sweep queues it again, and it quarantines the run.

**Counted and logged.** Each run queued: a warning `its publish died; queued to publish
it again`, and `lawc_runs_dead_publishes_total{source}` (new counter, no alert). Each
republish: a warning with the attempt number. Each cap reached: an error.

**By hand.** `lawc publish <run_id>` does the same as the job without a cap: a person
decided. It exists because a hand run on a host with no worker, the incident itself,
has nothing to sweep it. Exit codes are 0 published, 2 unknown or not waiting, 3 busy.

## 5. After the gate (round 1)

The gate found acceptance met. The coordinator required two changes before merge,
because backfills will run while merges deploy.

**A deploy is not a death.** The attempt was committed before `publish_run`. A SIGTERM
whose grace ran out mid-republish cancelled the job with the attempt counted, so three
deploys during one long republish would quarantine a healthy run as "died 3 times". Now
`republish_run` catches `asyncio.CancelledError` around `publish_run`, and only that.
It restores the count as it was, in a transaction of its own, under
`asyncio.shield` so a second cancel cannot cut it short, and only while the run is still
unjudged. Then it re-raises. A killed process never reaches that handler, so a real
death still counts. Any other exception still counts too: a transaction that fails
every time should reach the cap.

**Retention and the sweep agree.** `prune_staged_items` deletes the staged items of a
never-judged run that finished before the retention cutoff, batch by batch. The sweep
had no age limit, so it could republish a run whose items were being deleted.

- One cutoff for both: `staging_cutoff(retention)` on `run.finished_at`, in
  `lawc.pipeline.staging`, with `staging_retention(settings)`. The retention job deletes
  `finished_at < cutoff`. The sweep only finds `finished_at >= cutoff`, and
  `republish_run` (the job and `lawc publish`) refuses the rest (`expired`).
- One race was left. Streaming reads committed rows one query at a time, so a republish
  that started just inside the retention could still have its rows pruned under it once
  the cutoff passed. The retention job now deletes nothing of a source whose run lock is
  held. It reads the same `pg_locks` expression as the sweep (`run_lock_held`), and
  `republish_run` checks the age after taking the lock. So prune either acted on an
  earlier cutoff, before the lock was taken, and the run is already past the cutoff the
  republish then reads; or it sees the lock and skips the source.
- **Such a run is left alone, not quarantined.**
  - A scheduled or manual run's items are discovered again by later runs, which start
    from the last *published* run, so nothing is lost.
  - Quarantining it would make the source's verdict gauge show an old run over newer
    good ones: a false "run quarantined" alert. It would also keep a partial set of
    items.
  - It can only happen when no worker swept for the whole retention (the sweep acts
    within minutes). "Source stale" already covers that.
  - The exception is a backfill, which is not rediscovered. Whoever ran it saw it die,
    and `lawc publish` says to collect the window again.

## 6. The intermittent red suite (round 2)

After round 2 the full suite went red now and then (procrastinate-worker and webhook API
tests failing with psycopg `server closed the connection unexpectedly` at connect),
while main looked green. The cause is the machine, not W26, and main fails the same way:

- Postgres never refused a connection: no `too many clients`, no crash, and
  `max_connections` (100) was never near. The connections are closed by Docker Desktop's
  port forwarding on 15432 before Postgres answers.
- A churn script outside pytest (12 processes connecting and closing for 30 s) gets the
  same error on 53% of its connects. Errors start after about 20 s, at about 10,300
  sockets in TIME_WAIT on the host. So it is the number of connections closed in the
  last 30 s that counts (macOS TIME_WAIT is 2 × 15 s), not a burst.
- Every test engine is NullPool, so the suite alone closes 3,600 to 5,200 connections
  per 30 s at its peak, and nothing failed with a connection error in 10 full runs
  (4 of this tree, 3 of main c3a9f81, 3 of round 1 a1f865d). With three churn processes
  running beside it, both trees fail. main: 5 failed, 573 errors, 1,960 connection
  errors. This tree: 13 failed, 320 errors, 966 connection errors.
- So two suites at once, or any other churn on the host, tips a single run over. The red
  runs (21:15 to 21:27 UTC) fell in a busier window than any single run measured: up to
  158 database creations and drops per minute, against at most 131 for one suite. That
  points to overlapping load, without proving where it came from.

W26's new tests opened about 745 connections in all. The memory test opened 213 of them
because the shared harness stages each item on its own connection. It now uses one
pooled connection (8 in all), with the same measurement. The lasting fix is outside this
unit: pooled test engines, instead of NullPool, would cut the suite's churn about tenfold.
Until then, run one full suite at a time on a machine.

## 7. Scope notes

- Only `succeeded` runs count as dead. A `failed` run whose publish died stays
  unjudged: `failed` with verdict NULL is also how an abandoned run is closed, and
  publishing it would judge a partial run nobody meant to publish.
- `docs/collectors.md` §8 (the `lawc` command table) does not list `lawc publish` yet:
  the unit's footprint allowed §7 only. §7 and `docs/pipeline.md` §8 describe it.
  `docs/operations.md` (runbooks) is not changed, by the brief.
