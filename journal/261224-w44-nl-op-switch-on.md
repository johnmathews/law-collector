# W44: nl_op collects daily

> Purpose: record why nl_op needed a hand run before its schedule was switched on, what that run found, and what the switch-on changes.

## 1. What was decided

nl_op's backfill was published by 2026-12-24: four windows of `dt.modified` days from 2024-09-17 to 2026-12-21, read again from their raw files after W40 and W43 (runs 26 to 29), 86,928 publications in all (`docs/sources/nl-op.md` §4.1).

A survey before the switch-on found a gap. The schedule takes its first `since` from the last publishable run that is **not** a backfill, less the 48-hour overlap, and with none it reads only `initial_lookback_days` (2). Every publishable nl_op run so far was a backfill or a re-read (kind `backfill`), and hand run 3 had been quarantined. A first scheduled run on day D would have read from D−2, so what changed from 2026-12-22 to D−3 would never have been collected. That includes withdrawals, which the backfill's SRU route never sees.

nl_bwb did not have this gap: its hand run 1, before the backfill, was publishable and anchored its first scheduled run.

The owner chose (John, 2026-12-24) "From 21 Dec, then enable": one hand run with an explicit `since` of the backfill's last day, then `enabled = true`. The other option, a gap backfill from 2026-12-22, would have read SRU only: no withdrawals, and no anchor for the schedule.

## 2. The catch-up run

Both attempts ran `lawc run nl_op --since 2026-12-21T00:00:00+01:00` on the image of `main` at `3ae1b22`.

- **Run 31** (route `events`, 09:39 CET) failed in discovery four minutes in. The repository's SRU answered `504` to the 2026-12-23 slice after the fetch layer's three attempts, and nothing was staged. Two explain requests at 09:44 CET timed out with no answer: SRU was down, and nothing was blocking the collector.
- **Run 32** (route `event-files`, 10:45 to 11:11 CET). An explain request at 10:45 CET still answered `500`, so the coordinator's fallback ran: event files only, which carry new publications and withdrawals. It read 1,250 documents, parsed 1,249 and refused 1 (a `wijzigactie="verwijder"`, as in the backfill). There was no undeclared schema and no change to a published version. It was publishable and published 811 new works, with 394 unchanged and 44 metadata updates: 87,739 works.

As a publishable `manual` run, run 32 is the anchor. The first scheduled run (06:45 CET on 2026-12-25) reads from its start less 48 hours, 2026-12-22 10:45 CET. It also sets the last-good gauge the worker restores at start, so the stale alert (36 hours, 23:11 CET on 2026-12-25) cannot fire before that first run.

**The blind spot.** `event-files` misses a change to the metadata alone. Such a change between 2026-12-21 00:00 and 2026-12-22 10:45 CET is not collected until the record changes again.

**Withdrawals not applied.** The event files listed 298 Staatscourant publications as last `Verwijderd`, 274 of them already published. Each one's XML answered `204`, and the withdrawal check confirms a withdrawal only on `404` or `410`, so all 298 were skipped as `withdrawal_check_failed` and none was withdrawn. Those 274 works are still served.

## 3. What changed

- `src/lawc/collectors/nl_op/source.toml`: `enabled = true`; the comment above it now records the backfill instead of the instruction to run one.
- `tests/collectors/nl_op/test_op_source_config.py` pins `enabled = true` and the schedule (06:45 Europe/Amsterdam, 48-hour overlap, 2-day initial lookback). `tests/collectors/nl_bwb/test_bwb_source_config.py` now pins nl_bwb and nl_op as the enabled sources.
- `docs/sources/nl-op.md` §4.1 records the backfill, the catch-up run, the switch-on and the stale-alert timing.
- `docs/sources/README.md`: the sources table, and a note in §5 step 1. After a backfill, the hand run takes `--since` set to the backfill's last day, and any re-reads come first.

## 4. Follow-ups

- Watch the first seven daily runs (README §5 step 4) against the event files' own counts.
- Decide how nl_op treats a removed publication's XML that answers `204` (section 2): the 274 works stay served until a run confirms their withdrawal.
- eu_cellar needs the same anchor before its own switch-on, unless it already has a publishable run that is not a backfill.
