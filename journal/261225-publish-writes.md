# Publishing writes 65% less to disk

> Purpose: record why publishing wore the home server's NVMe, what was changed (issue #81), and how the saving was measured.

## 1. What happened

The home server's NVMe write alert (over 350 GB in 24 hours) fired on 2026-12-24. The largest writer was law-collector's Postgres. Publishing runs 28 and 29 (46,282 documents) had written 42.3 GB in an hour, into a database of 21 GB. The disk is healthy, so this is about wear.

The full-text index is 732 MB and Postgres's cache is 128 MB. With the default settings, new entries were merged into the index in 4 MB batches, and each batch rewrote pages all over it.

## 2. What was decided

- **Raise `gin_pending_list_limit` and `work_mem` to 64 MB, only in the transactions that apply a run.** A benchmark showed that both are needed.
- **Merge the pending list right after the commit,** so searches are slower only while a run publishes. This also happens after a run that was rolled back, because its entries stay in the list.
- **A merge that fails is logged, never raised.** The run's outcome is stored by then.
- **Leave `shared_buffers`, `max_wal_size` and `wal_compression` alone.** A larger cache needs a larger container limit, and memory is tight on the VM. The other two gained little.

## 3. What was measured

- **Searches.** With a full 64 MB list a search took 18 to 23 ms (median), against 1 ms with a 4 MB list. The API allows a query 5 s. The merge took 3 s.
- **Writes, on real data.** Run 28 (18,258 documents) was published by the old and the new code from identical copies of a scratch database, built from production's published tables with run 28's own documents removed:

| | Before | After |
| --- | --- | --- |
| Table and index pages written | 13.5 GB | 3.7 GB |
| Write-ahead log | 3.3 GB | 2.2 GB |
| Total per document | 0.92 MB | 0.32 MB |
| Bytes the container wrote to disk | 12.8 GB | 4.1 GB |
| Time | 345 s | 299 s |

- The old code's 0.92 MB per document matches production's 0.91 MB, so the copy behaves like production.
- The benchmark had promised 81%. Production has more tables and indexes, which these settings do not help, the 278 MB unique index on the text hash among them.
- The copy held public legal text and run records only (no accounts, keys or webhooks), and was deleted afterwards.

## 4. Still to come

- The EU backfill (run 16) publishes on an older image, so it gains nothing. The write alert may fire once more then.
- Issue #82: a run rejected on its own statistics is still written in full, then rolled back.
