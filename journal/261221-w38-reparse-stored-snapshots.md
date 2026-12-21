# W38: re-parse a run's parse failures from stored raw files

> Purpose: record why `lawc reparse` exists, the decisions in its design and what it does not do.

## 1. The problem

eu_cellar's run 7 (the OJ backfill of 2024-12-16 to 2026-12-16) failed to parse 415 Official Journal documents. W36 fixed the parser. A rerun cannot target 415 documents: it requests the whole window again, about 73,500 documents and 147,000 requests, the volume that came before the WAF block of 2026-12-19. Run 7's stats keep only its first 50 failures (`MAX_FAILED_DOCUMENTS`), but every raw file is in Garage.

## 2. Decisions

- **Zero EU requests.** The owner chose on 2026-12-21: the in-force runs first, and the 415 from the stored files, with no request to CELLAR. So no fallback to a live fetch exists, even for one document.
- **Replay discovery instead of storing refs.** `parse` needs the reference's hints (the SPARQL metadata), and no table keeps the reference of a failed document. Every SPARQL answer run 7 used is stored, and the OJ-by-date queries depend only on the window, so replaying run 7's discovery against them rebuilds the same references. `StoredResponses`, an httpx transport with no network code, answers each GET from `fetch_state` and the blob store and refuses anything else. A second discovery path beside `SourceHttp` would have been larger and untested.
- **A new run through the normal pipeline.** The re-parse is a `backfill` run with run N's route and window, through `run_pipeline`: staged, judged by the health rules and the hold, published only if publishable. Nothing bypasses them. No migration: `run.kind` stays `backfill`, and `stats.reparse_of` marks it.
- **Published rows decide what is a failure.** The wrapper yields only references whose `expression_native_id` the source has no expression for. `staged_item` is not used: the retention job deletes run 7's around 31 December.
- **Pairing by OJ key.** `fetch_state` keeps one language a URL (eu_cellar negotiates four languages on one URL), so it cannot pair files. Formex member names carry series, year, number and language (`L_202601695NL...`), and the reference carries the same act in `oj_reference` and its language. The survey matched 300 of 300 sampled parsed run 7 documents. The key lives on the eu_cellar collector behind a `typing.Protocol` in `lawc.runs.reparse`, so `collectors/base.py` and the other sources stay as they are.
- **Hashes first, from now on.** `_Tally` keeps `(expression_native_id, raw_sha256)` for up to 10,000 parse failures in `stats.failed_snapshots`, so a later re-parse pairs by hash and needs no key.
- **Never silent.** No stored file, or two, is a counted `snapshot_missing` or `snapshot_ambiguous` failure, named in `failed_documents` and `stats.reparse.unpaired`. Health counts both as fetch failures (`lawc.health.signals.FETCH_STAGES`), so a re-parse that finds few files is quarantined like a run that fetched few. A discovery answer stored after run N finished is used, and counted and named in `stats.reparse.discovery_newer_than_run`.
- **Nothing about the source changes** (gate conditions 1 and 3). A re-parse writes no `fetch_state` (its stored bodies have no fresh validators, and future conditional requests must not change), stores no blob and no `raw_snapshot` row, and counts its fetches in a private Prometheus registry: `lawc_fetch_*` on `/metrics` never shows them as requests to `publications.europa.eu`. Not counting was chosen over a distinct label: no request was made, and a new label value would add a series to every dashboard query for nothing.
- **No pacing on stored answers.** Discovery runs on a virtual clock (`ManualClock`): there is no host to be polite to, so run 7's 525 replayed requests take seconds, not 18 minutes under the lock. Real runs keep the real clock; only `reparse_run` sets it.

## 3. Also

- eu_cellar `SECONDS_PER_DOCUMENT` 2.3 to 4.1: run 15 took 517 s for 125 documents at 0.5 requests a second. The size table in `docs/sources/eu-cellar.md` §4.1 is recomputed (the three scoped runs: 14.0 days, not 7.9).
- A backfill started without `--route` records the source's primary route, which may not backfill. The re-parse then uses the collector's default backfill route, as run N did.

## 4. Not done here

- The VM step: re-parse run 7 on the home server once eu_cellar's run lock is free (after run 16, about 2026-12-28), and report how many of the 415 publish.
- Collector-level counters that discovery moves (`lawc_collector_skipped_items_total`) count again during a re-parse. They are not requests.
- A re-parse of a held or quarantined run is possible but not useful: its parsed documents are not published, and their files are referred to by staged items, so they come out `snapshot_missing`. Release or rerun such a run instead.
