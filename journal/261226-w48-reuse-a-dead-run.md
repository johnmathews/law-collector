# A dead backfill runs again from the files it stored

> Purpose: record why `lawc backfill --reuse-run` exists, what it reuses and what it never does, and what was measured.

## 1. Why

The EU backfill of acts in force died on 2026-12-26 after 98,592 documents and nearly five days. Its files were stored, and its rows in `staged_item` said which file belonged to which document. But it had no verdict, so nothing was published, and a plain rerun would have downloaded everything again. Its parsed documents could not be published as they were, because the old reader had cut the text of some pages (W47).

## 2. What was decided

- **An ordinary backfill, with another `fetch`.** Discovery, metadata, the completeness count, the health rules and publish are the ones every run has.
- **Files are reused, parsed documents never.** Every file goes through today's reader.
- **`source_modified` decides.** It must be there on both sides, and equal. So must the URL, the language and the `accept` header. The last one is the format: a document that fell back from Formex to XHTML is asked for in Formex again.
- **When in doubt, download.** A file that is missing, damaged, unreadable just now or fails the hash now declared is fetched, and counted by reason.
- **Unstaged files are not paired by their timestamps.** It would have saved about 7 hours of machine time once, for code that would never run again.
- **A source can declare that it never withdraws** (`emits_withdrawals = False`, eu_cellar only). A run that died has no withdrawal count, and that blocked every re-parse of the runs before it for good, run 7's 415 acts included. The Dutch sources keep the strict rule. A source that breaks its declaration fails the run.
- **A progress line every 1,000 documents.** The dead run had refused 6% of its files for five days and nothing showed it.

## 3. What was measured

100,028 EU documents went through the whole path in a 1 GiB container: 95,174 from stored files, 4,854 from a stand-in for the source. They were copies of 4,028 real files under new ids.

- **Memory:** 669 MB at the peak, on the largest files. The publish added nothing to it.
- **Disk:** 5.3 GB, of which 1.8 GB staged. Production's rows are about a fifth larger than the sample's, and Postgres may add up to 1 GB of write-ahead log, so the runbook says 8 GB. With 33 GB free, the dead run's rows can stay until after the publish. They take about 2 GB; the design had assumed 11 GB, which was the whole table.
- **The page that killed the run:** 130 MB, over the reader's limit since W47. It is now refused, at a peak of 421 MB, and counts as one failed document.

The sample left out files between 2 and 30 MB, and its 25 copies share one vocabulary, so the search index will be somewhat larger in production.


## 4. Found on the way

**The full suite can fail on a Mac with nothing wrong in the code.** Tests that need Postgres fail with `server closed the connection unexpectedly`, whichever are running at the time. A throwaway Postgres given nothing but connects showed the same: after about 10,600 connections in 34 seconds, Docker Desktop's port forwarding refused every new one, and Postgres logged nothing. Running the suite in parts, with more than a minute between them, stays under the limit. CI runs on Linux, without Docker Desktop.
