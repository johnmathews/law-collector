# W28: nl_bwb sweep yields same-date labels in label order

> Purpose: record why the backfill sweep now orders a regulation's toestanden, the design
> chosen, its memory cost, and the follow-up.

## 1. The bug

`NlBwbCollector._sweep` (route `sru-all`) yielded references in SRU record order, and SRU
sorts labels as text: `2026-05-01_10` can come before `2026-05-01_9`. Only same-date order
matters. Versions with different start dates apply correctly in any staged order. For two
versions of one date in one run, the one retrieved later (tie: staged later) becomes
current and the label is ignored ([pipeline §3](../docs/pipeline.md)). So `_9` could end
current instead of `_10`.

## 2. The fix

The sweep buffers the consecutive records of one regulation and yields them sorted by
`label_order` when the regulation changes or the records end. Nothing proves SRU returns a
regulation's records contiguously (the one recorded page is a `modified` query), so the
design is safe when they are split:

- the buffer flushes at 2,000 records (warning); later records of it are a split;
- per regulation and date the sweep keeps the highest sequence yielded. A label below it,
  arriving after a flush, is skipped (warning, counter), not re-yielded.
- withdrawals (`_deleted="true"`) are yielded in label order but never skipped or recorded:
  a tombstoned higher label is not current, so it must not hide a live lower one, and a
  late withdrawal must still be delivered;
- counters: `lawc_collector_sweep_split_regulations_total` (once per return) and
  `lawc_collector_sweep_stale_labels_skipped_total`, per `source`.

**Why skip rather than re-yield.** The first design re-yielded the date's highest label
at the end of the sweep, so it would be retrieved last. That re-stage is byte-identical
to what the run already stored, so the pipeline counts it `unchanged` and only moves
`retrieved_at`; it does not re-run the same-date rule, and the higher label would stay
history. Skipping the late lower label avoids the problem at the source, and that label
could never be current anyway (the pipeline's `stale` rule: a newer version with the same
start superseded it).

## 3. Memory

The map is `dict[bwb_id, dict[date, int]]`, capped at 250,000 entries (the corpus has about
149,000 versions). Measured with tracemalloc over synthetic ids: about 14.7 MB for 149,000
entries at about 8 dates per regulation, and about 46 MB in the worst case of one date per
regulation (149,000 regulations). Past the cap it logs an error once and stops recording.
Single-label dates are kept, since a lower label could still come back for them.

## 4. Follow-up

The pipeline could break same-date ties with a source sort key (the label's sequence), so
stage order stops mattering and this ordering becomes a belt-and-braces measure.
