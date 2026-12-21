# nl_bwb switched on after its backfill

> Purpose: record when and why the daily collection of Dutch consolidated legislation was switched on, and what to watch in its first days.

## 1. Decision

The owner said yes on 2026-12-21 to switching nl_bwb on (`enabled = true`), once run 14, the last backfill window, was released. nl_op and eu_cellar stay off until their own backfills are published, each with its own pull request.

## 2. Why now

- **The backfill is published.** Four windows (runs 9, 11, 12 and 14) put every version of every regulation in the database: 47,177 regulations. The hold rule now measures a day's changes against the whole collection, so an ordinary day stays far under the 10% change threshold.
- **Each window was reviewed.** Every one was held because most of its files are *unverified* (the manifest describes a file the repository re-rendered in 2016 or 2017; [nl_bwb §4.1](../docs/sources/nl-bwb.md#41-stale-manifest-entries)). The owner released each after reading a sample review. No window had a parse failure.
- **Daily runs should not be held for it.** A daily run reads only the toestanden that changed, whose manifest entries are fresh. Hand run 1 met 1 unverified file in 1,022, so the daily limit stays at 5%.

## 3. The first days

- **Catch-up.** A scheduled run discovers from the last successful run that is not a backfill, less 48 hours. That is hand run 1, started on 2026-12-16 at 19:11 UTC, so the first run rereads from 2026-12-14 at 19:11 UTC (about seven and a half days, run at 06:30 CET on 2026-12-22) and picks up what changed while the windows ran.
- **The stale alert.** The last-good gauge is run 14's finish, 2026-12-21 13:29 CET, and the alert fires after 36 hours. If the image reaches the worker after 06:30 CET on 2026-12-22, start the first run by hand (`lawc run nl_bwb --defer`); without that run the alert fires at 01:29 CET on 2026-12-23, before the 06:30 run.
- **The volume band.** `volume_max` (5,000) is only noted, never a hold. So the catch-up and the peak around 1 January cannot hold a run for volume alone.

## 4. Also

- The windows refused 14 versions: each a file of the declared size with another hash. The two that a later window asked for again failed again with the same hashes, so the daily runs will keep refusing them. A small change to the integrity rule for that case is on the follow-up list. They are at most 0.02% of a run and don't block the switch-on.
