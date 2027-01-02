# Pipeline: staging, verdicts, versions, change events and tombstones

**Status:** active. **Last updated:** 2027-01-02. **Last verified:** 2027-01-02 ([amendments](../tests/pipeline/test_effects.py), [state](../tests/pipeline/test_apply_state.py), [first seen](../tests/pipeline/test_apply_first_seen.py), [reader](../tests/pipeline/test_read_again.py)); before ([marks](../tests/health/test_health_triage.py), [left out](../tests/pipeline/test_apply_unstated.py), [holds](../tests/pipeline/test_verdicts.py), [e2e](../tests/e2e/test_no_false_changes.py)). **Covers:** `src/lawc/pipeline/**`, `src/lawc/db/models/staging.py`. **Supersedes:** none.

> Purpose
>
> How a run's parsed documents become published versions, provisions and change
> events, and what stops a broken run from publishing anything. Read it before
> changing what counts as a change, writing a health evaluator (W10), or reading the
> change feed (W14, W15). The tables are in [the data model](data-model.md); the runs
> that feed the pipeline are in [the collector framework](collectors.md). Why changes
> are decided by a hash: [ADR-0007](adr/0007-change-detection-content-hash.md).

## 1. Stage, judge, publish

A run never publishes while it runs. Every scheduled run, `lawc run` and `lawc
backfill` goes through `lawc.pipeline.run_pipeline`. Only the runs of a source that keeps daily copies and
publishes nothing do not: they are never staged or judged
([collectors §6.6](collectors.md#66-keeping-daily-copies-without-publishing-collect_only)). The steps are:

1. **Stage.** `run_source` hands each parsed document and each withdrawal to
   `StagingSink`, which writes one `staged_item` row per item, in order, in its own
   short transaction. Nothing else is written.
2. **Judge.** When the run ends, `publish_run` opens one transaction and takes the run's
   row (`FOR UPDATE`) and the source's publish lock. It first asks the **verdict
   provider** whether the run's own statistics are enough to reject it (section 2.1). If
   they are, nothing is applied. Otherwise it applies every staged item, in order, inside
   a savepoint, which computes the run's change set against the state published at that
   moment, and asks the provider for the verdict. A `publishable` run that would make more
   documents of a new source public than its first batch may have is `held` all the same
   (section 2.2).
3. **Publish or discard.** For `publishable` it keeps the savepoint's writes, writes
   the verdict, and only then appends the change events, at the end of the
   transaction. For any other verdict it rolls the savepoint back and writes only the
   verdict, its reason and the change summary. Either way the staged rows stay.

Because the change set is computed at publish time, a held run released days later is
compared with the state current then, never with a diff computed before another run
published.

**What staging refuses.** One document never ends a run (W54). It counts as failed at
`invalid_document`, with the reason, and the run goes on, when:

- **Postgres refuses its row:** bad data (SQLSTATE class 22), such as a NUL character or half
  a surrogate pair, or a limit of its own (class 54);
- **the publish could not store it**, which would quarantine the whole run after its last
  document: an id, type or path over 2,000 bytes, more than 5,000 provisions or aliases, or
  a provision too large for the full-text index. The publish looks provisions up in one
  statement, and Postgres runs out of stack at about 7,250 (our largest document has 2,561).
  The index holds 1 MB of different words and their places. Provisions of 100,000
  characters and more are tried with the function the publish uses, and the reason names
  the provision and the size.

The reason holds the database's message without the values it quotes, because a document may
name private people. So does the `error` of a run that a database error ended.

A withdrawal the database refuses **ends the run**: published without it, the withdrawn text
would stay public. Only its note is mended first, with U+FFFD for a character Postgres
cannot store.

Every other error of the database ends the run: a lost connection, a full disk, no memory.
That also holds during a download, which reads and writes `fetch_state`. The run can then be
reused ([collectors §6.3](collectors.md#63-running-a-dead-backfill-again-with-its-files---reuse-run)).

**What staging keeps.** Each `staged_item` holds the `DocRef` as JSON, the raw
snapshot's SHA-256 (a foreign key into `raw_snapshot`, so the bytes stay in Garage),
and for documents the `NormalizedDocument` exactly as `parse` returned it. Its
`created_at` is when the run staged it, stamped by `StagingSink` with the wall clock
the fetch layer stamps `retrieved_at` with, so the two compare (section 7).

- *Why the parsed document, not only the raw reference:* the verdict judges what this
  run parsed. Publishing a re-parse with a newer parser would publish text nobody
  judged, so publish reads the stored JSON and never calls the collector.
- *Why the raw reference as well:* a quarantined run can be reprocessed after a parser
  fix from the same bytes.
- *Cost:* provision text is stored twice, once in staging and once in
  `provision_version`. A daily run is small. A large backfill adds gigabytes, so
  the worker's hourly retention job deletes staging rows of finished runs after
  `LAWC_WORKER_STAGED_ITEM_RETENTION_DAYS` ([operations](operations.md)).

**After the publish** `run_pipeline` compares the source's open texts with their files again, unless the
run is a backfill, for at most three minutes and outside the source's run lock
([health §9](health.md#9-does-our-text-say-the-same-as-the-file)). A fault or a stop there changes
nothing about the run: it is published and its job ends as done.

**The code.** `lawc.pipeline` holds `normalize` (section 4), `align` (section 5),
`staging` (`StagingSink`, `stream_staged`, `load_staged`), `verdicts` (section 2),
`batch` (section 2.2),
`apply` (the rules of section 3), `publish` (`publish_run`, `release_run`,
`quarantine_unpublished`, `takedown`), `service` (`run_pipeline`, `published_since`,
`republish_run`) and `errors`. Scheduled and queued jobs (`lawc.runs.jobs`) and `lawc
run` and `lawc backfill` call `run_pipeline`.

### 1.1 Publishing in bounded memory

A publish holds one staged document at a time, however large the run (W26). On
2026-12-16 a 2-day `nl_bwb` run (990 law versions, 361,829 provisions) was OOM-killed
in a 1 GiB container while publishing: the whole run's staged documents were read into
one list first. Now:

- `stream_staged` reads the run's rows by keyset, one at a time (the next `id` after
  the last, on the `(run_id, id)` index), as plain columns rather than ORM objects, and
  turns each into its `StagedDocument` before the next is read.
- `Applier.apply` flushes each item's rows before the next item. SQLAlchemy's identity
  map holds flushed, unmodified objects weakly, so an applied item's works, expressions
  and provision versions are freed once the applier lets go of them. Between items the
  applier keeps no ORM object, only ids (`_fresh`, `_created`, `_created_in`), the
  run's date, the `ChangeSummary` counts and work ids, and the pending events.
- It is still one transaction with the same savepoint: a run publishes all or nothing,
  and an item that cannot be applied still quarantines the run.

What still grows with the run is that small per-change state, and the pending events
above all. Each holds ids and a `details` dict, never provision text: up to 2.3 kB per
provision event (measured on 2026-12-31), one `added` per new work, and one event per changed
provision of a new version. A daily run's few thousand events are a few MB. A backfill
whose window holds many versions of each work emits one event per changed provision of
every version, so collect a large history in windows: a million events would take
about 2.3 GB. `tests/pipeline/test_publish_memory.py` publishes runs of 8 and 80 documents,
each with 40 provisions of 1.5 kB, and compares the heap's peaks (tracemalloc): before
W26 they were 1.41 MB and 8.26 MB; now they are 0.78 MB and 0.87 MB.

### 1.2 Publishing with few disk writes

The full-text index on provision text (`ix_provision_version_text_search`) is several
times larger than Postgres's cache: 732 MB against 128 MB on 2026-12-24. Each provision
adds an entry for every distinct word in it, all over the index. Postgres first collects
new entries in the index's *pending list* and merges them when the list is full. With
Postgres's defaults (a 4 MB list, merged with 4 MB of `work_mem`) a large run rewrote the
same index pages many times, and wrote up to 42 GB to the home server's disk in an hour
(issue #81). So:

- **Two settings are raised to 64 MB for the transaction that applies a run**
  (`WRITE_SETTINGS` in `lawc.pipeline.publish`): `gin_pending_list_limit` and `work_mem`.
  `publish_run` (which `republish_run` uses) and `release_run` set them with
  `set_config(..., true)`, so they end with the transaction. Every other connection keeps
  the defaults, the API's included. Both are needed: in a benchmark the larger list alone
  saved 1% and `work_mem` alone 41%, together 81%.
- **The list is merged right after that transaction ends** (`gin_clean_pending_list`, in a
  transaction of its own), whether the run was published, held or could not be applied: a
  rollback leaves its entries in the list. If the merge fails, the verdict stands and a
  warning is logged. Then, and when the process dies while publishing, autovacuum merges
  the list later.
- **Searches slow down a little while a large run publishes,** because every search reads
  the whole list, uncommitted entries included. With a full 64 MB list a search took 18
  to 23 ms (median), against 1 ms with a 4 MB list and under 1 ms after the merge, which
  took 3 s. Measured on 2026-12-24 in a scratch Postgres with production's cache size.

**Measured** on 2026-12-25 with production's own data: run 28 (18,258 gazette documents)
published by the old and by the new code, from identical copies of a scratch database with
production's tables and memory settings.

| | Before | After |
| --- | --- | --- |
| Table and index pages written | 13.5 GB | 3.7 GB |
| Write-ahead log | 3.3 GB | 2.2 GB |
| Total per published document | 0.92 MB | 0.32 MB (65% less) |
| Time | 345 s | 299 s |

Production's figure before the change was the same: 42.3 GB for the 46,282 documents of
runs 28 and 29, or 0.91 MB each. The saving is smaller than the benchmark's because a
publish also writes the tables and their other indexes, which these settings do not help.

## 2. Verdicts

A verdict provider is anything with `async judge(review: RunReview) -> Verdict`
(`lawc.pipeline.verdicts.VerdictProvider`). `RunReview` carries:

| Field | Holds |
| --- | --- |
| `run` | the run's facts: id, source, kind, status, error, counts, `stats` |
| `config` | the source's `SourceConfig` (`health.change_threshold` among it) |
| `changes` | the `ChangeSummary` (section 6) the run would publish |
| `session` | the publish transaction's session, for reads such as a 28-day baseline |
| `over_batch` | the numbers, when the run would pass the first batch of a new source (section 2.2), else None |

The pipeline's own provider, `DefaultVerdictProvider`, applies three rules in order. The first
rule that returns a verdict wins; if none does, the run is `publishable`.

| Rule | Function | Verdict |
| --- | --- | --- |
| The run did not succeed (status `failed`; a `cancelled` run is never judged, section 8) | `completion_rule` | `quarantined` |
| The run would make more documents of a new source public than its first batch may have (section 2.2) | `first_batch_rule` | `held` |
| The changed share is above `health.change_threshold`, or the run corrects published documents (`stats.corrects`, [collectors §6.4](collectors.md#64-correcting-published-documents-lawc-reparse---expressions)) | `hold_rule` | `held` |

**The changed share** is `works changed or withdrawn by the run / the source's works
published before the run`, and 0 when nothing was published yet. It is measured
against the whole collection because the sources discover only what changed: a share
of the run's own documents would be near 100% on every normal day, and every run would
be held. So the rule holds a run that touches an unusual part of the collection at once
(a mass withdrawal, a mass rewrite), and leaves an ordinary day alone. A broken parser
on an ordinary day is W10's to catch, with its null-rate and volume checks.

A work counts once however many of its documents changed (several languages, several
versions in one day). A work *changes* when the run changes text already published: a
new version whose provisions differ from its predecessor's, or an in-place correction.
A new work, or an expression with no predecessor (the first in a new language), is not
a change, so a gazette's daily run of new publications holds nothing, and neither does
a first backfill. Only works visible before the run count: a work the run creates is
never a change, even when the same run brings a second version of it (a new law and a
same-day amendment) or withdraws it, so the share never exceeds 100%. The share must be
strictly above the threshold to hold.

`lawc.pipeline.default_verdict_provider()`, which scheduled jobs, `lawc run` and
`lawc backfill` use, returns W10's health evaluator (`lawc.health.HealthEvaluator`,
[health checks](health.md)). It composes these rules with its own through
`first_verdict(...)`: `blocked` first, then `completion_rule`, then its health checks
(`quarantined`), then the rules that hold: `first_batch_rule`, its own for unverified
documents, and `hold_rule`. So a run is `held` only when no health check failed. `DefaultVerdictProvider` stays for tests and for running
these rules alone. A provider that raises, or a staged item that cannot be applied,
fails closed: the run is `quarantined` and the reason names the error.

`run.verdict`, `run.verdict_reason`, `run.changed_count` (documents that changed in text or in
state, plus withdrawals applied) and
`run.stats["publish"]` (the change summary) are written for every verdict, so a held
run shows what it would change. `run.stats["publish"]["computed"]` says whether the
summary covers the whole run. It is `false` for a run that was not applied, whose
counts are 0 because they are not known (`published_works` still is), and for one whose
apply failed part-way. Runs judged before this
was added on 2026-12-25 have no `computed`.

A verdict can also carry `marks`: what else the run's row must say, as keys of `run.stats`.
The publish writes them with the verdict. The health rules use them for short runs and for
starts ([health §4](health.md#4-did-the-run-get-everything)).

Metrics follow the stored verdict. After the transaction commits, and only then,
`publish_run` and `release_run` count the verdict (`lawc_pipeline_verdicts_total`) and
hand it to `lawc.health` (`record_judged`, `record_released`), which sets the
`lawc_health_*` gauges from it, a fail-closed `quarantined` included
([health checks §7.1](health.md#71-the-health-evaluators-metrics)). A transaction that
fails moves no metric.

### 2.1 Rejecting a run before it is applied

Applying a run writes all of it, and rolling it back does not take the disk writes back.
Four gazette runs quarantined for an undeclared schema version wrote about 73 GB for
nothing (issue #82). So a provider that also has `async screen(screening: RunScreening)
-> Verdict | None` (`lawc.pipeline.verdicts.ScreeningProvider`) is asked first:

- `RunScreening` is a `RunReview` without `changes`, so the type checker refuses a rule
  that needs the change summary.
- A verdict of `quarantined` or `blocked` is final: nothing is applied, `judge` is not
  asked, and the full-text index has nothing to merge.
- None means the run is applied and `judge` decides, as section 1 says.
- `screen` can only reject. Any other verdict, or an exception, quarantines the run.

The health evaluator screens with its first three rules ([health
§3](health.md#3-checks-and-the-order-of-the-rules)), and `DefaultVerdictProvider` with
`completion_rule`. A `held` run is still applied and rolled back, because its change
summary is what the owner reviews before `lawc release`. When a run is rejected here and
also has an item that cannot be applied, the verdict and reason are the rejecting rule's.

### 2.2 The first batch of a new source

An error of a new reader can be in every document. So a new source has at most `first_batch` public documents
(`source.toml`, 200 at most) until the owner has checked these and recorded a release
([operations §2.5](operations.md#25-the-first-batch-of-a-new-source)). `lawc.pipeline.batch` has the rule.

- **What counts:** the source's works that clients can see, after the run was applied and before anything is kept. So
  new works count, a withdrawn or taken-down one does not, and a restored one counts again. Versions and aliases add
  nothing. A work with the same law under another native id is another work. Each source counts alone.
- **Where it is checked:** in `publish_run` and in `release_run`, in the transaction that publishes and under the
  source's publish lock. Nothing else makes a work public, and a test keeps it so. `publish_run` checks after the
  verdict provider, whichever it is, so no provider can publish past the limit. `release_run` raises
  `ReleaseRefusedError`, and the run stays held.
- **The count is made at the publish.** So a run judged days ago is counted with what is public now, and two runs of one
  source that end together cannot each take the same room.
- **The limit is found by the source's key in the database** and is never above 200, whatever settings a run brings along.
- **Sources without a limit** are the three in `WITHOUT_FIRST_BATCH` (`nl_bwb`, `nl_op`, `eu_cellar`), which were public
  before the rule. A publish of theirs makes no extra query. A test pins the list.

A source that kept daily copies takes the batch out of its oldest copy, and reads that copy whole after the release
([collectors §6.7](collectors.md#67-reading-the-copies-later-lawc-read-copies)).

A held run is applied and rolled back, so a very large run over the limit writes much for nothing. Collect the batch with a
run of its own size.

## 3. Publishing a staged document

The pipeline writes through the models, not `Repository`, so it sees tombstoned rows
and never recreates them.

| The document's expression... | Then |
| --- | --- |
| belongs to a work the source withdrew, and was retrieved after the withdrawal was staged | the work is **restored** (section 7), then the document is applied by the rows below |
| belongs to a withdrawn work, or is itself withdrawn, in any other case | skipped (`skipped_withdrawn`) |
| matches a stored one that was retrieved later than this copy, or, in a correction ([collectors §6.4](collectors.md#64-correcting-published-documents-lawc-reparse---expressions)), one that a later run wrote | skipped (`stale`): an older observation never overwrites a newer one |
| matches a stored one, same provisions and metadata | only `retrieved_at` and `run_id` move to this later observation (`unchanged`) |
| matches a stored one, same provisions, other metadata or order, or another kind, extent, date or state of a provision | updated in place, no new expression (`metadata_updates`), and no event unless the version's own state changed (below) |
| matches a stored one, different provisions | corrected in place: links rewritten, metadata updated, provision events with `correction: true` |
| is new; a visible expression in its language starts later and is in force on the run's date | inserted as history, no event (`historical`) |
| is new; its predecessor has the same `valid_from`, is new in this run too, and was retrieved after this copy | inserted as history, no event (`historical`) |
| is new; its predecessor has the same `valid_from`, is new in this run too, and was retrieved no later | the predecessor becomes history (its pending events are dropped); this one takes its place, diffed against what the predecessor was diffed against |
| is new; its predecessor has the same `valid_from` and was retrieved after this copy | skipped (`stale`): a newer version with the same start superseded it |
| is new; no predecessor, and the work has no visible expression in its language | inserted; one `added` event (scope `work` for a new work, else `expression`) |
| is new, and has a predecessor | inserted; one event per provision that differs from the predecessor's |

A skipped document changes nothing of the law, its work's fields and aliases included. Only its
list of amendments has a rule of its own (below). A document stored as history adds its aliases but leaves the work's fields (type,
jurisdiction, metadata) alone: they follow the current text, not an old version's.

- **What the source left out stays (W78).** A source whose answers are incomplete for a time (only
  eu_cellar) names the fields that an answer left out (`NormalizedDocument.unstated`). The published
  value of such a field is kept, maps and lists are joined with the new values first, and a document
  that differs in nothing else is `unchanged`. So there is no event for it. `stats.publish.kept` counts
  the documents per field, and `kept_works` the works. `lost` counts, for every source, what the new
  document no longer has: an entry of a metadata list, a metadata field, an end date that went away or
  moved to a later day, and the law's type. It does not count the other columns, such as the title.
  Three fields have a rule of their own. The earlier `published_on` stays, and `valid_from` follows it.
  A text (`expression.text`) stays when the new one was read from another format, with all that says
  which file it came from, `retrieved_at` included. So a newer text still replaces it, whenever it is
  published. `kept_texts` names up to 1,000 such documents, for the look-back. An end that does not fit the final start is not stored. The price: a value that the source really takes away stays until a
  person removes it. The other sources name nothing, so there a missing value is removed.
- **Matching.** By `(work, language, native_id)`, and for a `first_seen` text also by the time of the
  reading (below). An expression without a native id
  is matched by `(work, language, valid_from)`, so collectors should set version ids.
- **Predecessor.** The visible expression of the work in the same language with the
  latest `valid_from` on or before the new one's, then the latest `observed_at`, then
  the highest id: the version the new one replaces at its start. When the predecessor
  starts on the same day and was retrieved later than the incoming copy (a held run
  released after a newer version published), the incoming one is stale: diffing it
  would report the newer text being reverted.
- **History.** The feed reports changes to the current text. A new version that starts
  before a visible one in its language that is **in force on the run's date** changes
  nothing current, so it is stored without an event (`historical`) and as-of reads
  serve it for its dates: a backfilled 2018 version when 2015 and 2024 are stored, a
  2010 version when 2015 is the oldest, or a consolidation CELLAR re-ingests after a
  newer one. Diffing the 2018 version against 2015 would report changes that 2024
  already superseded. A later version not yet in force does not count: when 2024 is in
  force and a consolidation of 2027-08-13 is already stored (EU and BWB publish future
  versions), a version in force on 2026-12-20 that arrives on 2026-12-15 is a change
  due in five days, so it is diffed against 2024 and announced. The run's date is the
  day the run started (`run.started_at`) in the source's time zone, its schedule's
  `timezone` in `source.toml` (`apply.source_zone`; UTC for a source outside
  `lawc.collectors`, such as the test-only toy source). Versions inserted by the same
  run never make a version history (see the next point).
- **A run's new versions of one work, in any staged order.** The result is that of
  applying them by start date, then retrieval time, then staged order: staging 2018
  then 2024, or 2024 then 2018, both announce 2018 against what preceded it and 2024
  against 2018. When an earlier version arrives after a later one of the same run that
  was diffed against what precedes the earlier one, the later one's pending events and
  counts are taken back, the earlier one is announced, and the later one is diffed
  again, against the earlier one (the later one keeps a new work's `added` only if
  nothing precedes it; otherwise the earlier one takes it). The pending events of the
  run's later versions in the language move after the earlier one's, so the feed lists
  them by start date.
- **A reader that changed** (W86). A new version is read by today's reader, the published one
  before it perhaps by an older one. Not every difference is then a change of the law. So
  staging reads the file of the version before again and keeps what it found with the staged
  document (`before`; `lawc.pipeline.read_again`): one hash of the whole published text, and the
  paths that did not change, those that did and those that the law took away. A difference that the
  second reading has already gets `correction: true`. One that it does not have, or has only in
  part, stays a change. So does one where nobody can say whether the law or the reader made it, and
  every difference when the file cannot be read again or gives no text. A removal is a change
  only when the law took the provision away or no other event tells what it did.
  `stats.read_again` counts what is unclear or unread, and what the law changed to words that were
  published already (`already_shown`), which has no event. When the published text changed after staging, the second reading is not used. It works for
  a source whose collector has `stored_provisions` (`eu_cellar`), in every kind of run.
- **Two versions of one date in one run** (BWB's `_0` and its correction `_1`): the
  newer, retrieved later (on a tie, staged later), is the current one and is diffed
  against the version current before the run; the older is history. Staged order does
  not change the result: if the older comes second it is history at once; if it came
  first, its pending events and counts are dropped when the newer one arrives, and the
  newer one is diffed against what the older one was diffed against (or is the work's
  `added`, for a new work).
- **The source's mark on a version** (`state`, W10), such as `no_longer_current`. One `state_changed`
  event tells that a published version got another state in place, also one that is not the newest,
  or that a new current version has another state than the version before it. The latter follows
  the new version's provision events, and is taken back and made again with them. The work counts for the
  hold rule, so a fault that marks a whole source is held. There is no such event for a first
  version (its `added` says the state), for history, in a correction
  ([collectors §6.4](collectors.md#64-correcting-published-documents-lawc-reparse---expressions)),
  for another `state_since` alone, or when the file is the one we had: then only our reader changed.
- **A source that publishes only its current text** (`first_seen`, W10; `lawc.pipeline.first_seen`).
  Publishing dates its versions. A version starts on the day on which it was first read, and keeps
  that start. A new one ends every earlier version of the language that is still open then.
  Two versions of one day are both open until a version of a later day ends them; reads give the one
  observed last. A copy that is published late gets its end as well: the start of the next version. It is then
  history without an event, also when its run waited and no later version was public on the day of that run, and
  when the later version is hidden.
  - **A text that comes back is a new version.** The source gives A, B and A again. The second A has
    the id of the first, so publishing adds a number: `<id>~2`, then `~3`. The feed tells it as
    a change from B. A reading belongs to the version of its own time, found by `observed_at` and
    `retrieved_at`, never by its id alone.
  - **An outdated copy is `stale`**: one from between two readings of a single version, and one with the text
    of the version that follows it.
  - **A text that was taken down stays down.** It is `skipped_withdrawn` and gets no number. When the source
    goes back to it, the version before it ends on that day, and nothing is in force until the source shows
    another text. That one is a new version, also with a text that was there before. A reading of a taken-down text
    that comes before a held run is released leaves no trace, so the released text is in force until the next reading.
  - **A text that the source withdrew and shows again** is a new version too (`<id>~2`), with an `added` event.
    A version of a source with its own dates stays hidden then, until the whole document is withdrawn and returns.
  - **The run of a version is the last one that read it.** A run that only ends it does not count as one. So a
    correction that waited still applies, and it keeps the end that the version has by now.
- **Metadata in place.** Dates (a `valid_to` the source closed later, W7), title,
  provenance and `run_id` are updated on the existing row. `observed_at` keeps the
  first observation, and `retrieved_at` the latest: a byte-identical copy moves it on,
  so a later stale check or withdrawal (section 7) knows the source still served the
  text. Validity changes emit no event: an event means that the text changed, or the source's mark
  on it. A new order of the same provisions (same paths, same text) emits none either, nor does another
  kind, extent, date or state of a provision: the links are rewritten and no provision changed.
- **Provenance.** Every expression stores `source_url`, `retrieved_at`, `raw_sha256`
  (the staged raw snapshot), `authoritative`, `authentic_url`, `source_format`,
  `schema_version`, `run_id` and the source's extra fields in `source_metadata`. A new
  expression's `observed_at` is its `retrieved_at`.
- **Amendments that are not in the text yet** (`unapplied_effects`, W11; `lawc.pipeline.effects`).
  A source can list the amendments that it knows of and has not worked into the text. The list is that of
  today, also in the file of an old version. So it belongs to the law in one language, and **the newest file
  decides**: a document writes its list when its file is not older than the one the stored list is from
  (`effect_list`), also when its text is history, `unchanged` or `stale`.
  - No list (None) says nothing and changes nothing. An empty list says that there are none, and clears the stored one.
  - Amendments are compared by the source's id. One that stays keeps its row and `observed_at`. New ones are
    inserted, changed ones updated and gone ones deleted, 1,000 rows in a statement.
  - The law did not change, so there is no event, no document counts as changed and the hold rule does not see it.
    `stats.publish` has `effects_added`, `effects_changed` and `effects_removed`.
  - A correction ([collectors §6.4](collectors.md#64-correcting-published-documents-lawc-reparse---expressions))
    writes the list of the law's newest file, whether the stored one is of that file, of an older file or missing.
    The newest is that of the published versions in that language. Of an older file it writes the list only when the
    stored one is of that same file. Either way it leaves a list of the same file alone that a later run wrote.
  - A document of a withdrawn law is skipped. The rows stay, and no read shows them.
- **Works and aliases.** A work's type, jurisdiction and metadata follow the latest
  observation: they are updated in place only from a document applied (not skipped)
  and retrieved no earlier than any stored version of the work, so an older held run
  or an older backfilled version never rolls them back. New aliases are added; an
  alias another work already holds is skipped, logged and counted (`alias_conflicts`).
  Aliases are never removed.
- **Provisions.** One `provision` per `(work, path)` and one `provision_version` per
  distinct `(provision, language, hash)`, shared by every expression that contains
  it. A new version's `predecessor_id` is the version it replaced: at the same path
  for `modified` and for a renumbering in place, at the old path for `renumbered`.

**The versions it could not collect.** In the same transaction, a publishable or released run writes
`missing_version` from its record ([data model §6](data-model.md#6-change-withdrawal-and-quarantine),
`lawc.db.missing`): a row for each failed document that the source dates, and none for a document
the database holds. No change event tells of it.

## 4. Normalisation and the hash

`lawc.pipeline.normalize` turns each of number, heading and text into its stored form:
Unicode NFC; zero-width characters, the byte-order mark and soft hyphens removed; any
run of whitespace that contains a line break becomes one `\n`, any other run one space;
leading and trailing whitespace stripped. An empty number or heading becomes NULL.
Punctuation, quotes and case are kept: they can matter in law.

The stored text is the normalised text, and `provision_version.text_sha256` is the
SHA-256 of the JSON array `[number, heading, text]` of those normalised values (UTF-8,
no spaces), so a row's hash covers every field it stores. Whitespace jitter and a
re-ingest with a new source timestamp give the same hash and change nothing. Changing
these rules changes every hash: that needs a migration that recomputes hashes without
emitting events (ADR-0007).

## 5. Aligning provisions

`lawc.pipeline.align(old, new)` pairs the provisions of the previous text with the new
ones. It is pure and deterministic, and each provision is used at most once. Content
means the normalised heading and text, without the number. Four passes, in order:

1. **Same path, same heading and text:** `unchanged`, or `renumbered` in place
   (similarity 1.0, `text_changed: false`) if only the number differs, as when "1." is
   renumbered "1a" under a path that does not follow the number.
2. **Moved, content identical:** a provision whose content appears exactly once in the
   old text and once in the new, at a different path: `renumbered`. This catches an
   insertion that shifts every later article (old 3 → new 4, old 4 → new 5).
3. **Same path, different content:** `modified`.
4. **Fuzzy fallback:** among what is left, pairs whose word-level
   `difflib.SequenceMatcher` ratio of content is at least **0.7**
   (`SIMILARITY_THRESHOLD`) are taken greedily, best ratio first, ties by old then new
   position: `renumbered` with `text_changed: true`. The pass is bounded, see below.

Whatever is left is `removed` (old) or `added` (new). Uniqueness keeps boilerplate,
such as several articles that read "Vervallen.", from being taken for moves. One case
stays ambiguous: a lone boilerplate text that moves while both its paths get new text
is reported as a renumbering plus an addition and a removal.

**The bound on the fuzzy pass (W58).** Without one, a publish could stand still on a single
act: 22026A02548 has annexes of about 200,000 words with tables, and comparing two of them
had not ended after 30 seconds.

- **Pairs:** with more than 100,000 to compare (`MAX_FUZZY_PAIRS`), the pass is skipped.
- **Steps:** the pass takes at most 20 million (`MAX_FUZZY_STEPS`) to check quickly which
  pairs could be alike, and as many to compare those. Steps are counted, never timed, so
  the result is the same on every machine.
- **Cheapest first:** the pairs that no longer fit are the ones of long, repetitive texts.
  They are not compared, so such a provision becomes `removed` plus `added`. A warning in
  the log says how many pairs were left out.
- **What it costs:** in 11,932 comparisons of stored EU texts (28 December 2026) only that
  act went over the bound, and it took 1.9 seconds. No other comparison took more than 6.1
  million steps, and each gave the same result as without the bound.

## 6. Change events

The feed (`change_event`) is append-only and ordered by `id`, the cursor. Each event
belongs to a work, and `run_id` is the publishing run (NULL for an owner's takedown).

| `kind` | Scope | `expression_id` / `previous_expression_id` | Provision columns |
| --- | --- | --- | --- |
| `added` | `work` or `expression`: a new work, or its first expression in a language (never a backfilled older version: section 3); scope `work` also for a restored work (section 7) | the new expression (for a restore, the work's current version in the document's language: section 7) / NULL | NULL |
| `added` | `provision` | the new expression / its predecessor | the new provision and version |
| `modified` | `provision` | the new expression / its predecessor | the provision; new and previous version |
| `renumbered` | `provision` | the new expression / its predecessor | the provision at the new path (the same one for a renumbering in place), its version, and the previous version at the old path |
| `removed` | `provision` | the new expression / its predecessor | the old provision; previous version only |
| `withdrawn` | `work` or `expression` | the withdrawn expression, or NULL for a work / NULL | NULL |
| `state_changed` | `expression`: the source's mark on a version came, changed or went (section 3) | the version / the version before it, or the same one when it was marked in place | NULL |

In a correction, `previous_expression_id` equals `expression_id`. `details` (JSON)
holds what the columns do not:

| Key | In | Value |
| --- | --- | --- |
| `scope` | every event | `work`, `expression` or `provision` |
| `language`, `valid_from` | all but `withdrawn` of a work | the expression's language and validity start (ISO date) |
| `expression_native_id` | all but `withdrawn` | the source's version id of the new expression, or null |
| `state`, `state_since` | every event of a version | the source's mark on the version and its date, as they were when the event was written; absent without one |
| `page_url` | the same events, but not `withdrawn` | the official page of the version, as it was when the event was written; absent without one |
| `state_before`, `state_after` | `state_changed` | the two states; null for none |
| `provision_kind` | provision events | the kind of the provision, such as `rule` or `guidance` (the old one for `removed`); absent when the source gives none |
| `provisions` | `added` of scope work or expression | how many provisions the expression has |
| `path`, `number` | provision events | the provision's path and number (the old ones for `removed`) |
| `previous_path`, `previous_number` | `modified`, `renumbered` | the old path and number (`previous_path` equals `path` for a renumbering in place) |
| `text_changed`, `similarity` | `renumbered` | whether heading or text changed too; the content ratio (1.0 for an exact move) |
| `correction` | provision events | true when an expression's own text was corrected in place, by the source or by reading its file again, and for a difference with the version before that only the reader made (section 3); else false |
| `change_class` | provision events | the class of the change (section 6.1); absent from older events |
| `deleted_by` | `added`, `modified`, `renumbered` | the act that deleted the provision, when the expression's metadata names one for its path (`deleted`); absent otherwise |
| `reason`, `note` | `withdrawn` | `source_withdrawn` or `takedown`, and the source's remark |
| `restored` | `added` of a restored work | true; absent from every other event |

Events are written in staged order: per document, the removed provisions in their old order,
then the new text's in document order, and then `state_changed`. `lawc_pipeline_change_events_total{source,
kind}` counts them and `lawc_pipeline_verdicts_total{source, verdict}` counts judged runs.
`lawc_pipeline_effects_total{source, change}` counts the stored amendments (section 3) that published runs
`added`, `changed` and `removed`.

### 6.1 The class of a change

Each provision event says what kind of difference it is, so that a client can tell a change of the law
from a new quotation mark ([design](specs/270101-change-summaries.md#3-classes), issue #95).
`lawc.pipeline.classify.classify` decides it from the old and new heading and text, when the event is made.
Every class is published the same way: nothing is hidden or filtered.

| Class | When |
| --- | --- |
| `correction` | the event has `correction: true`. The texts are not compared |
| `added`, `removed` | the event's kind |
| `moved` | `renumbered`, with the same heading and text |
| `repealed` | all that the text says now is that it is gone: "Vervallen", "(deleted)", or "Deleted by" and the name of an act, with nothing after it. A new heading beside it makes it `text` |
| `formatting` | only the style of quotation marks, dashes and bullets, or a space beside a mark. A single quotation mark that became a double one is `text`, because it can be a prime |
| `punctuation` | only a full stop, comma or semicolon at the end of a list item or of the text, a colon before a list, or a colon in a heading |
| `reference` | only numbers, each in its place, and every one of them stands directly after the word that refers ("artikel 5"), or is the whole number of an act, a gazette or a standard ("Stb. 2012, 432") |
| `figures` | only numbers or months in dates, each in its place, and every space the same |
| `text` | everything else |

- **In doubt it is `text`.** `formatting` and `punctuation` hold only what is on their short list. Another
  capital ("de Wet" can be a defined term), a comma inside a sentence, a list mark, a line break, and a
  hyphen or space inside a word are `text`.
- **There is no class for a corrected typo.** Without a dictionary, "form" that became "from" looks the same.
- **A second number after a reference is `figures`:** "Article 5, 30 working days", and also "Articles 3 and 5". So is a
  number after a word that already has one, as in "het eerste lid 500". A
  reference that is called `figures` does no harm, and a limit that is called `reference` does.
- **A provision with a new number and another change is `text`,** because any other class would hide the new number.
  The kind stays `renumbered`.
- **A list mark counts when the one before it is there too:** "b." after "a.". Without it, a full stop could close the
  sentence that introduces the list.
- **A number that came or went is `text`,** as in "3 en 4" to "3, 4 en 5". So is a new list mark.
- **No class** for an event about a whole work or version, for a kind that the rules do not know, and when the rules
  fail.
- **A class never stops publishing.** An error in the rules is logged, and the event goes out.
- **Cost:** linear in the length. Two texts of more than 1,000,000 characters together (`MAX_LENGTH`) are `text` without
  being compared. Measured on 2027-01-01: 0.07 ms for a median article, 31 ms for the longest Dutch one (636,000
  characters in the two), about one second for the worst pair made up at the cap.
- **Checked on 1,396 real Dutch changes:** 1,037 `text`, 141 `added`, 90 `repealed`, 53 `figures`, 32 `moved`, 16
  `punctuation`, 14 `reference`, 10 `removed`, 3 `correction` and no `formatting`. All in `formatting`, `punctuation`,
  `moved`, `figures` and `reference` were read, and no change of the law was among the first three. For
  English there is one real pair, the GDPR and its corrected text (10 changes, all `text`). German and
  French have made-up cases only.

## 7. Withdrawals and tombstones

A staged withdrawal names a work (`native_id` alone), one version
(`expression_native_id`, in every language unless `language` is given) or every
expression in one language (`language` alone). Publishing it:

- inserts one `tombstone` (`source_withdrawn`, the run, the source's note) and appends
  exactly one `withdrawn` event per withdrawn work or expression;
- does nothing for an item already withdrawn (`already_withdrawn`): a second withdrawal
  emits no event;
- does nothing for an item never collected (`unknown_withdrawals`);
- does nothing when the source served the item again after withdrawing it
  (`superseded_withdrawals`): when a targeted visible expression (for a work, any of
  its visible expressions) was retrieved after the withdrawal was staged. This guards
  a held run released late: its withdrawal does not undo what a newer run saw. The
  withdrawal's time is its `staged_item.created_at`, stamped by the sink with the same
  wall clock as `retrieved_at` (not the run's start, which can be hours earlier on a
  long run). A byte-identical refetch moves `retrieved_at` on (section 3), so an
  unchanged text served again counts too. Within one run, items apply in staged order.

Every `Repository` read leaves the item out from then on. `lawc.pipeline.takedown()`
withdraws a work or expression on the owner's request (`takedown`, no run), for the
takedown policy in `source.toml`; it runs in the caller's transaction and takes the
source's publish lock. A takedown is permanent: no later sighting lifts it (below).

- **On a visible target** it writes the `takedown` tombstone and one `withdrawn` event
  (scope `work` or `expression`, `run_id` NULL).
- **On a target the source withdrew** it takes the `source_withdrawn` tombstone over in
  place: the reason becomes `takedown`, `run_id` NULL, the note the owner's;
  `withdrawn_at` keeps when the item was hidden. Otherwise a later sighting would lift
  the source's tombstone and republish what the owner took down.
- **On a version of a withdrawn work** it writes the version's own tombstone, so the
  version stays down if the work is restored.
- **No second event.** The last two emit no event: clients already received `withdrawn`
  for everything hidden, and section 6 promises exactly one per withdrawn item. A
  version taken down while its work is hidden needs none either: a restore announces
  the work with an `added`, and clients then read the work without that version.
- **Taken down already** (a `takedown` tombstone on the target): it returns False and
  writes nothing.

**A withdrawn work the source serves again is restored** (W24). A source can withdraw
and re-add an item: the Dutch repository replaces a publication by removing it and
adding it again minutes later, and a run inside that gap can confirm the withdrawal
([nl_op](sources/nl-op.md#3-finding-changes-event-files-and-sru)). When a staged
document belongs to a tombstoned work:

- **It restores the work** when the document was retrieved strictly after the
  withdrawal was staged: the mirror of a superseded withdrawal, on the same clock. The
  withdrawal's time is its `staged_item.created_at`; once the retention job has
  deleted the withdrawing run's rows, it is the tombstone's `withdrawn_at`, which is
  never earlier, so an older copy still never undoes a newer withdrawal.
- **The withdrawals it lifts** are the work's tombstone and, if the document matches a
  stored version (section 3, *Matching*) that was withdrawn on its own, that version's
  tombstone, which would otherwise hide the document. A work withdrawal writes no
  version tombstones, so for nl_op the work's is the only one. Tombstones of the
  work's other versions stay: the document does not show them again. Every lifted
  tombstone must be `source_withdrawn` and older than the document, or nothing is
  lifted and the document is skipped (`skipped_withdrawn`).
- **A takedown is never lifted**, on the work or on the version the document matches,
  however late the document was retrieved, including one filed while the work was
  withdrawn by the source (it took that tombstone over). Only the owner takes down and
  restores those.
- **Then the document is applied by section 3** as for any work, and the run emits one
  `added` event of scope `work`, with `restored: true`, ahead of the document's other
  events. It names the work's current version in the document's language once the
  document is applied: the visible one in force on the run's date (or the document's
  own, if none is in force yet). So a copy stored as history names the version in
  force, and when a newer copy of the same date in the same run replaces the restoring
  one, the event moves to the newer copy. A byte-identical text emits nothing else; a
  text that changed while it was gone adds its correction or version events. When the
  document is the first in its language, its own `added` becomes this event, so a
  restore has exactly one. Taking back or reordering a run's versions (section 3)
  never moves or drops it.
- **A withdrawal and a re-add in one run cancel out.** When the tombstone was written
  by the same run (a withdrawal staged before a copy retrieved after it), the
  withdrawal is taken back as superseded (`withdrawn` down, `superseded_withdrawals`
  up, its pending `withdrawn` event dropped). No restore `added` is emitted: clients
  never saw the work leave. Staged the other way round, the existing superseded rule
  gives the same result.
- **A held withdrawal released after a restore** is superseded: the copy that restored
  the work moved the work's `retrieved_at` past the withdrawal's staging, so releasing
  it emits no false `withdrawn`.
- **The `withdrawn` event already sent stays.** The feed then serves the work's earlier
  events again, so a client reads `added`, `withdrawn`, `added` and keeps the work.
- **Counts.** The work was hidden before the run, so like a new work it never counts
  toward the changed share (section 2), and its `added` is counted in `events`. The
  lifted tombstone rows are deleted: the `withdrawn` event and the run's log line
  (`work ... restored`) are the record.

*Why `added`, not a new kind:* `ChangeKind` is part of the API and the webhooks, and a
client already treats `added` of scope `work` as "a work to fetch", which is what a
client that deleted the work at `withdrawn` needs. A new kind would break every
consumer that validates kinds.

## 8. Held and quarantined runs

- **Quarantined** (the run failed, W10's checks failed, or publishing failed): nothing
  is published and `as_of` reads keep serving the last good data. The staged rows and
  raw bytes stay. Quarantined runs are never released; fix the cause and run the
  source again.
- **Held** (too much changed): nothing is published until the owner looks.
  `lawc release <run_id> [--reason TEXT]` applies the staged items against the state
  current at release, sets the verdict to `publishable` with the reason, and appends
  the events, in one transaction. One that nobody needs can be closed with `lawc runs close
  <run_id> --reason TEXT`: that publishes nothing, and it can still be released. The hold rule is not applied again. If an item
  cannot be applied, nothing is published, the run stays held, and the error names the
  staged item. Release refuses, and says why, a run that is unknown, still running,
  already published, quarantined, blocked, or never judged, and a correction older than a
  published one of its source. It also refuses a run over the first batch of a new source while no release of
  that batch is recorded (section 2.2), and names the command.
- **Never judged.** A run cancelled mid-way (the worker stopped, or a person used `lawc runs
  cancel`) keeps verdict NULL and its staged rows; nothing is published from it, and
  `publish_run` refuses it (`RunCancelledError`). The next run discovers its items again.
- **A run that only keeps copies** is `succeeded` with verdict NULL for good: it has `stats.copies`. No job
  publishes it, and `lawc publish`, `release`, `reparse` and `runs cancel` refuse it and say what to do instead.
- **A publish that died.** Any other run `succeeded` with verdict NULL had its publish die:
  the process was killed (out of memory), or the transaction failed. Publishing is one
  transaction, so it wrote nothing and publishing it again is safe. The worker's
  five-minute maintenance job (`lawc.recover_stalled_jobs`,
  [collectors §7](collectors.md#7-scheduling-locking-and-the-job-queue)) finds such a run
  when it has staged items and nothing is still at it, and queues `lawc.publish_run` for
  it on the `runs` queue. "Nothing still at it" comes from Postgres and procrastinate,
  never from how long ago the run finished:
  - no session holds the source's run lock. `run_pipeline` holds it from the start of
    the run to the end of its publish, whether in a worker's job or an inline `lawc run`,
    and Postgres drops it when the holder's connection ends, so a live publish holds it
    however slow it is. The job reads it from `pg_locks` and never takes it, so it cannot
    keep a run from starting;
  - and no run job of the source (procrastinate `lock` `lawc.run:<key>`) is `doing` with
    a worker that sent a heartbeat within `LAWC_WORKER_STALLED_AFTER_SECONDS`.

  The publish job (`republish_run`) runs under the source's job lock and takes the run
  lock itself: if a run or publish of the source holds it, the job does nothing. It
  checks that the run is still unjudged, counts the attempt in
  `run.stats["publish_recoveries"]` in a transaction of its own (a dying publish cannot
  roll the count back), and publishes as the pipeline would. A republish *cancelled*
  (a deploy's SIGTERM past the worker's grace) takes its attempt back, in a transaction
  of its own, before it ends: a deploy is not a death. A killed process never runs that
  step, so its attempt stays counted. Each run queued is logged
  (`its publish died; queued to publish it again`) and counted in
  `lawc_runs_dead_publishes_total{source}`. After `PUBLISH_RECOVERY_LIMIT` (2) attempts
  that died too, the next one quarantines the run instead (`quarantine_unpublished`: the
  reason says the publish died three times; nothing is published; the staged rows
  stay), counted as `lawc_health_quarantines_total{check="apply"}`. The "run
  quarantined" alert then fires, and the "source stale" alert already does once no run
  has published for the source's threshold.

  **Past the staging retention.** The retention job deletes a never-judged run's staged
  items once it finished more than `LAWC_WORKER_STAGED_ITEM_RETENTION_DAYS` (3) ago,
  so what is left of them is not the run. The sweep, the publish job and `lawc publish`
  use the retention job's own cutoff (`staging_cutoff`, on `run.finished_at`), so they
  never publish such a run, and the retention job deletes nothing of a source whose run
  lock is held, so the rows of a republish in progress are never deleted under it, even
  if the cutoff passes meanwhile (the republish checks the age after taking the lock).
  Such a run is left alone, verdict NULL, and not quarantined: a scheduled or manual
  run's items are discovered again by later runs (they start from the last *published*
  run), a quarantine would make the source's verdict gauge show an old run over its
  newer ones, and the case needs a worker absent for the whole retention (the sweep
  acts within minutes), when "source stale" fires anyway. A backfill is the exception:
  collect its window again (`lawc publish` refuses with that advice, exit 2). By hand, `lawc publish <run_id>` does the
  same without a cap (exit 0 published, 2 not waiting for a publish or past the
  retention, 3 the source busy),
  for a hand run with no worker to sweep it.
- **Rediscovery.** `run_pipeline` starts discovery from the start of the source's last
  *published* run on its primary route, minus `overlap_hours` (or
  `initial_lookback_days` ago before the first), not from the last run that merely
  succeeded. Items of a quarantined or held run are therefore discovered again until a
  run publishes, and so is what a fallback route could not see
  ([collectors §6](collectors.md#6-runs)).

**Concurrency.** Publishing takes `pg_advisory_xact_lock(PUBLISH_LOCK_CLASS,
source_id)`, so two publishes of one source (a scheduled run and a release) take turns
and each diffs against the other's result. `run_pipeline` keeps the run lock
(`lawc.runs.locking`) until its publish ends (W26; before, it was released when
collection ended), so a second run of the source waits for the first to be published
(a job) or is refused as busy (`lawc run`), and a live publish is never taken for a
dead one. A release, a takedown or a republish of the source still takes turns with it
on the publish lock; whichever publishes second is compared with the first. The `stale`
rules and superseded withdrawals (sections 3 and 7) keep an older observation from
overwriting or withdrawing what a newer one published. Different sources
publish in parallel; the change-feed trigger then orders their event writes.

## 9. Verification

Verified on 2026-12-15 against Postgres 17 in the local stack with `uv run pytest
tests/pipeline tests/e2e`, and the restore rule (W24), bounded publish memory and dead
publishes (W26) on 2026-12-16:

- restores (`test_apply_restore.py`): a work seen again after its withdrawal is
  restored with one `added` event and served by every read, its history included; a
  copy retrieved at or before the withdrawal, and a version withdrawn after the copy
  was retrieved, restore nothing; a takedown of the work or of the version seen again is
  never undone; only the version seen again gets its own withdrawal lifted; the
  `added` comes first and stays there when the run's versions are reordered or one
  becomes history; once staging is pruned the tombstone's `withdrawn_at` is the
  withdrawal's time; a restored work can be withdrawn again; a copy stored as history
  names the version in force, a version not yet in force names itself, and a newer same-date copy in the run takes the event
  over, still one `added`; a withdrawal and a re-add in one run cancel out, and a held
  withdrawal released after a restore is superseded. Takedowns
  (`test_publish_takedown.py`): one filed on a source-withdrawn work or version takes
  its tombstone over with no new event; one on a version of a withdrawn work gets its
  own; neither is undone by a later sighting. End to end
  (`tests/e2e/test_restore_withdrawn.py`): the real nl_op collector and the health
  evaluator on a `Verwijderd` whose XML answers 404, then the `Toegevoegd` of the same
  day: withdrawn, collected again, restored and served, and after a takedown never again

- state, kinds and extents (section 3, 2027-01-02, `test_apply_state.py`): a mark and its end tell one
  event each, and a second reading none; none for a first version, history, a correction or the same file; three
  versions of one run in all six staged orders; a whole source that is marked at once is held; each other
  field is written without an event
- amendments that are not in the text yet (section 3, 2027-01-02, `test_effects.py`): three files of one law
  leave 2, 3 and 1 rows, with no event; silence and an empty list; older files, two files in one run, two
  languages; held, quarantined and withdrawn; corrections, also through the command
  (`tests/runs/test_correct_effects.py`); 1,493 amendments in four statements
- a source with only its current text (section 3, 2027-01-02, `test_apply_first_seen.py`): starts and ends; A, B and A on one
  day, in one run, and seven times over; an id of the source that ends in `.2`; late and outdated copies; takedowns and
  restores; a held version and a correction that are released after a later version
- the sources of before W10 (2027-01-02, `test_published_as_before.py`): twelve golden documents through fourteen steps, from
  a first publish to a version that a later one already follows, give the events, works, versions and counts that the release
  before W10 gave

- the first batch of a new source (section 2.2, 2027-01-01): what counts, a run over the limit held and refused by
  `lawc release`, a run judged before another published, two publishes at once, a publish and a release that died, a
  provider that always publishes, nothing else that makes a work public, and no change for the three sources without a limit,
  with more than 200 new works each (`test_first_batch.py`). Every way to start a run is tried in `tests/runs`, and the
  release itself in `tests/runs/test_batch_release.py`

- end to end (W20, `tests/e2e/test_no_false_changes.py`): the real nl_bwb collector,
  the health evaluator and this pipeline on seven recorded BWB files. A parser that
  blanks every article, and half the documents missing against a baseline of earlier
  runs, are both `quarantined`; a metadata-only re-ingest is `publishable` and changes
  nothing. None of them writes a change event or defers a job. With the evaluator
  replaced by one that always publishes, the blank-text run writes 1,077 events. Without
  a baseline (a source's first three weeks) the partial outage publishes, and still
  writes no event: a missing document is never a removal

- the four W6 acceptance criteria (`test_pipeline_acceptance.py`): a metadata-only
  re-ingest emits no event; a renumbered article is `renumbered`; a quarantined run
  emits nothing and leaves `as_of` reads unchanged; a tombstone hides the item and emits
  one `withdrawn` event, and a second withdrawal none
- property tests of alignment and normalisation with Hypothesis (`test_align.py`,
  `test_normalize.py`)
- staging, publishing rules, verdicts, release and rediscovery (`test_staging.py`,
  `test_publish.py`, `test_verdicts.py`, `test_release.py`, `test_run_pipeline.py`)
- an older observation never wins: stale copies, versions tied with a newer one,
  superseded withdrawals and work fields under release; works a run creates never
  count toward the hold; backfilled history emits nothing; a renumbering in place is
  `renumbered` (`test_publish.py`, `test_release.py`, `test_align.py`)
- out-of-order versions (W20): a version between two stored ones is history, with no
  event, and as-of reads serve each of the three for its dates; of two new versions of
  one date in one run only the newest is diffed, in either staged order, and a new work
  with two such versions has one `added` event; a stored version not yet in force on
  the run's date (in the source's time zone) does not make an earlier one history; every
  staged order of a run's new versions gives the same events and counts; a history
  version leaves the work's fields alone (`test_apply_history.py`); end to end, a
  backfilled middle version of a recorded BWB regulation (derived: its correction with
  one phrase edited) writes no event, where before W20 it wrote a `modified` one
  (`tests/e2e/test_no_false_changes.py`)
- the wiring: `lawc run`, `lawc release` and queued and scheduled jobs go through the
  pipeline (`tests/runs/test_cli.py`, `tests/runs/test_run_jobs.py`)
- bounded publish memory (W26, `test_publish_memory.py`): the heap's peak while
  publishing 80 documents stays within 1.5 times that of 8 (0.87 MB against 0.78 MB;
  1.41 MB against 8.26 MB before), and no ORM object is carried from one item to the
  next
- rejecting before applying (`test_publish_screen.py`, 2026-12-25): for a blocked run, a
  failed run and each health check, `provision_version` stays at 0 bytes, no work or
  event exists, the staged items stay, and triage runs once; an `unverified` run is still
  applied and held with its summary; a screening that raises, or gives another verdict,
  quarantines the run
- few disk writes (`test_publish_writes.py`, 2026-12-25): both settings read 64 MB while a
  publish and a release apply their items, and the defaults afterwards on the same
  connection and during a takedown; the pending list is empty after a publish, a held run,
  a release and a release that fails; a merge that fails leaves the run published and logs
  a warning. The figures in section 1.2 come from a one-off measurement
- dead publishes (W26, `tests/runs/test_dead_publish.py`, `tests/runs/test_cli_publish.py`):
  the maintenance job queues a run left `succeeded` with no verdict and staged items, and
  the publish job publishes it and counts the attempt; it finds nothing while a session
  holds the source's run lock, while a run job of the source is `doing` with a live
  heartbeat, or during `run_pipeline`'s own publish; a judged, cancelled or unstaged run
  is never found; it queues one job per run however often it sweeps; a republish while
  the source's run lock is held does nothing and counts nothing; a publish that dies on
  every attempt is quarantined after two, with the verdict gauge and
  `lawc_health_quarantines_total{check="apply"}` set; a republish cancelled mid-publish
  leaves `publish_recoveries` as it was (absent, or 1) and re-raises; a run that finished
  past the staging retention is not found by the sweep, a publish job queued before the
  cutoff and run after it does nothing, and `lawc publish` refuses it; the retention
  job deletes nothing of a source whose run lock is held; `lawc publish` publishes,
  refuses an unknown, judged or unregistered run, and does nothing while the source is
  busy
