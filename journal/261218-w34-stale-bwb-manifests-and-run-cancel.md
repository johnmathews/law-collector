# W34: stale BWB manifest entries, and cancelling a stopped backfill

> Purpose: record why law-collector now keeps a file whose declared hash and size are
> both stale, how many it accepts before a person looks, how a backfill stopped by hand
> is kept from publishing, and what the unit found about incidents and `lawc release`.

## 1. The problem

On 2026-12-18 nl_bwb's backfill window 1 (run 6) was refused 18,447 of 56,803 files for
a SHA-512 mismatch and was quarantined. A read-only sample of 50 refusals showed the
cause: for every one the manifest's `size` disagreed with the served file too
(served/declared 0.36 to 20.5, median 6.0), none had the declared size with another
hash, and each served the same bytes every time. Most files were last modified in
October 2017. The repository re-rendered them and never updated their manifest entries.

Separately, `docker stop` on run 6's one-off container did not stop its publish: the run
was left `succeeded` with no verdict, which is what W26's dead-publish sweep re-queues.

## 2. Decisions

The owner approved the proposal on 2026-12-18 ("lets do as you recommend"):

- **Both must disagree.** A declared hash and size that both differ from the body mean a
  stale record: keep the body as `unverified`. A body of the declared size with another
  hash still raises `HashMismatchError`, because that looks like corruption. A source
  that declares no size keeps the old rule.
  - Why not drop the check for nl_bwb: the same-size case is the one worth refusing, and
    the size costs nothing to read.
- **Unverified is not a failure.** It counts in `run.stats["unverified"]`, never in the
  fetch failures that quarantine a run.
- **Hold, never quarantine.** Over the limit the run is `held`, releasable with `lawc
  release`. Its text is what the source serves; only the record is stale.
- **Two limits, both 0.05:** `LAWC_HEALTH_UNVERIFIED_RATE_MAX` for daily runs and
  `LAWC_HEALTH_UNVERIFIED_RATE_MAX_BACKFILL` for backfills. The owner reviews held runs
  at the start and will raise the backfill limit (to 0.5, say) on the server while the
  Dutch backfill runs. Nothing in code or docs assumes that value.
- **Public.** `provenance.integrity` (`verified`, `unverified`, `none`) is in the API, so
  a client can filter or flag.
- **The incident is not closed by hand.** It should close as `healed` when nl_bwb next
  publishes (see section 4).

## 3. How it is built

- The fetch layer: `ExpectedDigests.size`, `verify_body` (also applied to a 304's stored
  bytes, so an unverified file stays unverified), `FetchResult.integrity` and `mismatch`.
- nl_bwb reads `<size>` from the manifest; `DocRef.size` carries it.
- The run puts the integrity record into `expression.metadata["integrity"]` after
  `parse` (`with_integrity`), so the staged document and the published expression's
  `source_metadata` keep it with no new column and no migration. `parse` stays pure.
  An expression whose source declares no hash gets no key, so the EU sources' rows do
  not change.
- `lawc_fetch_unverified_total{source}` and one Grafana panel.
- `lawc runs cancel <run id> [--reason]` (`lawc.runs.cancel`) marks the run `cancelled`
  under the source's run lock: the sweep, a publish job already queued and `lawc
  publish` take only `succeeded` runs with no verdict, so `jobs.py` needed no change.
  It exits 1 while the lock is held, as the plan asked, although other commands use 3
  for a busy source.

Footprint limits shaped two choices. The two limits live in `UnverifiedLimits` in
`lawc.health.checks`, read from the process's settings, not in `HealthThresholds`
(`thresholds.py` was outside the footprint). The new names are imported from
`lawc.fetch.result` and `lawc.fetch.fetcher`, not re-exported from `lawc.fetch`.

## 4. What `lawc release` does to an incident

It does not close it. `release_run` publishes and sets the health gauges only. An
incident heals only in `IncidentTracker.on_triage`, given a `publishable` decision, and
those come only from the worker's triage job, which the worker's health evaluator queues
when it judges a run. A run judged in a one-off container (`lawc run`, `lawc backfill`)
is not triaged either. So incident `20261218-9d859b` closes when a worker-run nl_bwb job
(`--defer`) is judged `publishable`, not when a held run is released.

The coordinator ruled option (a): `lawc release` now heals the source's active incident
through `IncidentTracker.on_triage` with a `publishable` decision, so the worker's rules
hold (an investigating incident is left alone; a stale one goes to `unhealed` first). The
heal sits in the CLI's `_release`, not in `release_run`, so any new caller of
`release_run` must heal too. After the gate (round 1), a release leaves open an incident
whose last run is newer than the released run, and prints `left_open` with that run.

## 5. Rolling back

Before rolling back past W34, release or cancel every held run and let any running
publish finish: staged document references now carry `size`, and `DocRef` forbids extra
fields, so an older image fails on items W34 staged with `StagedItemError`.
