# W42: the worker restores the verdict gauges at start

> Purpose: record why a restarted worker now sets `lawc_health_run_verdict` from the
> database, which run it reads, and what it leaves alone.

## 1. What was wrong

- The quarantine, held and blocked alerts read `lawc_health_run_verdict`. That gauge lives
  in the worker process, and the worker restored only the last-good gauge at start (W18).
- Every merge to `main` rolls the worker. After the roll of 2026-12-22 at 19:41 CET,
  Prometheus held no verdict series for any source.
- Every rule has `noDataState: OK`, so a firing per-source alert whose series vanishes is
  resolved by Grafana: a false all-clear until the source is judged again (a day for a
  daily source). During W21's soak, a merge would hide the injected fault's alert.
- Found while checking why the failed one-off backfill of nl_op (run 23) raised no
  incident or alert. That part is by design (health §9), but the docs did not say that no
  Pushover notification follows either.

## 2. What changed

- `lawc.health.restore_verdicts(session_factory, sources)` sets the verdict gauge of each
  enabled source from its latest judged run. The worker calls it at start, right after the
  last-good restore (`restore_verdict_gauges`). A failure is logged
  (`verdict gauge not restored`) and the worker starts anyway.
- "Latest judged" means the run with the highest id and a stored verdict, of any kind.
  - The database cannot tell a worker run from an inline one: a backfill can be either.
    So "only runs the worker judged" was not possible.
  - Of any kind also matches the gauge's own help text.
  - Runs of one source are serialised by its lock, so id order is normally judging
    order. The exception is the dead-publish recovery: the stalled run job's retry (a
    newer id) can be judged before `republish_run` judges the dead, older run. The newer
    run wins then, which is what the newest data says. Storing a judged-at time would
    remove the exception; the coordinator filed it as a follow-up.
  - A failed run is stored `quarantined` and counts. A released run is stored
    `publishable`.
- The restore also records which run the gauge shows (`_shown`), as every in-worker
  judgement does. `lawc release` runs in the CLI process, so it never reads the worker's
  `_shown`: a release reaches the worker's gauge at the source's next judgement, or at
  the worker's next start, which then restores `publishable`.
- Only the verdict is restored. Volume, baseline, changes and last-run hold what the
  evaluator measured and when, which is not stored; their panels stay empty until the
  next judged run. No alert reads them.
- Docs: health §7.1 (restored at start) and §9, and operations §long backfills (a one-off
  backfill raises neither an incident nor a Pushover notification).

## 3. Left for later

- A timer that exports the latest stored verdict for every source from the database
  would also cover runs outside the worker, such as one-off backfills. The coordinator
  files it as a follow-up.
