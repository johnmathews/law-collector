# Health checks, verdicts, metrics and alerts

**Status:** active. **Last updated:** 2027-01-02. **Last verified:** 2027-01-02 (§7: [figures](../tests/runs/test_source_metrics.py), [machine](../tests/runs/test_machine_metrics.py), [topics](../tests/topics/test_topics_jobs.py); §8: [rules](../tests/health/test_health_grafana.py); §9: [comparison](../tests/collectors/eu_cellar/test_cellar_second_reading.py)); 2026-12-31 (§3 to §6: [runs](../tests/health/test_health_short_runs.py)); 2026-12-29 (§7.3: [agent](../tests/healer/test_record.py)). **Covers:** `src/lawc/health/**`, `deploy/grafana/**`. **Supersedes:** none.

> Purpose
>
> How law-collector decides whether a run is healthy enough to publish, what it does
> about a run that is not, which Prometheus metrics it exposes, and the Grafana
> dashboards (of the sources, and of [the machine and the worker](#74-the-machine-the-database-and-the-job-queue))
> and alert rules that page the owner. Read it before tuning a threshold,
> onboarding a source (its `health` settings), adding an alert, or changing the healer
> (W11, W12), which consumes the triage decisions and emits the metrics listed in
> section 7.3. The verdict seam itself is in [the pipeline](pipeline.md#2-verdicts).

## 1. In one paragraph

After every run the pipeline asks a **verdict provider** whether the run may publish
([pipeline §2](pipeline.md#2-verdicts)). The default provider is the **health evaluator**
(`lawc.health.HealthEvaluator`). It measures the run (how many documents it found, how
many required fields came back blank, how many documents failed to parse or fetch,
whether the source refused us, whether files declare an unknown schema version),
checks that the documents it had to list again came back (section 4), and gives one of four
verdicts: `publishable`, `quarantined`, `blocked`, or `held` (W6's hold rule, which the
evaluator keeps, or too many documents whose declared hash is stale: `unverified`). It then **triages** the run: a list of actions such as "retry",
"back off and alert" or "open an incident", which the worker's triage job carries out (W12). Once the
pipeline has stored a verdict, a few Prometheus metrics show it, and Grafana alert rules
on those metrics send a Pushover notification when a source is stale, blocked,
quarantined or held, or when its lists lack documents.

## 2. Signals

A signal is one measurement of a run. All of them come from the `run` row, except the
share of documents changed, which comes from the change summary the pipeline computes by
applying the run; nothing is fetched again.

| Signal | Read from | What it is |
| --- | --- | --- |
| Volume | `run.discovered_count` | documents and withdrawals the source listed (duplicates excluded) |
| Volume baseline | earlier runs (section 4) | median and MAD of the volume of comparable earlier runs |
| Null rate per required field | `run.stats["required_fields"]` | `blank / total` for each `health.required_fields` path |
| Known documents | `run.stats["listed"]` of this run and earlier ones | how many documents were due in this run, and which did not come back (section 4) |
| Unreadable works | `run.stats["unreadable_works"]` | how many works had a document that failed to parse; absent for a run from before W77 |
| Parse and schema failures | `run.stats["failures"]` | (`parse` + `invalid_document` + `unknown_mark`) / `run.fetched_count` |
| Fetch failures | `run.stats["failures"]` | (`fetch` + `web_page` + `hash_mismatch` + `host_not_allowed` + `snapshot_missing` + `snapshot_ambiguous` + `not_rediscovered`) / documents the run tried to fetch. `web_page` is a page for people in place of the document, also one that only a reader recognised ([fetch layer §4.2](fetch-layer.md#42-a-web-page-in-place-of-a-document)). The last three come only from a re-parse, whose documents are read from storage; `not_rediscovered` is a parse failure the re-parsed run recorded that its replayed discovery left out ([collectors §6.1](collectors.md#61-re-parsing-a-runs-failures-lawc-reparse)) |
| Unverified rate | `run.stats["unverified"]` | documents kept as `unverified` / `run.fetched_count`: their source declared a size and hash that both differ from the file it serves, a stale record ([fetch layer §4.1](fetch-layer.md#41-declared-hashes-and-integrity)). They were fetched, so they are not fetch failures |
| Status-class mix | `run.stats["fetch_outcomes"]` | fetch-layer outcomes counted: `ok`, `not_modified`, `no_content`, `blocked`, `not_found`, `gone`, `throttled`, `error` |
| Blocked | `fetch_outcomes["blocked"]` | requests refused by a bot check, a login page, or a 401, 402 or 403 |
| Stopped | `run.stats["stopped"]` | the run ended early through no fault of its collector: it lost its run lock (`lock`), Postgres stayed away (`database`), a portal asked for too long a wait (`pause`) or stayed silent (`no_answer`, [fetch layer §3.5](fetch-layer.md#35-a-host-that-stays-silent)), both with the portal in `stopped_host`, or a portal's key is missing or is no key (`key`) |
| Schema-version change | `run.stats["schema_drift"]` | files declaring a version that `source.toml` does not list (F15) |
| Share of documents changed | `RunReview.changes` | works changed or withdrawn ÷ works published before the run (W6's share) |

The fetch layer's outcomes stand in for HTTP status classes: `ok` is a 200 or a status
the host declares in `accept_statuses`, `no_content` a 204 the host does not declare,
`throttled` a 429 or a 5xx whose `Retry-After` was too long to wait for,
`not_found`/`gone` a 404/410, `error` any other 5xx, a network error or an undeclared
status ([fetch layer §4](fetch-layer.md#4-outcomes)). The run's statistics keep the
outcomes, not the raw status codes.

## 3. Checks and the order of the rules

Each check turns a signal into a finding. The evaluator composes them with W6's rules
through `first_verdict`, in this order; the first rule that objects decides the verdict:

| # | Rule | Fails when | Verdict |
| --- | --- | --- | --- |
| 1 | `blocked` | any fetch outcome was `blocked` | `blocked` |
| 2 | W6's `completion_rule` | the run did not succeed (`failed`, `cancelled`) | `quarantined` |
| 3 | `schema_drift` | a file declares a schema version `source.toml` does not list | `quarantined` |
|   | `parse_failures` | the parse failure rate is above `health_parse_failure_rate_max`, and in a daily or manual run the failures are of three works or more, or of over half of the documents | `quarantined` |
|   | `null_rate` | a required field's blank rate is above `health_null_rate_max` | `quarantined` |
|   | `fetch_failures` | the fetch failure rate is above `health_fetch_failure_rate_max` | `quarantined` |
|   | `volume` | the volume is below the floor of `source.toml`, `health.volume_min` (section 4) | `quarantined` |
| 4 | `first_batch` | the run would make more documents of a new source public than its first batch may have, and the owner has not released that batch ([pipeline §2.2](pipeline.md#22-the-first-batch-of-a-new-source)) | `held` |
| 5 | `unverified` | the unverified rate is above `health_unverified_rate_max` (daily and manual runs) or `health_unverified_rate_max_backfill` (backfills) | `held` |
| 6 | W6's `hold_rule` | the changed share is above `health.change_threshold`, or the run corrects published documents ([collectors §6.4](collectors.md#64-correcting-published-documents-lawc-reparse---expressions)) | `held` |
| - | none of the above | | `publishable` |

**One law does not stop a quiet day.** An act has a document per language, so on a day of 20
documents one unreadable act is 20%. That says little about the rest, so its documents are left out
and the others are published. Three unreadable laws can mean a new format, and so can failures in over
half of the documents. A backfill keeps the plain limit: a person starts it and looks at the result. An
alert names each run that published without documents (section 8).

The checks in row 3 form one rule: all of them run, and the reason lists every one
that failed, so the healer sees the whole picture.

**Rules 1 to 3 are decided before the run is applied.** They read only the run's own
statistics and the baseline, so `HealthEvaluator.screen` judges them first, and a run
they reject writes none of its documents ([pipeline
§2.1](pipeline.md#21-rejecting-a-run-before-it-is-applied)). Every other run is applied,
and `HealthEvaluator.judge` then goes through all six rules, because the summary of a
`held` run is what the owner reviews. Both use the same functions (`screen` and `assess`
in `lawc.health.checks`), so the order and the reason text are the same either way.

Why this order:

- **Blocked first.** A source that refuses us usually breaks discovery too, so the run
  ends `failed`. Blocked must still win: it calls for backing off, not for a parser fix.
  A block closes the host for every process
  ([fetch layer §3.2](fetch-layer.md#32-what-slows-a-host-down-or-closes-it)) and stops the run, so a
  single `blocked` outcome already means the run is incomplete. A run that finds the host closed
  counts one `blocked` without a request, and gets the same verdict.
- **Completion before the health checks.** The counts of a run that broke off say
  nothing about the source.
- **Quarantine before hold.** A broken parser that blanks every article also "changes"
  every work. Holding it would invite `lawc release`, which would publish the damage.
  Quarantined runs can never be released.
- **First batch before the other holds.** `lawc release` cannot publish such a run, so the reason has to
  name the command that the owner gives first. When another rule holds the run too, its reason follows after "There
  is more to look at".
- **Unverified holds, never quarantines.** An unverified document's text is what the
  source serves; only its declared hash is stale. Many of them at once (more than 5% by
  default) are worth a look before they publish, so the run waits for `lawc release`.
  The reason names the count, the share and the limit, such as `6 of 100 fetched
  documents (6%, limit 5%) are unverified: ...`. Backfills have a limit of their own,
  because a backfill reaches the old versions the stale records belong to: the owner
  can raise it for a large backfill (0.5, say) while a daily run, where a jump in the
  rate is news, keeps the low one.

The verdict's reason names each failed check with its numbers, for example
`health checks failed: provisions.text is blank in 120 of 120 values (100%, limit 20%);
nothing is published and the raw data stays staged`. For failed downloads it names the most
frequent reason too (`most often: HTTP 200 with a web page (title '...') in place of a document`), and
for a refusal the portal's answer and how the owner opens the portal again. These quote the portal, on
one line and at most 200 characters, so they stay out of labels and alerts. A publishable run's
reason says what was compared, notes a busy day, and counts the documents that the run leaves out because
they could not be fetched or read, and the web pages that came in place of one, with the first that it names.

## 4. Did the run get everything?

A list that lacks half of its documents looks like a quiet day: the number of documents cannot
tell them apart. Until W77 a run under 60% of the weekday's median was quarantined. That stopped
ordinary quiet days, such as the days around Christmas, and let a list that lacked a third pass.

**Known again.** A run reads the `overlap_hours` (48) that the run before read too. A document that
changed in those hours, and that the earlier run listed, must be listed again. So each run's row
keeps the ids that it listed (`stats.listed`, [collectors §6](collectors.md#6-runs)), and the next
run on the same route is compared with them (`lawc.health.known_again`):

- **Due** are the documents of the last run that moved the start, and of the short runs after it,
  that changed in the hours that both runs read. All that a short run listed is due, because the next run
  reads all of its days again. Of a run by hand with an earlier `--since` only the last 48 hours are due.
- A document **came back** when the run listed it, also when its download failed or it is withdrawn.
- **The run is short** when at least 20 documents are due and under 80% of them came back, or when it
  found nothing at all. With fewer than 20 due nothing can be said, and a run that found something
  counts as whole.
- A backfill, and a run on another route than the one before, are not compared.
- A run that listed over 5,000 ids of one kind is not compared either, because its row does not hold them all.
  After an earlier list that was short it is: an id that its row lacks then counts as missing.
- **A document that the EU deletes** after a run listed it does not come back: the collector skips a
  `delete` notification ([eu_cellar](sources/eu-cellar.md)). It counts as missing. That matters only
  when a fifth of the documents due go at once; the runs since W74 (2026-12-28 to 31) met no deletion.

**What a run listed that was not published** (held, quarantined, or broken off) since the last whole run is still
to come, but such a list can be wrong. So it does not count as due and never keeps the start back. Instead each
document that did not come back, and that no published run listed after it, is named in the next published run:
`stats.unpublished` holds the `count` and up to 1,000 ids under `missing`, the verdict's reason says how many, and
"published without documents" (section 8) sends a message. Such a document can be published already: it may have
changed again, and then its old text stands, or it did not change at all. A run with a later start names
nothing; the run after it does. Section 9 has the limits.

**A run by hand with a later start** (`lawc run <key> --since <yesterday>`) is `short` too, with `late` as
its `why`: nobody read the days before its `since`, so it never moves the start. What it listed is due in
the next run. A source's first run is never late: it goes on from a backfill, and its `--since` is the
backfill's last day ([sources §6](sources/README.md#6-launch)).

**A short run is published.** What it found is right. It carries a mark, `stats.short`: `why`
(`missing`, `empty` for a run that found nothing where little was due, or `late`), `due`, `back`, and up to
1,000 ids that are `missing`. The mark has four effects:

| Where | Effect |
| --- | --- |
| the start ([collectors §6](collectors.md#6-runs)) | stays where it is, so the next run reads the same days again |
| triage (section 6) | a daily run with `missing`, or on a weekday with `empty`, is made once more after three hours |
| incidents ([repair agent §9](repair-agent.md#9-incidents)) | stay as they are, also when the run is released by hand |
| the baseline below | leaves the run out |

**An end after seven short days.** A start that stands still makes every run longer, and the event files of
nl_bwb and nl_op reach 31 days back: past 29 days older withdrawals are lost. So a run that read documents moves the
start, although it is short, when short runs read documents on `health_start_days_max` (7) earlier days
since the start last moved. Two runs of one day, in the source's timezone, count once. Days with only quarantined, held or empty runs do
not count: the source had no chance to bring the documents back. Its row says so in `stats.start_moved`:
the number of those `days`, the `count` of documents that never came back, and their ids. **A run that found nothing never moves the start**, however long it lasts:
reading an empty window again costs nothing, and moving on would hide what was missed. A start can
also stand still because runs are held or quarantined. The alert "start stands still" (section 8)
comes after 14 days in every case.

**The floor.** `health.volume_min` in `source.toml` quarantines a run below it, whatever the days
before had. It is 0 for all three sources, because a real weekend can be empty.

**The volume in the reason.** A publishable run's reason still says how its volume compares, and calls
a day busy. The baseline for it is the source's earlier runs that started in the 28 days before
(`health_baseline_days`) on the same weekday in the schedule's timezone, were judged
`publishable`, were neither backfills nor short, and were the last of their day. The run's robust score is
`(volume − median) / scale`; `scale` is `1.4826 × MAD`, at least 10% of the median and at least 1
document. From `health_volume_z` (3.5) on, the day is busy. With fewer than
`health_baseline_min_runs` (3) such runs, a volume above `health.volume_max` is. A busy day never
quarantines; if it changes too much of the collection, W6's hold rule holds it.

## 5. Thresholds

The thresholds are settings (`src/lawc/config.py`, `.env.example`), read once per
process when `default_verdict_provider()` builds the evaluator.

| Setting | Default | Meaning |
| --- | --- | --- |
| `LAWC_HEALTH_BASELINE_DAYS` | 28 | how far back the baseline looks |
| `LAWC_HEALTH_BASELINE_MIN_RUNS` | 3 | runs on the same weekday needed before a reason compares with them |
| `LAWC_HEALTH_VOLUME_Z` | 3.5 | from this robust score on, a reason calls the day busy |
| `LAWC_HEALTH_KNOWN_AGAIN_DUE_MIN` | 20 | so many known documents must be due before a run can be short |
| `LAWC_HEALTH_KNOWN_AGAIN_RATIO_MIN` | 0.8 | and at least this share of them must come back |
| `LAWC_HEALTH_START_DAYS_MAX` | 7 | after lists were short on so many days, a run that read documents moves the start |
| `LAWC_HEALTH_NULL_RATE_MAX` | 0.2 | the highest blank rate a required field may have |
| `LAWC_HEALTH_PARSE_FAILURE_RATE_MAX` | 0.05 | the highest share of fetched documents that may fail to parse; a daily or manual run over it is still published when the failures are of one or two works and of at most half of the documents (section 3) |
| `LAWC_HEALTH_FETCH_FAILURE_RATE_MAX` | 0.2 | the highest share of documents that may fail to fetch |
| `LAWC_HEALTH_UNVERIFIED_RATE_MAX` | 0.05 | the highest share of fetched documents that may be `unverified` in a daily or manual run before it is held |
| `LAWC_HEALTH_UNVERIFIED_RATE_MAX_BACKFILL` | 0.05 | the same, for backfill runs |

The two unverified limits are read with the process's settings when a run is judged
(`lawc.health.checks.UnverifiedLimits.from_settings()`); `assess(..., limits=...)` takes
others, for tests.

`health.required_fields` should name only fields a source always fills: a field that is
legitimately blank in more than a fifth of documents does not belong there. List
`provisions` as well as `provisions.text`: a document with no provisions at all counts
as blank for `provisions` but adds nothing to `provisions.text`.

## 6. Triage

`lawc.health.triage(assessment)` maps a judged run to actions. It is a pure function;
the evaluator logs its result (`health triage`, with `actions`) and passes it to the
`on_triage` hook. Its actions are counted in `lawc_health_triage_actions_total` once
the evaluator's verdict is stored (section 7.1).

| Verdict | Cause | Actions |
| --- | --- | --- |
| `publishable` | | none |
| `publishable` | a daily run that is short because known documents are missing, or that found nothing on a weekday (section 4), without a request that ended refused or with a 429 | `retry`: once, after three hours |
| `held` | too much changed at once, too many unverified documents, a correction of published documents, or a new source over its first batch | `await_release`: the owner reviews it and runs `lawc release` |
| `blocked` | a bot check, a login page, or a 401, 402 or 403 | `back_off_and_alert` |
| `quarantined` | transient: the failures are network errors, 5xx or 429, or the run was stopped (`lock`, `database`, `pause`, `no_answer`, `key`) | `quarantine`, `retry`; the triage job turns a second one into a fallback past the failing host (below) |
| `quarantined` | drift: anything else (parse failures, blank fields, schema drift, a volume below the floor, 404s, a collector error) | `quarantine`, `try_fallback_route`, `open_incident` |

A failure counts as transient when the run's `error` and `throttled` fetch outcomes
outnumber its `not_found` and `gone` ones and no document failed a hash or host check.
**A document that ended in a web page counts as one passing failure,** whatever was answered before it, also
when its download went well and the reader recognised the page: the source is collected again, and no incident
opens. So a new format of the EU, which its reader cannot tell from a web page, sends an alert and starts no
repair session. **Of a document only the last answer counts:** a 404 for one format says nothing when the document came in
another, or when that one got a 503 (`stats.outcomes_set_aside`). **A 406 as the last answer counts with the
404s** (`stats.not_acceptable`), though its fetch outcome is `error`: the portal works and has no such file.
**A page in place of a document does not excuse a run that failed.** Only the answers to its lists, and passing
errors of its documents, do: a list with a new layout opens an incident, whatever pages came beside it.
A run that did not complete because it was stopped (section 2) is transient whatever its
counts are, unless a document failed a hash or host check: the 404s it met before that say
nothing about why it stopped (W61).
Triage looks only at the deciding rule's checks: for a run that did not complete, that
is the completion rule alone, because its other counts are partial.

**When a retry fails too.** A transient decision carries `failing_host`: the host with the
most `error` and `throttled` outcomes in `stats.fetch_outcomes_by_host`. For a run stopped
by a pause or by a silent host it is that host, and for one stopped by its lock or the
database there is none, since no host is at fault. From the second
quarantined run in the window on, the triage job queues the next route that does not
contact that host (`jobs.next_route`), under the same bound and delays as a retry. It
keeps retrying the same route when no host is named, when no such route exists, when two
hosts failed equally often, for a run stored before the counts per host, and when a run in
the window was `blocked` or had a request refused: a block is never worked around. The two
Dutch sources have such a route for their search service (SRU), and none for the
repository's file host: every route downloads its documents there.

A route is also skipped, here and after drift, when the run's window starts further back
than its `history_days`: it would leave out the older days without saying so.
`lawc_health_triage_actions_total` counts the decision, so an escalated retry counts as
`retry`.

**A short run is made once more** (`jobs._once_more`). The job queues the same route again three
hours later: another route reads less, and on 30 December 2026 the EU's list was short for hours. It is a
daily run like the first, behind the source's lock, and at the portal's own pace.

- Only after a daily run, never after a run by hand or a backfill.
- Once: the second run's row names the first (`stats.again_after`), and such a run is never made again. When
  it is short too, the next daily run goes on.
- Not when the run, or another run in the window, had a request refused; nor when one of its requests
  ended with a 429, or with another answer (a 503, say) that asked for a longer wait than the run makes. A 429 that a later try made good does not count, nor one of the look-back: the
  portal's pace is slower by then ([fetch layer §3.2](fetch-layer.md#32-what-slows-a-host-down-or-closes-it)),
  and the second run keeps to it.
- `LAWC_HEALER_RETRY_LIMIT=0` switches it off with the other retries.
- The wait is a job of its own (`lawc.run_again`), without the source's lock, so other runs and publishes of
  the source go on. When a run of the source waits already, that one is enough. A source that was
  switched off meanwhile gets no second run.
- When the second run is quarantined, its own retry names the first run too, so it starts no other one.

A short run does not reset the count of quarantined runs either: it does not show that the source works
again.

**What is wired now.** The verdict itself is enforced by the pipeline: nothing
publishes unless `publishable`. A blocked host is closed for every process until the owner
opens it with `lawc rates open` ([operations §2.1](operations.md#21-a-portals-request-rate)).
Until then each scheduled run of the source stops before its first request to that host. The
alerts are "source blocked" and "portal closed". The other actions are data for the healer:

- `retry` and `try_fallback_route` mean queueing a run with `defer_run(...)`
  (`route=` for the fallback, which `lawc.runs` owns). The decision carries the route
  the run used (`TriageDecision.route`).
- `open_incident` opens the source's incident, or joins the active one
  ([repair agent §9](repair-agent.md#9-incidents)).

W12 consumes decisions through `on_triage=` on `HealthEvaluator`: an async callable
that receives each `TriageDecision`. It runs inside the publish transaction, before
the verdict is written, so it must only queue work (a procrastinate job), never commit,
and should not raise. The worker's app (`lawc.runs.jobs.create_app(healer=...)`) sets
a hook that only queues `lawc.healer.triage` with the decision. That job runs after the
publish, reads the run's stored verdict, and acts only when it matches the decision:

- it waits while the verdict is still NULL, and drops the decision after about ten
  minutes (the publish rolled back);
- it drops a decision the stored verdict or reason contradicts (the publish failed
  closed);
- otherwise it opens, joins or heals the incident, queues a `retry` on the run's route
  or a `try_fallback_route` run on the collector's next fitting route (bounded per source and
  window, with back-off), and, with the healer enabled, a heal job
  ([repair agent §9.1](repair-agent.md#91-how-the-worker-wires-it)).

A hook that cannot queue the job (the job queue's database fails) raises, and the run
fails closed as below. Inline `lawc run` has no hook.

**A hook that raises fails closed.** The pipeline stores the run as `quarantined`, with
the hook's error as the reason, and publishes nothing, whatever the evaluator decided.
The metrics follow the stored verdict, not the decision the hook was given: the verdict
gauge shows `quarantined`, the last-good gauge does not move to this run, the run is
counted once in `lawc_health_quarantines_total{check="provider_error"}` (not under the
checks the evaluator found), and the decision's actions are not counted.

## 7. Metrics

**Prometheus in two lines.** Every law-collector process serves its metrics at
`/metrics`; Prometheus reads (scrapes) them every few seconds and stores each value
over time. A *gauge* is a value that goes up and down (the time of the last good run);
a *counter* only goes up, and `increase(...[1d])` turns it into "how many in the last
day".

### 7.1 The health evaluator's metrics

All carry the `lawc_health_` prefix and a `source` label (the source key).

| Metric | Type | Labels | Value |
| --- | --- | --- | --- |
| `lawc_health_run_verdict` | gauge | `source`, `verdict` | 1 for the verdict stored for the source's latest judged run, 0 for the other three |
| `lawc_health_last_run_timestamp_seconds` | gauge | `source` | when the latest run's verdict was stored (Unix time) |
| `lawc_health_last_good_run_timestamp_seconds` | gauge | `source` | when the source's latest published run finished; the lag is `time() - this` |
| `lawc_health_run_documents` | gauge | `source` | the volume of the latest run the evaluator measured |
| `lawc_health_volume_baseline` | gauge | `source` | the baseline median it was compared with; absent while the band applies |
| `lawc_health_run_changes` | gauge | `source` | that run's changed documents plus withdrawals (`run.changed_count`); absent when that run was rejected before it was applied |
| `lawc_health_run_web_pages` | gauge | `source` | web pages that came in place of a document or a list in the latest judged run, also in its look-back (`stats.web_pages`) |
| `lawc_health_quarantines_total` | counter | `source`, `check` | quarantined runs, once per cause: each check that decided it (`completion`, `schema_drift`, `parse_failures`, `null_rate`, `fetch_failures`, `volume`), or `apply` (a staged item could not be applied) or `provider_error` (the provider or its hook raised) |
| `lawc_health_triage_actions_total` | counter | `source`, `action` | triage actions of the evaluator's stored verdicts (section 6) |

**How they differ from `lawc_pipeline_verdicts_total`.** The pipeline's counter counts
every verdict written, `lawc release` included: use it for "how many runs were
quarantined this month". `lawc_health_run_verdict` is the *current state* of each
source, which is what an alert should look at: it fires while the latest run is bad and
resolves when a later run is good. Counters are also awkward to alert on here: a source
runs once a day, so its counter series are sparse, and `increase()` misses the first
increment of a series that was just born.

**When they change.** Nothing is set while a run is judged. `publish_run` stores the
verdict, commits, and only then hands the verdict it stored to `lawc.health.record_judged`;
`release_run` does the same through `record_released`. If the transaction fails, no
metric moves. So the verdict gauge never shows a verdict the database does not hold,
whichever path stored it:

| The verdict was stored by | Verdict gauge and `last_run` | Last-good gauge | Volume, baseline, changes | Counted |
| --- | --- | --- | --- | --- |
| the evaluator | its verdict | this run's `finished_at` if published, else the latest good run the database knew | what it measured; no changes for a run rejected before it was applied | each deciding check; each triage action |
| an apply failure (the evaluator is not asked for its final verdict), or a run whose publish died too often | `quarantined` | unchanged | unchanged: the last run measured | `check="apply"` |
| a provider that raised (the baseline query, say) | `quarantined` | unchanged | unchanged | `check="provider_error"` |
| a hook that raised (section 6) | `quarantined` | the latest good run the database knew, never this run | what it measured | `check="provider_error"` alone; no actions |
| another provider (`DefaultVerdictProvider`, a test's) | its verdict | this run's `finished_at` if published | unchanged | `apply` or `provider_error` only |
| `lawc release` | `publishable`, only if the gauge showed this run; `last_run` stays | this run's `finished_at` | unchanged | nothing (`lawc_pipeline_verdicts_total` counts it) |

- **The last-good gauge only moves forward,** to the latest `finished_at` of the
  source's published runs, as `last_good_runs` and `restore_last_good` read it from the
  database. It never takes the time of a run that was not published.
- **The latest good run the database knew** is read in the evaluator's baseline query
  (the source's other publishable runs), so a run published in another process
  (`lawc release`, or `lawc run`, from the CLI) shows up here too.
- **A release** changes the verdict gauge only when the run it publishes is the one the
  gauge shows (the held run was the latest). After a newer run, the gauge keeps that
  run's verdict, so a newer quarantine keeps alerting. `lawc release` from the CLI runs
  in its own process, so its metrics end with it; the worker rereads the database and
  shows the release within about 30 seconds (below).
- **Which metrics.** A `HealthEvaluator` records into its own `metrics` (tests give
  each a private registry); any other provider and `lawc release` record into the
  process-wide `HEALTH_METRICS`. The evaluator keeps what it measured for a run until
  its verdict is stored, and drops the oldest of those it holds beyond 1,024 (runs
  whose transaction failed).

**After a restart** the gauges are empty until each source is judged again: the
values live in the process. Every deploy restarts the worker (What's Up Docker
rolls it), so the worker sets two of them from the database at start, for its enabled
sources:

- the last-good gauge, by `lawc.health.restore_last_good(session_factory, sources)`
  (W18, `lawc.runs.worker.restore_last_good_gauges`), so the stale alert still fires for
  a source that is never judged after a restart. A source with no publishable run yet
  keeps no gauge.
- the verdict gauge, by `lawc.health.restore_verdicts(session_factory, sources)` (W42,
  `restore_verdict_gauges`): the verdict of the source's latest judged run, which is
  the run with the highest id and a stored verdict, of any kind. A failed run counts,
  stored `quarantined`, and a released run counts as `publishable`. Runs of one source
  are serialised by its lock, so the highest id is normally the run judged last; the
  exception is the dead-publish recovery, where the stalled run job's retry (a newer id)
  can be judged before the dead, older run is republished, and the newer run's verdict
  is shown. Without this restore, a restart drops a firing quarantine, held or blocked
  alert's series. The rules treat no data as normal, so Grafana would resolve the alert,
  a false all-clear, until the source is judged again.

**While the worker runs** it reads both gauges from the database again every 30 seconds
(`lawc.runs.worker.health_shown`, W65), because `lawc release` and `lawc run` from the
CLI are other processes. So a release ends "run held for review" within a minute or two,
and the time since the last good run counts from the released run. A reading that fails or
hangs for 10 seconds leaves the gauges as they are. The log says so once
(`the verdicts not read`), and once more when it works again.
Neither a reading nor a dead run that is judged late puts back an older run than the one
shown.

**Only the latest judged run is shown.** When a later run of the source is published, also from
the command line, a held run disappears from the gauge and its alert resolves. The held run still
waits for `lawc release`. Closing it (`lawc runs close`) does not end the alert:
that takes a later run that is judged.

**The web pages** are read from the latest judged run with the verdict gauge, at start and every 30
seconds, and set nowhere else.

The volume, baseline, changes and last-run gauges are not restored. They hold what the
evaluator measured and when, which is not stored, so they are absent until the next judged
run. If the database cannot be read at start, the worker logs
`last-good gauge not restored` or `verdict gauge not restored` and starts anyway. The
home server's scrape-target alert covers a worker that is down altogether.

### 7.2 Metrics from other parts

**Every source, from the tables** (W66, W67, `lawc.runs.source_metrics`). `lawc release`, `lawc run` and
a backfill container are processes that nothing scrapes. A counter of one run a day starts at 1 in
every new worker, so `increase()` sees nothing. So the worker reads what the runs stored, every 30
seconds, for every registered source, scheduled or not:

| Metric | Labels | Value |
| --- | --- | --- |
| `lawc_source_state` | `source`, `runs`, `state`, `check` | 1. `runs`: `daily at 06:30` (with the zone when it is not Amsterdam: `daily at 08:30 London time`), `on a schedule` or `by hand`; for a source that only keeps copies `copied at 06:30`, `copied on a schedule` or `copied by hand`, so that no panel calls it late. `state` of the latest judged run: `published`, `held`, `rejected`, `refused`, or `none` yet. `check`: the check that decided |
| `lawc_source_state_run_id` | `source` | the id of that run |
| `lawc_source_last_published_timestamp_seconds` | `source` | when the latest published run finished, of any kind |
| `lawc_source_last_daily_timestamp_seconds` | `source` | when the latest published *daily* run finished; a run by hand does not count |
| `lawc_source_day_result` | `source`, `day` | what became of the last run that ended on each of the last 7 days, as a code (below) |
| `lawc_source_recent` | `source`, `nth`, `figure` | the newest 10 runs, `01` the newest: `run` (a code, below), `started`, `seconds`, `documents`, `changed`, `failed` |
| `lawc_source_day` | `source`, `kind`, `figure`, `day` | documents of the runs that ended that day: `documents` (read), `changed` (changed or withdrawn, by published runs only), `failed`, `unverified` |
| `lawc_source_day_runs` | `source`, `result`, `day` | runs that ended that day: a state above, or `stopped` (cancelled, or its process died) |
| `lawc_source_start_timestamp_seconds` | `source` | when the run started that the next daily run looks back from (section 4); for a source without a whole run, its first run |
| `lawc_source_lacking` | `source` | known documents that the latest short run did not get; 0 when a whole run came after it |
| `lawc_source_empty_weekdays` | `source` | weekdays in a row, up to the latest run, on which the source's runs found nothing, however many documents were due |
| `lawc_source_never_came_back` | `source`, `days` | documents that did not come back in the lists of so many days, after which the latest whole run moved on; absent when it lacked none |
| `lawc_source_new_failures` | `source` | documents that the latest published run could not collect or read, or that a run which was not published had listed (section 4), and that the published runs before it had not named, back to the last whole one (20 at most) |
| `lawc_source_differing_texts` | `source` | live texts of published runs that do not say the same as the source's file and are not settled (section 9) |
| `lawc_source_uncompared_texts` | `source` | live texts of published runs of which the comparison failed and that are not settled, with the rows that could not be written |
| `lawc_source_unread_texts` | `source` | live texts of published runs whose file nothing read a second time, as it is too large or not Formex, and that nobody compared by hand. No alert reads it; `lawc check-texts <source> --not-checked` names them |
| `lawc_source_unknown_names` | `source` | marks and elements in the files of published runs that today's code does not know. A run keeps 50 names at most |
| `lawc_source_last_copy_timestamp_seconds` | `source` | only for a source that keeps daily copies and publishes nothing ([collectors §6.6](collectors.md#66-keeping-daily-copies-without-publishing-collect_only)): when its last complete copy ended; absent before the first |
| `lawc_source_copies_since_timestamp_seconds` | `source` | the same, until its first complete copy: when the first of these runs started |
| `lawc_source_copy_takes_turns` | `source` | the same: 1 while today's copy gave way to other runs, a run of the source waits or is going on, and the copy of the day before was complete; absent otherwise |
| `lawc_source_copy_failed_requests` | `source` | the same: requests without an answer in its newest run that ended (a killed run counts nothing) |
| `lawc_source_copies` | `source`, `figure`, `day` | the same, of the runs that ended that day: `requests` (rows of `fetch_copy`) and `new_bytes` (the size of the files that we did not have yet) |
| `lawc_run_documents` | `source`, `kind` | what a run that is collecting or being published has staged so far; for a run that keeps copies, its answers |
| `lawc_run_started_timestamp_seconds` | `source`, `kind` | when that run started |
| `lawc_fetch_host_requests` | `portal`, `day` | requests to the portal, from every process |
| `lawc_fetch_host_asked_timestamp_seconds` | `portal` | when a request last went out; absent if none ever did |
| `lawc_source_read_timestamp_seconds` | | when the worker last read all of these; 0 until its first reading |

**What each source is**, from the `[about]` table of its `source.toml`, shown when the worker starts:

| Metric | Labels | Value |
| --- | --- | --- |
| `lawc_source_info` | `source`, `name`, `country`, `holds`, `about`, `publisher`, `languages`, `website`, `site` | 1 |
| `lawc_source_portal` | `source`, `portal` | 1 for each host it is collected from |

**Its documents**, counted once an hour, because a count takes seconds:

| Metric | Labels | Value |
| --- | --- | --- |
| `lawc_source_documents` | `source`, `type`, `type_name` | works that are not withdrawn |
| `lawc_source_texts` | the same | texts of those works that are not withdrawn: each version in each language |
| `lawc_source_counted_timestamp_seconds` | | when they were last counted; 0 until the first count |

**The codes.** A panel turns them into signs and words; a test compares both.

| Digit | As a result | As a kind |
| --- | --- | --- |
| 1 | ✓ published | daily |
| 2 | ● held | by hand |
| 3 | ✕ rejected | backfill |
| 4 | ⊘ refused | correction |
| 5 | – stopped | |
| 6 | … going on | |
| 9 | ? unknown to this list | unknown |

- `lawc_source_day_result` is the result of the last run that ended that day, or 0 (·) without one.
  Plus 10 (✓ first) when that run was not published but an earlier one of that day was.
- `run` in `lawc_source_recent` is the run's id * 100 + kind * 10 + result: 5211 is run 52, daily,
  published. One series in place of three.

**How it behaves:**

- **A source adds 69 series, four or five more with a schedule (W77), four more with a second way of reading its files and a schedule (W88), 1 per portal and 2 per document type** with W67, whatever happens: 109
  for nl_bwb, the most. A place in a list is a label (`nth`), never a run's id.
- **The hourly count has a loop of its own.** The worker's start, its runs and the readings of every 30
  seconds never wait for it; a stop cuts it off and gives it one second to close its connection. The database ends it after 50 seconds, for that transaction
  only, and the worker gives it up after 60. The last counts then stay, with their time, and it tries
  again in five minutes.
- **A type without a name** in `[about.types]` counts as `other`, so a new one is noticed. A type
  without documents has no series.

- **Alerts read only eight of the last nine of `lawc_source_`** in the first table, from `start` to `unknown_names`
  (a test checks), and `last_copy` and `copies_since`: none reads `unread_texts`. All of these exist only for a source with a schedule; with the others, a source without one
  would alert for nothing.
- **A source that only keeps copies** has its own four figures, 30 series, and none of the nine; once its copies are
  read (`read_copies = true`), also the four about compared texts. Its copying runs count in
  no figure about published runs, so its state stays `none` ("nothing published" on the dashboards) and its days stay empty. Its figures start at its last
  published daily run, so a switch from publishing to copying does not count the time before it as missed.
- **No label holds text from the database.** A verdict's reason can quote a document, and some name
  private people. `check` is a word from a fixed list (`lawc.health.causes`); the reason stays in
  `run.verdict_reason`. Names and types come from `source.toml`.
- **A held run that still waits comes first,** also when a later run was judged. It waits until it
  is released or closed (`lawc runs close`), or until a later published run read at least the same days on the same route, without
  a failure, and listed every document that it had listed (for a correction: until a later correction is published). When the tables cannot tell,
  it waits: a held backfill without a window stays until its release, and a re-parse
  (`lawc reparse --run`) never ends the wait. Meanwhile a later rejected or refused run does not
  show here; the alerts say so.
- **A day** is Amsterdam's, today and the 13 before, with a 0 for a day without.
- **`kind`** is `scheduled`, `manual`, `backfill` or `correction`. A correction changes our reading,
  not the law, so it is counted apart. It is marked when it finishes; until then it is a `backfill`.
- **A run that succeeded and has no verdict** is being published. After a day it counts as `stopped`.
  One that failed or was cancelled without a verdict counts as `stopped` at once.
- **A run whose process was killed** still says `running` in its row. It counts as going on only while
  the source's run lock is held (also by another command that takes it, such as `lawc compare`), and as
  `stopped` once the source's next run or `lawc runs cancel` closes it. It counts on the day it was
  closed. How long it took and what it read were never written down, so `lawc_source_recent` has no
  `seconds`, `documents` or `failed` for it.
- **A run released later** counts its changes on the day it ended. Released after 14 days, they never
  show.
- **Documents read twice count twice**: `--reuse-run` continues a stopped backfill, and
  `lawc reparse --all` reads a rejected one again.
- **Each reading replaces the one before in one step.** One that fails or takes 10 seconds changes
  nothing, and the log says so once (`the sources' figures not read`).
- **A running run** is counted from the last id seen, and in full every ten minutes, because rows can
  commit out of order.
- **Requests count from 28 December 2026.** A container with an older image counts none.

**From other parts:**

| Metric | From | Labels |
| --- | --- | --- |
| `lawc_fetch_results_total` | the fetch layer ([§6](fetch-layer.md#6-metrics)) | `host`, `outcome` |
| `lawc_fetch_host_closed`, `lawc_fetch_host_rate`, `lawc_fetch_host_reached`, `lawc_fetch_host_ceiling` | the worker, from the tables ([fetch layer §6](fetch-layer.md#6-metrics)) | `portal` |
| `lawc_fetch_host_state` | the same | `portal`, `state` |
| `lawc_fetch_host_problems` | the same | `portal`, `kind`, `day` |
| `lawc_fetch_host_pause_seconds` | the same | `portal`, `until` |
| `lawc_fetch_trial_result` | the same | `portal`, `said` |
| `lawc_fetch_portals_read_timestamp_seconds` | the same | `what` |
| `lawc_fetch_key_end_timestamp_seconds` | the worker, from its settings when it starts ([fetch layer §2.2](fetch-layer.md#22-a-key-for-a-portal)) | `portal`, `setting`, `ends` |
| `lawc_run_schema_drift_total` | runs ([§6](collectors.md#6-runs)) | `source`, `schema_version` |
| `lawc_fetch_unverified_total` | runs ([fetch layer §6](fetch-layer.md#6-metrics)) | `source` |
| `lawc_runs_total` | runs | `source`, `kind`, `status` |
| `lawc_pipeline_verdicts_total` | the pipeline ([§6](pipeline.md#6-change-events)) | `source`, `verdict` |
| `lawc_pipeline_change_events_total` | the pipeline | `source`, `kind` |

### 7.3 The healer's metrics: a contract for W11 and W12

Alert rules here and in `alerts/healer.json` read metrics that W11 and W12 emit. They
carry the `lawc_healer_` prefix (the `lawc.healer` package), and the worker, the process
that runs the healer, exposes them with exactly these names and labels:

| Metric | Type | Labels | Value | Emitted by |
| --- | --- | --- | --- | --- |
| `lawc_healer_incidents` | gauge | `source`, `state` | incidents now in each state (`open`, `investigating`, `fix_proposed`, `unhealed`, `partly_healed`, `healed`) | W12 |
| `lawc_healer_investigating_since_timestamp_seconds` | gauge | `source` | when the source's current repair session started (Unix time), or 0 when none is `investigating` | W12 |
| `lawc_healer_agent_budget_exhausted` | gauge | none | 1 when this month's agent spend has reached the cap, else 0 | W11 |
| `lawc_healer_state` | gauge | `state` | 1 for what the agent does now: `off`, `ready`, `working`, `spent` (no session fits in this month's money), or `no gate` (switched on, but [the agent gate](specs/261229-agent-gate.md#5-when-the-gate-is-not-there) does not answer) | W69, W70 |
| `lawc_healer_month_usd` | gauge | `figure` | this UTC month's money: `spent` by settled sessions, `held` by a running one, `left`, and the `cap` | W69 |
| `lawc_healer_half_spent_timestamp_seconds` | gauge | none | when the settled sessions of this UTC month reached half of the cap; absent until then | W69 |
| `lawc_healer_sessions` | gauge | `month` | sessions started in each month, refused ones aside, from the month of the first one, at most 12 | W69 |
| `lawc_healer_spent_usd` | gauge | `month` | what each month's settled sessions cost; a month without one is absent, not 0 | W69 |
| `lawc_healer_recent_id` | gauge | `nth`, `source`, `incident` | the number of each of the newest 10 sessions, `01` the newest | W69 |
| `lawc_healer_recent` | gauge | `nth`, `figure` | of those sessions: `started`, `seconds`, `attempt`, `outcome`, `steps`, `tokens`, `spent_usd`, `pull_request`; what is not known is absent | W69 |
| `lawc_healer_read_timestamp_seconds` | gauge | none | when the worker last read the figures of W69; 0 until it did | W69 |

**The figures of W69 come from the tables** (`lawc.healer.metrics`). The worker reads them at its
start and every 30 seconds, also while the agent is off, so a restart loses nothing. `spent` and
`held` together are the sum that the cap is checked against: one function makes both. A lost
session is `held` at its whole cap, then `spent`. `outcome` is a code: 1 fix proposed, 2 part of a
fix, 3 no fix, 4 out of time, 5 failed, 6 worker stopped, 7 refused for the budget, 8 working, 9
finished without an outcome (its patch is being checked, or that was cut off), 10 report, no fix. No label holds a text of a session.

The worker sets both incident gauges from the `incident` table at start, after the
queue schema wait and the sweep of lost sessions, and after every incident change. The
session start is a timestamp, not an age, so it stays right between those refreshes:
the rule "law-collector: repair session lost" (`alerts/healer.json`) fires when
`time()` minus it passes 3600 s, twice the default `LAWC_HEALER_SESSION_TIMEOUT_SECONDS`
(change both together). The worker moves such an incident to `unhealed` itself
([repair agent §9](repair-agent.md#9-incidents)), so this rule fires only when that
cannot happen: a hung worker, or one that cannot reach Postgres. While no incident
exists the rules see no data and stay quiet (`noDataState: OK`).

### 7.4 The machine, the database and the job queue

The dashboard "law-collector: machine and worker" (section 8) reads these. The machine's own
figures (CPU, memory, disks, network, containers, the document store's share) come from the home
server's exporters, with `hostname="law-collector"`.

**From the worker** (`lawc.runs.machine_metrics`), read from Postgres at its start and every 30
seconds. All are gauges, but for the two in `_total`, which Postgres counts:

| Metric | Labels | Value |
| --- | --- | --- |
| `lawc_db_connections` | `program` | connections to the database now: `api`, `worker`, `backfills and other runs`, `other` |
| `lawc_db_connections_max` | | the most that Postgres accepts |
| `lawc_db_size_bytes` | | the size of the database |
| `lawc_db_part_bytes` | `part` | the 8 biggest parts and `everything else`; a part is a table with its long texts, or all indexes of a table (`expression: indexes`) |
| `lawc_db_transactions_total` | `result` | transactions since Postgres last reset its statistics: `committed`, `rolled back` |
| `lawc_db_blocks_total` | `source` | blocks read since then: from Postgres's `memory`, or from the `disk` (or the system's cache) |
| `lawc_db_longest_query_seconds` | | how long the oldest query that runs now has run |
| `lawc_db_waiting_for_lock` | | connections that wait for a lock now |
| `lawc_jobs` | `queue`, `state` | jobs now: `running`, `due` (waits for a free place), `later` (planned) |
| `lawc_jobs_at_once` | `queue` | how many jobs of the queue can run together |
| `lawc_jobs_longest_wait_seconds` | `queue` | how long the oldest due job has waited; 0 when none waits |
| `lawc_jobs_day` | `queue`, `result` | jobs that ended in the last 24 hours: `finished`, `failed`, or `cut short` by a worker that stopped, as for a deploy (a run then starts again as a new job) |
| `lawc_jobs_day_seconds` | `queue`, `figure` | how long the last try of those took: `half` of them at most this, and the `longest`; absent when none ended |
| `lawc_fetch_host_per_minute` | `portal` | requests a minute to the portal, by every process, in the last whole five minutes |
| `lawc_machine_read_timestamp_seconds` | | when the worker last read all of these; 0 until its first reading |

**From the API** (`lawc.api.traffic`):

| Metric | Type | Labels | Value |
| --- | --- | --- | --- |
| `lawc_http_requests_total` | counter | `surface`, `answer` | requests answered, by class of answer (`2xx` to `5xx`). Each is there from the start, at 0, so that the first failure after a deploy shows. The worker has them too, always 0: a query needs `role="api"` |
| `lawc_http_request_duration_seconds` | histogram | `surface` | the time to the end of the answer, with what a slow caller needs to send or receive (`lawc_http_request_duration_seconds_bucket` in a query) |

- **A program is known by its connection's name.** The `lawc` command sets `PGAPPNAME` to `lawc
  <command>`, which every connection of the process takes. A connection without such a name is `other`:
  a migration, `psql`, or a run on an older image.
- **`surface`** is `API` (`/v1`), `web app` (`/app`), `website`, or `check`: the health checks, which an
  uptime probe asks every 30 seconds. A request that Traefik answered itself, as during a deploy, is
  not counted.
- **Queues** have the names of the page: `collecting` (`runs`), `webhooks`, `finding new webhooks`
  (`webhook-dispatch`), `triage and upkeep` (`healer-triage`), `repair` (`healer`), `daily email` (`digest`), `topics` (`topics`).
- **No exporter for Postgres:** the worker reads what the page needs, so there is no container or
  password to look after. While the worker is down these figures are missing, and the page says so.
- **The jobs of a day** are found by the id of the last event before it, in a query of its own: with that
  id as a subquery, Postgres reads every job there ever was (240 ms on a year of jobs, against 8).
- **A reading that fails** changes nothing, and the log says so once. The database gives up each query
  after 8 seconds.
- **No label holds a query, a path, a key or an account.**

### 7.5 The daily email

| Metric | Type | Labels | Meaning |
| --- | --- | --- | --- |
| `lawc_digest_sends_total` | counter | `result` | tries to send [the daily email](daily-email.md): `sent` or `failed` |
| `lawc_digest_last_sent_timestamp_seconds` | gauge | none | when the last one was sent, from the job table when a worker starts; 0 when none is known |

### 7.6 The topics of documents

The job of [law topics](specs/270102-law-topics.md#4-when-jev-is-asked) sets these after each pass, every five minutes.

| Metric | Type | Labels | Meaning |
| --- | --- | --- | --- |
| `lawc_topics_documents_total` | counter | `result` | documents dealt with: `answered` (by a question), `settled` (without one) or `failed` |
| `lawc_topics_last_pass_ended` | gauge | `reason` | 1 for why the last pass ended: `done`, `cap`, `made_way`, `busy` or `stopped`. The last two stay during the pause after them |
| `lawc_topics_last_pass_timestamp_seconds` | gauge | none | when it ended, or when the worker started; 0 while topics are off |
| `lawc_topics_waiting` | gauge | none | documents that wait |
| `lawc_topics_oldest_waiting_timestamp_seconds` | gauge | none | since when the longest waits; 0 when none does |
| `lawc_topics_failing` | gauge | none | documents without an answer after five tries, tried once a day |
| `lawc_topics_spent_dollars`, `lawc_topics_cap_dollars` | gauge | none | the job's money this month, and its cap |

## 8. Grafana: dashboard and alert rules

`deploy/grafana/` holds files in Grafana's file-provisioning format; the owner loads
them into the home server's Grafana ([operations §8](operations.md#8-owner-steps)):

- `dashboards/law-collector-health.json`: one row per question. It reads Prometheus through a
  `datasource` variable; a `source` variable filters it to some sources, and `portal` to some portals.
  - *Is every source healthy?* First what needs a look: each source that was not published, why, and
    what to do. A source is late when no daily run was published for 26 hours; one that was just
    switched on is late until its first daily run. The table says so when all is well, and when the
    worker does not answer, so it is never empty. Then every source: its full name, country, what it
    holds, website, documents, when it is collected, when it last published, its state and its last 7
    days. Then the runs that are going on, and the age of the figures, which are old when it grows. Then
    whether the lists held all (section 4), for each source with a schedule. Then "Copied, not
    published", the sources that only keep copies: their last complete copy, and how fast the copies grow.
  - *What was collected?* Bars per day, one colour per country: documents, changed documents, and
    backfills with corrections.
  - *What went wrong?* Bars per day: runs by result, and documents that failed or are unverified.
  - *How fast is each portal asked?* A table: each portal's state, when it was last asked, the rate
    set, the rate reached over 24 hours, the ceiling and the problems of seven days. Then the requests
    and the problems per day, and a graph per portal of the rate set (dashed; when it is slowed the state
    says so) and the rate reached, on a scale that ends at its ceiling. A new portal gets its graph by
    itself. `lawc_fetch_host_reached` is 0 when no request was recorded in 24 hours, which is not a
    rate: the page says "none recorded" and draws no line. That is also so while a run collects on
    an image from before W61, which does not record its requests.
  - *Repair agent*: what it does now, this month's money spent and left, the incidents by state, the
    last 10 sessions with their outcome and cost, and the money per month with the cap as a line. A
    month without a session says "none yet this month", not $0. Every step of a session is in
    `lawc agent show <number>` ([repair agent §7.1](repair-agent.md#71-the-record-of-a-session)).

  The bars show 14 days, and the portals' problems seven, whatever the time range. Collecting happens
  once a day, so nothing is shown per hour, except how far a run is.
- `dashboards/law-collector-source.json`: the page of one source, behind its name. What it is, its
  document types with their counts, its last 10 runs, its portals and its bars per day.
- `dashboards/law-collector-machine.json`: whether the machine has room and keeps up, over 24 hours
  (the graph of the storage used always shows 30 days).
  - *Is there room?* Each place with data, its size, its maximum and when it is full at the pace of the
    last 3 days: the document store on the NAS, the database's disk and the machine's own. *Used* is all
    that is not free, as the alerts count it. On the two disks that includes the 5% that ext4 keeps for
    root (6.4 GB on the database's), so `df` shows less.
  - *Is the machine busy?* CPU and memory by container (all that is neither ours nor monitoring is
    "backfills and other runs", also one started with `docker compose run`), each container's memory against its own limit,
    the database's disk and the network. CPU leaves out the wait for a disk.
  - *How many requests?* Requests to us a minute (a gap: the API did not run), how fast we answer, and our requests to the portals.
  - *Is the database coping?* Connections by program with the maximum, what fills it, transactions.
  - *Is the worker keeping up?* Whether it answers, the jobs that wait, and the jobs of 24 hours.

  The network comes from cAdvisor (`id="/"`): node_exporter runs in a container there and sees only its
  own traffic.
- `alerts/health.json`: the alert rules, one group (`law-collector health`) in folder
  `law-collector`, evaluated every minute, each sending to the `Pushover` contact point.
- `alerts/healer.json`: the healer's rules, one group (`law-collector healer`) in the
  same folder, evaluated and routed the same way (the last four rows below).

**Alerting in plain words.** A Grafana alert rule runs a Prometheus query every minute
(query `A`), tests the result against a threshold (expression `T`), and fires for each
series (here: each source) that passes it. Firing sends a Pushover notification whose
text is the rule's `summary` annotation; when the series no longer passes, Grafana sends
a "resolved" one. "No data" means the query returned nothing (no source judged yet);
these rules treat that as normal, except "portals not read" and "daily email not sent", which fire, and
the three about texts and unknown names (section 9). Those keep the state that they had (`KeepLast`): their
figures fall only when a text is settled, so a figure that is away proves nothing, and the daily email does
not call the alert resolved. That holds while all sources are away together. With a second source that has these
figures, one source's figure could go while the other stays, and Grafana may then call the first one's alert
resolved: not tried, as only eu_cellar has them today. Look at this before a second source gets them.

| Rule | Query `A` | Fires when | What to do |
| --- | --- | --- | --- |
| law-collector: source stale | hours since `lawc_health_last_good_run_timestamp_seconds` | more than 36 h | look at the source's recent runs and their verdict reasons; a run may be quarantined, held or not running at all |
| law-collector: source blocked | `lawc_health_run_verdict{verdict="blocked"}` | 1 | the source refused us, or its portal was closed already; never work around it. See "portal closed" |
| law-collector: portal closed | `lawc_fetch_host_closed` | 1 | no process asks this portal any more, after a bot check, a login page, a 401, 402 or 403, or `lawc rates close`. Look at the page first (`lawc rates show HOST` gives its address); only the owner opens it ([operations §2.1](operations.md#21-a-portals-request-rate)). It fires within a minute or two, also for a backfill container, and resolves ten minutes after the portal is opened: the query looks ten minutes back, so a deploy does not end it. A portal that closes again within those ten minutes sends no new message: look at `lawc rates` ten minutes after opening one. A run the worker judged `blocked` raises "source blocked" as well |
| law-collector: portal asked for a long pause | `lawc_fetch_host_pause_seconds` | more than 3600 | a run waits at most an hour, so runs that need the portal stop. Collect again after the time in the message, or end the pause with `lawc rates resume` when the portal is known to be back. It resolves in the last hour of the pause |
| law-collector: trial of a rate finished | `lawc_fetch_trial_result` | 1 | the message says whether the rate held, the answer times before and during the trial, and the command for the next step or the cause. The owner decides about a next step. It comes about six minutes after the trial, when the last answers are counted. A trial that ends because its portal closes has no message: "portal closed" speaks. It resolves by itself after three hours or at the next `lawc rates set`; that second message means nothing more |
| law-collector: portals not read | `lawc_fetch_portals_read_timestamp_seconds` | more than 900 s ago, or no data for an hour | the worker could not read the state of the portals for 15 minutes, or no worker answers. The metrics above keep their old values then, so a portal that closes sends no message. Look at Postgres and at the worker's log; `lawc rates` shows the portals. The query takes the last hour, so it also fires for a worker that starts again and again, and not at a deploy |
| law-collector: portal key ends soon | days until `lawc_fetch_key_end_timestamp_seconds` | less than 14, also after the end | ask the portal for a new key, and give it to the worker ([operations §2.3](operations.md#23-a-portals-key)). It resolves ten minutes after the worker started with a key that ends later. A key that states no end has no alert: the first sign is then a 401 |
| law-collector: daily email not sent | `lawc_digest_last_sent_timestamp_seconds` | more than 26 h ago, or no data for an hour | the worker's log says why a try failed ([daily email §6](daily-email.md#6-when-it-does-not-come)). Load this rule only after the first email was sent: before it, the rule fires |
| law-collector: documents wait for topics | hours since the older of `lawc_topics_oldest_waiting_timestamp_seconds` and `lawc_topics_last_pass_timestamp_seconds` | more than 3 h | `lawc_topics_last_pass_ended` says why ([law topics §7](specs/270102-law-topics.md#7-cost-limits-and-failures)). Nothing else waits for topics |
| law-collector: run quarantined | `lawc_health_run_verdict{verdict="quarantined"}` | 1 | read the run's `verdict_reason`; the incident (W12) tracks the fix |
| law-collector: run held for review | `lawc_health_run_verdict{verdict="held"}` | 1 | the daily email and the dashboard say why it waits. Check the run's change summary, then `lawc release <run_id>`; for a new source over its first batch, [operations §2.5](operations.md#25-the-first-batch-of-a-new-source) comes first |
| law-collector: known documents missing | `lawc_source_lacking` | above 0 | nothing at once: what the run found is published, a daily run is made once more after three hours, and the next run reads the same days again. It resolves when a run is whole. When it stays for days, compare the source's list with the ids in the run's `stats.short` |
| law-collector: nothing found for three weekdays | `lawc_source_empty_weekdays` | above 2 | look whether the source still answers as it did. In 2026 no source had more than two (the EU at Easter) |
| law-collector: start stands still | days since `lawc_source_start_timestamp_seconds` | more than 14 | look at the held, quarantined and short runs. After 29 days nl_bwb and nl_op lose withdrawals (section 4). A run by hand with a later `--since` does not move the start |
| law-collector: moved on without documents | `lawc_source_never_came_back` | above 0 | after seven short days a run moved the start. Look whether the source still has the ids in its `stats.start_moved`. It resolves at the next whole run, which means nothing more |
| law-collector: published without documents | `lawc_source_new_failures` | above 0 | look at `failed_documents` and `unpublished` in the run's stats. An id under `unpublished` did not come back, or changed again, after a held, quarantined or failed run listed it. That list can be wrong, so look first whether those ids exist. A document that fails every day sends one message. It resolves at the next run without a new failure, which does not mean that the document came |
| law-collector: web page in place of a document | `lawc_health_run_web_pages` | above 0 | look at the page: its address and title are in the run's `error` (for a list), `failed_documents`, `look_back.failed_documents` or `look_back.error`. A notice of maintenance passes by itself; a page that asks for payment does not ([fetch layer §4.2](fetch-layer.md#42-a-web-page-in-place-of-a-document)). It resolves at the next run without one |
| law-collector: text differs from its file | `lawc_source_differing_texts` | above 0 | `docker compose -f compose.prod.yml run --rm --name lawc-check-texts worker check-texts <source> --open` names the texts, shows what differs and gives the official page. Our reader has a fault: correct it, then `lawc reparse --expressions`. Or the comparison is wrong: `--right` with a reason, and mend the comparison. Or the kind is `absent_file`: the source's own ZIP lacks a text that it names, so report it to the source, and then `--right` with that reason. It resolves when every text is right or settled (section 9) |
| law-collector: texts could not be compared | `lawc_source_uncompared_texts` | above 0 | nobody knows whether these texts are right. The same command gives the reason for each. It resolves when a later comparison of each works and finds no difference, or when a person compared it by hand (`--right`) |
| law-collector: unknown names in the files | `lawc_source_unknown_names` | above 0 | `docker compose -f compose.prod.yml run --rm --name lawc-check-texts worker check-texts <source> --unknown` gives each name and the first document with it. Look what it means, then add it to the lists in `second_reading.py`. It resolves when the lists have each name, which does not bring the document: a source with a list of decisions did not publish it, so collect it again ([collectors §5.1](collectors.md#51-the-marks-and-a-second-reading)) |
| law-collector: daily copy missed | hours since `lawc_source_last_copy_timestamp_seconds`, or before the first copy since `lawc_source_copies_since_timestamp_seconds` | more than 30 h | the source only keeps daily copies, and today's is not complete. Act today: what the portal changes before the next copy is lost. `lawc run <source>` goes on from today's run and says what is missing ([operations §2.4](operations.md#24-a-source-that-only-keeps-copies)). It fires six hours or less after the copy was due, when the worker has used its tries. It does not fire while today's copy takes turns with the other runs and yesterday's was complete (`lawc_source_copy_takes_turns`). A first copy of more than 30 hours raises it once. It resolves with the next complete copy |
| law-collector: incident unhealed | `lawc_healer_incidents{state="unhealed"}` | above 0 | the repair agent gave up; fix the collector by hand. `lawc agent list` shows its sessions, and `lawc agent show N` prints what it reported |
| law-collector: agent budget exhausted | `lawc_healer_agent_budget_exhausted` | 1 | no repair sessions until next month, or raise the cap |
| law-collector: fix proposed | `lawc_healer_incidents{state="fix_proposed"}` | above 0 | review the agent's pull request; it never merges itself |
| law-collector: incident partly healed | `lawc_healer_incidents{state="partly_healed"}` | above 0 | check the agent's draft pull request by hand: it says which fixtures still fail, which existing ones the patch changes, or which fault is not proven repaired |
| law-collector: repair agent at half of its month's money | `lawc_healer_month_usd`, `spent`, for three hours after `lawc_healer_half_spent_timestamp_seconds` | half of the cap is reached ($25) | look with `lawc agent list` whether the sessions are worth it. The agent goes on. It comes once a month: the tables say when half was reached, and the rule fires for three hours from then, also across a deploy or a gap in the data. Then it resolves by itself; that second message means nothing more |
| law-collector: repair session lost | seconds since `lawc_healer_investigating_since_timestamp_seconds` | more than 3600 | the worker is hung or can't reach Postgres ([§7.3](#73-the-healers-metrics-a-contract-for-w11-and-w12)) |

The held rule is not in the M1 plan's list; it is there because a held run publishes
nothing until the owner acts, and otherwise the owner would hear of it only 36 hours
later, from the stale rule.

**Labels.** The home server's Prometheus adds its own `host`, `hostname`, `instance`, `job` and `role`
to every series, and renames a metric's own `host` to `exported_host`. So no rule or panel groups by one
of the five (a test checks), and the metrics about a portal's pace name it in `portal`. "Portal closed"
still copies `exported_host` into `portal`, for a worker from before that name.

**Notification text.** Each rule's `summary` is the whole message, one line, such as
`nl_bwb: no publishable run for 41 h`. A value is read only inside
`{{ with $values.A }}…{{ else }}[no data]{{ end }}`: when Prometheus cannot be reached,
`$values` is empty, and an unguarded `$values.A.Value` makes Grafana send the raw
template text to the phone. `tests/health/test_health_grafana.py` checks this, that
every rule the plan asks for exists, and that every `lawc_` metric a query or panel
reads is listed in section 7.

**The data source.** The rules name Prometheus by uid (`cethp6u3gnwg0b`, the home
server's, from its reference export). If Grafana's uid differs, change it in every
rule's `datasourceUid`; the test checks that all rules use one uid.

**Testing the stale rule.** Waiting 36 hours to see it fire is slow. For an acceptance
test, duplicate the rule in Grafana's UI under another title, set the copy's threshold
`T` to a few minutes (`0.1` hours), wait for its Pushover message for a source whose last
good run is older than that, then delete the copy. The rule in `alerts/health.json` stays
at 36 hours: never commit a shorter threshold.

## 9. Does our text say the same as the file?

A file can be read without an error and still be misunderstood, for example when the source adds a mark
that the reader does not know, or leaves a cell of a table empty. No check above sees that. So a source can have a second
way of reading its files, which **shares no code with its reader**
([`lawc.runs.text_check`](../src/lawc/runs/text_check.py)). Every new source must have one, and nothing
that its reader makes of a file with an undecided mark is used ([collectors §5.1](collectors.md#51-the-marks-and-a-second-reading)). Of the sources of milestone 1 only `eu_cellar` has one
([`second_reading.py`](../src/lawc/collectors/eu_cellar/second_reading.py)), and the rest of this section is about it. Every run of it, also a
backfill or a correction, compares each text that it read with the file.

The comparison goes **in order**: each article, recital, annex and note of the file beside ours, and the text around
them, as one row of letters, figures and signs. The signs that count are a point, a comma or a colon between two
figures, a dash in front of a figure, between a figure and a word of its line, or behind a figure at the end of a line, and, everywhere, `%`, `‰`, `°`, `+`, `±`, `×`, `÷`, `=`, `≠`, `≈`, `<`, `>`, `≤`, `≥`, `√`, `/`, `^`, `_`, `∑`, `∏`, `∫`, `∆`, `∂`, `∞`, `∈`, `∃`, `∝`, `∼`, `~`, `≅`, `≡`, `≝`, `≪`, `≫`, `⩽`, `⩾`, `→`, `←`, `↑`, `↓`, `⇒`, `↔`, `●`, `○`, `□`, `■`, `☐`, `☑`, `☒`, `★`, `♂`, `♀`, `′`, `″`, `†`, `‡`, `§`, `&`, `*`, `#`, `@`, `№`, `®`, `©`, `™`, `¢`, `\`, `▌`, the signs
of the euro, pound, dollar and yen, and those of a font of its own (U+E000 to U+F8FF, such as boxes to tick). Any other sign does not count (see the end of this section). What cannot be placed is a difference. An alert gives the article and the words around the place, from the file and from our text.

| It finds | Example |
| --- | --- |
| `missing`: words or figures in force in the file that we do not show | a paragraph is dropped |
| `extra`: words or figures that we show and that are not in force in the file | text inside a deletion |
| `order`: the same letters in another order, or an article, recital or annex with another number or path than the file gives it | 12 and 21; two paragraphs, lines or rows changed places; `art_5` as `art_50`; an annex whose included files do not stand in the order of their own numbers, because two names can have changed places |
| `deleted`: the line of an article, recital or annex that a later act deleted | it is left out, names another act, or has the old text under it; or the line stands where nobody deleted anything |
| `signs`: the same letters with another sign | 12,5 and 125; 5 and −5 |
| `rows`: a row of a table with a value that is not in its column | an empty cell is dropped |
| `absent_file`: the ZIP includes a text by name and does not hold it, so our text lacks it. Where the names are on the wrong files, a text that the description sheet lists by itself never counts as the one that is meant | two annexes with only their titles. Only the source can mend it: report it there, then close it with `--right` and the reason |
| `contradicts`: the title of an article and its hidden number (`IDENTIFIER`) disagree in the file itself | "Article 2" with the number 3; "Article 9 ter" with 9AA |
| `other_number`: we give an annex or recital another number than its title has, by a rule of the reader | "ANNEX Ia" is `anx_2`, by its place; recital "27 bis" is 27, and one in bold has none |
| unknown names: a kind of change or an element that no stored file had before | the EU adds a mark |

**A text that differs is published all the same, with an alert** (the owner's choice, 2026-12-31). An
unknown name is no difference; the names of a file that the reader refused are looked at too.

**A sign of a formula that we show by its name** (`[IE]`, [eu-cellar](sources/eu-cellar.md)) is no difference
either, but it does not count as good: `signs_by_name` in the run's row has the number of texts with one,
and `check-texts` says how many the text has. The name must stand in a formula of the file, once for each time that we show it.

**A file that contradicts itself is no difference either.** When the title and the hidden number disagree, we
show the hidden one, and the comparison takes that as the file's number. The run counts it, the table has a
row with the article, which is never open, and `lawc check-texts <source> --contradicts` lists them. An article with a number that is neither the title's nor the hidden one is a
difference (`order`).

**Nor is a number that the reader chooses.** An annex has the number at the end of its title's first line, and its
place when there is none. Where the title names another one ("ANNEX III Vessels" in the second place), the run counts
the text under `other_number`, and `lawc check-texts <source> --other-number` lists them: 905 of 12,262 consolidated
files on 2026-12-31.

**What a later act deleted** has one line in our text: "Deleted by" and the act, in the text's language. The
comparison works out from the file which articles, recitals and annexes that are and which act took the last piece,
and compares the whole line. The name must be the beginning of that act's title in the file, up to its number, or its
CELEX number.

**What is written down.** The run's row has the counts (`stats.second_reading`,
[collectors §6](collectors.md#6-runs)). The table `text_check` has a row for each text that differs,
failed or could not be compared ([data model](data-model.md)). A row counts from when its run is
published, and **it stays open until the text is right**:

- after each daily run the open texts are compared again, as they are live at that moment, for at most
  three minutes; those first that waited longest. What was not reached stays open;
- a newer file settles a row only when it was compared and published;
- a text that was withdrawn has no open row;
- a person can say that our text is right. That counts for this file and this text of ours only (the row
  keeps the hash of both), and until a comparison finds another difference. One that fails finds none, so it
  leaves that word as it is. It is refused when the comparison now finds something else than what was
  written down, or when our text has changed since;
- when the comparison itself fails, a person can compare the text by hand and say so in the same way. The row
  then says "compared by hand";
- a text that could not even be tried, such as one whose file the store does not give, goes to the end of the
  queue, so that it does not take the three minutes each day;
- a row that opens while a comparison goes stays open: it speaks of a newer text;
- of two files of one document in one run the worst finding counts;
- a text without an id of its own, for a source that gives its versions none, stands under the id of its document;
- a document that stands under two laws can have two live texts (none had on 2027-01-01). When both differ, one
  word cannot cover them, and `--right` says so: correct the reader or the comparison, and compare again.

```
lawc check-texts eu_cellar DOCUMENT [DOCUMENT ...]    compare these now
lawc check-texts eu_cellar --open                     all that are open, without a limit in time
lawc check-texts eu_cellar --contradicts              all whose file is at odds with itself
lawc check-texts eu_cellar --other-number             all with another number than a title in the file
lawc check-texts eu_cellar --not-checked              all whose file nothing read a second time
lawc check-texts eu_cellar --unknown                  the names in the files that the code does not know
lawc check-texts eu_cellar DOCUMENT --right --by WHO --why TEXT
```

On the server it goes in a container of its own ([operations](operations.md)), never with `exec` in the
worker's: with a run in the same 1 GB, the two could fill it. In a run, one text is read and compared at a
time, and the worker does one run at a time.

It also gives the title and the official page of each text, or its number when it has no page.

The command asks the source for nothing, changes no published text, and writes what it finds into the
table. After a correction of many texts, `--open` settles them at once; the daily three minutes would take
days.

**A fault in the check never stops, holds or fails a run.** It is counted (`failed`) and has an alert of its
own. A comparison that takes more than 30 seconds, or meets a table that would fill the worker's memory, fails
as well. Those are seconds on the clock, so on a busy server a long text can fail that would pass on a quiet
one: its text is published, its row is open, the next daily run tries it again, and no earlier word of a person is lost. It goes in a thread, so the worker's other work goes on. A worker that stops waits at most 30 seconds
for it; a stop while the open texts are compared again leaves the run published and ended.

**What it cannot see:**

- a file that the reader refuses, for example one that is too large. It has no text to compare, is not
  counted as `checked`, and shows as a failed document of the run (section 4);
- a file above 128 MiB (`MAX_FILE`; 50 of 211,234 stored files on 2026-12-31, nearly all pictures). Its size is
  looked at before it is loaded, and it is written down as `not_checked`: a figure (`lawc_source_unread_texts`) and no alarm. The
  figure counts the texts that are live: a withdrawn one is not in it, and hides no other. (Until 2027-01-02 one withdrawn
  version of any source made it 0, so it can go up when that version goes live.) It
  began at 0 and grows only when a run or `check-texts` reads such a text again, so 0 does not say that
  every text was compared. After a change that makes such a file readable, `check-texts DOCUMENT` takes it out of
  the figure; a run does not;
- more than 50 unknown names in one run: `unknown_left_out` in its row counts the times that a text had another
  one, and `--unknown` says so;
- what both ways of reading misunderstand: the rules for deleted text are written twice, from one
  understanding of them;
- a file that is itself wrong at the source;
- XHTML files, and the other sources (`not_checked`; no key in the run's row);
- a sign that is not in the list above: any bracket or quotation mark, a semicolon, a multiplication dot, a space
  between two words, and where a line ends. Of those in it, a point, comma or colon that is not between two figures
  (also `.5` as `5`), and a dash with no figure beside it (`B − A`, a cell of a table with only a dash, the dash of a list);
- a dash or minus that moves over the end of a line or cell (`5 − | 6` as `5 | −6`);
- in which cell of a row a sign stands (`5 % | 7` as `5 | % 7`);
- two articles with one number that have changed their paths (`art_5` and `art_5@2`);
- the place of the text around the articles: it is compared as one text, also when it stands behind them all;
- words of an article's title that we leave out (`Article 7 (new)` without `(new)`);
- two annexes that the description sheet lists, each under the other's name, in a ZIP whose files do not state
  their own numbers. Where they state them, the difference is `order`;
- another number than the title has, when the article has no hidden number and its title a Roman one or more than one
  (`Article IV`, `Articles 4 and 5`, `Article IV a`);
- a listed text in the place of an included one that is not there, in a ZIP that has wrong names and more than one
  description sheet: then no sheet says which texts are listed;
- a hyphen that is a minus right behind the number in an article's title (`Article 7 -5 °C`): it is taken for the dash
  between the number and the words, by the reader too. A real minus sign is compared;
- a heading of an annex that has no title of its own, when its words stand somewhere in the annex, and a sign that is lost in it;
- how a formula is built: its brackets, and what is above and below a line. An index and a power are compared;
- whether a figure outside a formula is an index or a power, unless our text shows one in that article as such
  (`10^7`): then all of them are compared;
- to which word a note belongs: our text does not say it either;
- in which column a value stands when its table is inside a cell of another one, or sets whole articles or
  recitals side by side, as opinions do. The words are compared; we give one version after the other.

## 10. Known limits

- **A quiet day cannot be checked.** With fewer than 20 documents due, after a weekend for example, a list
  that lacks some of them is taken as whole. Two or three runs read the same document, so it is lost
  only when each of their lists lacks it. The EU's runs also look back 14 days
  ([collectors §6.5](collectors.md#65-the-look-back)).
- **A document that is new since the run before** is never due, so a list that lacks only new
  documents looks whole. The next run reads its last 48 hours again, and collects them if they are there. After
  a gap the older ones are lost.
- **A run that listed over 5,000 documents of one kind** (`listed.cut`) is not compared, unless a list
  before it was short; the runs after it are, with the ids that it kept. So after days of empty, quarantined or
  held runs, when the window is long, such a list moves the start and nothing says that it was not checked. Lost
  are the documents older than 48 hours that it lacked.
- **After days without any list** (the portal refused, or the runs were stopped) nothing says what the first
  list had to hold beyond the last run's own 48 hours. If it lacks documents of the days between, it moves the
  start past them.
- **What an unpublished run listed is not always compared** (section 4): not when it took another route, and not
  before the source's first whole run on its primary route. Of a run by hand with an earlier `--since` only the
  last 48 hours are.
- **A required field that is blank in a tiny run** (one of two documents) quarantines
  it: there is no minimum count.
- **Triage acts only on runs the worker runs** (section 6): an inline `lawc run` is
  judged and published, but no retry, fallback or incident follows from it.
- **A run outside the worker** (`lawc run`, `lawc reparse`, a one-off backfill container,
  [operations §2](operations.md#2-deploying-and-upgrading)) reaches the alerts through the
  database, within about 30 seconds (section 7.1): only its verdict, only while it is the source's
  latest judged run, and only for an enabled source. A run of a source that is not enabled, such as
  the first backfill of a new one, sends no message except "portal closed" (section 8): watch its log
  and its run row.

## 11. Verification

Verified on 2026-12-14 against Postgres 17 in the local stack with
`uv run pytest tests/health tests/pipeline/test_verdicts.py tests/pipeline/test_publish.py`:

- the acceptance runs (`test_health_acceptance.py`): healthy is `publishable`, volume halved
  is `publishable` since W77, all required values blank is `quarantined`, WAF responses are
  `blocked` (even when the run failed), and a busy day of four times the median with
  field rates intact is `publishable`; the same through `publish_run` against
  Postgres, with a baseline the evaluator reads from the database
- early rejection (`test_health_screening.py`, 2026-12-25): for each check of rules 1 to
  3, `screen` gives the same verdict, reason, causes and triage as `assess`, whatever the
  changed share; it says nothing about a publishable or held run
- 2026-12-30 (W77), `test_health_short_runs.py`, through the whole pipeline: the limits of 20 documents
  and 80%, the start that stays, the end after seven short days, an empty run and one with a later
  start that never move the start; the retry and an incident over an empty weekend (`tests/runs/test_run_jobs.py`); the figures
  that the alerts read (`tests/runs/test_source_metrics.py`)
- each signal and check (`test_health_signals.py`, `test_health_checks.py`), the
  baseline query and the triage hook (`test_health_baseline.py`), triage
  (`test_health_triage.py`), metrics (`test_health_metrics.py`), the thresholds against
  the settings (`test_health_thresholds.py`), and the Grafana files
  (`test_health_grafana.py`)
- `tests/runs/test_machine_metrics.py` and `tests/api/test_api_traffic.py`: the figures of section 7.4
- `default_verdict_provider()` returns the health evaluator, and `held` results exactly
  when W6's hold rule says so for a run without unverified documents and within its first batch
  (`tests/pipeline/test_verdicts.py`, `tests/pipeline/test_first_batch.py`)
- 2026-12-18 (W34), `test_health_unverified.py`: unverified documents are not fetch
  failures; a rate at the limit publishes, one over it is `held` (never quarantined) with
  `await_release`; a quarantine still wins; backfills use the backfill limit and other
  runs the daily one; both settings are in `config.py` and `.env.example`. The nl_bwb
  stale-manifest test holds a real run and publishes it with `lawc release`
  ([nl_bwb §8](sources/nl-bwb.md#8-verification))
- the gauges follow the stored verdict (`test_health_stored_verdict.py`, and the
  health-gauge tests in `tests/pipeline/test_publish.py`): after an apply failure, a
  provider or a baseline query that raises, and a hook that raises, the verdict gauge
  shows `quarantined` and the last-good gauge stays; a transaction that fails moves
  nothing; a published run, and a released held run, advance the last good run, and
  releasing an older run leaves a newer run's verdict shown
- 2026-12-23 (W42), a restarted worker's gauges: `test_health_restore_verdicts.py` (the
  latest judged run's verdict is shown, by id, a failed run counts, a run with no verdict
  is skipped, a source with none gets no series, and an in-worker release of a restored
  held run shows `publishable`), the worker's restore tests in `tests/runs/test_worker.py`
  (the start order, enabled sources only for the verdict and the last-good gauges, and a
  restore that fails is logged while the worker keeps starting), and the last-good
  restore in `test_health_baseline.py`
