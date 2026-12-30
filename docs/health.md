# Health checks, verdicts, metrics and alerts

**Status:** active. **Last updated:** 2026-12-30. **Last verified:** 2026-12-30 (§7: [worker](../tests/runs/test_worker.py); §7.4: [machine](../tests/runs/test_machine_metrics.py); §8: [dashboards](../tests/health/test_health_grafana.py)); 2026-12-29 (§2: [re-parse](../tests/runs/test_reparse.py); §3: [rejection](../tests/health/test_health_screening.py); §6: [jobs](../tests/runs/test_run_jobs.py); §7.2: [figures](../tests/runs/test_source_metrics.py); §7.3: [the repair agent](../tests/healer/test_record.py)). **Covers:** `src/lawc/health/**`, `deploy/grafana/**`. **Supersedes:** none.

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
compares the volume with the source's own recent history, and gives one of four
verdicts: `publishable`, `quarantined`, `blocked`, or `held` (W6's hold rule, which the
evaluator keeps, or too many documents whose declared hash is stale: `unverified`). It then **triages** the run: a list of actions such as "retry",
"back off and alert" or "open an incident", which the worker's triage job carries out (W12). Once the
pipeline has stored a verdict, a few Prometheus metrics show it, and Grafana alert rules
on those metrics send a Pushover notification when a source is stale, blocked,
quarantined or held.

## 2. Signals

A signal is one measurement of a run. All of them come from the `run` row, except the
share of documents changed, which comes from the change summary the pipeline computes by
applying the run; nothing is fetched again.

| Signal | Read from | What it is |
| --- | --- | --- |
| Volume | `run.discovered_count` | documents and withdrawals the source listed (duplicates excluded) |
| Volume baseline | earlier runs (section 4) | median and MAD of the volume of comparable earlier runs |
| Null rate per required field | `run.stats["required_fields"]` | `blank / total` for each `health.required_fields` path |
| Parse and schema failures | `run.stats["failures"]` | (`parse` + `invalid_document`) / `run.fetched_count` |
| Fetch failures | `run.stats["failures"]` | (`fetch` + `hash_mismatch` + `host_not_allowed` + `snapshot_missing` + `snapshot_ambiguous` + `not_rediscovered`) / documents the run tried to fetch. The last three come only from a re-parse, whose documents are read from storage; `not_rediscovered` is a parse failure the re-parsed run recorded that its replayed discovery left out ([collectors §6.1](collectors.md#61-re-parsing-a-runs-failures-lawc-reparse)) |
| Unverified rate | `run.stats["unverified"]` | documents kept as `unverified` / `run.fetched_count`: their source declared a size and hash that both differ from the file it serves, a stale record ([fetch layer §4.1](fetch-layer.md#41-declared-hashes-and-integrity)). They were fetched, so they are not fetch failures |
| Status-class mix | `run.stats["fetch_outcomes"]` | fetch-layer outcomes counted: `ok`, `not_modified`, `no_content`, `blocked`, `not_found`, `gone`, `throttled`, `error` |
| Blocked | `fetch_outcomes["blocked"]` | requests refused by a WAF, a bot challenge or a 403 |
| Stopped | `run.stats["stopped"]` | the run ended early through no fault of its collector: it lost its run lock (`lock`), Postgres stayed away (`database`), or a portal asked for too long a wait (`pause`, with the portal in `stopped_host`) |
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
|   | `parse_failures` | the parse failure rate is above `health_parse_failure_rate_max` | `quarantined` |
|   | `null_rate` | a required field's blank rate is above `health_null_rate_max` | `quarantined` |
|   | `fetch_failures` | the fetch failure rate is above `health_fetch_failure_rate_max` | `quarantined` |
|   | `volume` | the volume is anomalously low (section 4) | `quarantined` |
| 4 | `unverified` | the unverified rate is above `health_unverified_rate_max` (daily and manual runs) or `health_unverified_rate_max_backfill` (backfills) | `held` |
| 5 | W6's `hold_rule` | the changed share is above `health.change_threshold`, or the run corrects published documents ([collectors §6.4](collectors.md#64-correcting-published-documents-lawc-reparse---expressions)) | `held` |
| - | none of the above | | `publishable` |

The checks in row 3 form one rule: all of them run, and the reason lists every one
that failed, so the healer sees the whole picture.

**Rules 1 to 3 are decided before the run is applied.** They read only the run's own
statistics and the baseline, so `HealthEvaluator.screen` judges them first, and a run
they reject writes none of its documents ([pipeline
§2.1](pipeline.md#21-rejecting-a-run-before-it-is-applied)). Every other run is applied,
and `HealthEvaluator.judge` then goes through all five rules, because the summary of a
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
nothing is published and the raw data stays staged`. A publishable run's reason says
what was compared, and notes a busy day.

## 4. The volume baseline

**Which runs count.** The baseline is the same source's earlier runs that:

- started in the 28 days before this run (`health_baseline_days`);
- succeeded and were judged `publishable` (released held runs included), so a broken
  day never becomes the norm;
- were not backfills (a backfill's volume depends on its window),
- started on the **same weekday** as this run, in the source's schedule timezone, and
- were the last such run of their day, in that timezone. Three runs by hand on one day say nothing
  about three weeks.

The weekday matters because publications follow the working week: a Sunday gazette
run finds far fewer items than a Tuesday one, and comparing it with a mixed median
would quarantine every weekend. 28 days gives up to four runs per weekday.

**Too few runs.** With fewer than `health_baseline_min_runs` (3) such runs, as for a
new source in its first three weeks, the evaluator uses the band in `source.toml`
instead: a volume below `health.volume_min` quarantines. A volume above
`health.volume_max` is only noted.

**Median and MAD, in plain words.** The median is the middle value of the earlier
volumes; one strange day cannot move it. The MAD (median absolute deviation) is the
median distance of those volumes from their median: how much the volume normally
wobbles. The evaluator turns the gap between today's volume and the median into a
robust score, `(volume − median) / scale`, where `scale` is `1.4826 × MAD` (which makes
the score comparable with a standard deviation), but never less than 10% of the median
or 1 document. The floor matters when the history is constant: then the MAD is 0, and
without a floor a dip of one document would score minus infinity.

**When the volume quarantines.** Only on the low side, and only when both hold:

- the volume is below `health_volume_min_ratio` (60%) of the median, and
- the robust score is at or below `−health_volume_z` (−3.5).

| History (same weekday) | Today | Score | Verdict |
| --- | --- | --- | --- |
| 100, 98, 102, 100 | 50 (halved) | about −5 | `quarantined` |
| 100, 98, 102, 100 | 95 (a small dip) | about −0.5 | publishable |
| 100, 98, 102, 100 | 400 (a busy day) | about +30 | publishable, noted |
| 40, 100, 160, 100 | 50 | about −1.1 | publishable: normal wobble |

**A high volume never quarantines.** A busy day (a large consolidation, the year's
first Official Journal) is real; the reason notes it and the documents gauge shows it.
If a busy day also changes too much of the collection, W6's hold rule holds it.

**A lasting drop does not quarantine forever.** A quarantined run does not move
discovery forward (the pipeline rediscovers from the last *published* run), so after a
real, lasting drop each run covers a longer window and its volume climbs back towards
the baseline's level. At the latest, 28 days after the last good run no comparable run
is left in the window and the `source.toml` band applies. The owner is alerted on each
quarantined run meanwhile.

## 5. Thresholds

The thresholds are settings (`src/lawc/config.py`, `.env.example`), read once per
process when `default_verdict_provider()` builds the evaluator.

| Setting | Default | Meaning |
| --- | --- | --- |
| `LAWC_HEALTH_BASELINE_DAYS` | 28 | how far back the baseline looks |
| `LAWC_HEALTH_BASELINE_MIN_RUNS` | 3 | runs on the same weekday needed before the baseline replaces the band |
| `LAWC_HEALTH_VOLUME_MIN_RATIO` | 0.6 | a volume below this share of the median may quarantine |
| `LAWC_HEALTH_VOLUME_Z` | 3.5 | and only if its robust score is at or below minus this |
| `LAWC_HEALTH_NULL_RATE_MAX` | 0.2 | the highest blank rate a required field may have |
| `LAWC_HEALTH_PARSE_FAILURE_RATE_MAX` | 0.05 | the highest share of fetched documents that may fail to parse |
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
| `held` | too much changed at once, too many unverified documents, or a correction of published documents | `await_release`: the owner reviews it and runs `lawc release` |
| `blocked` | WAF, bot challenge, 403 | `back_off_and_alert` |
| `quarantined` | transient: the failures are network errors, 5xx or 429, or the run was stopped (`lock`, `database`, `pause`) | `quarantine`, `retry`; the triage job turns a second one into a fallback past the failing host (below) |
| `quarantined` | drift: anything else (parse failures, blank fields, schema drift, low volume, 404s, a collector error) | `quarantine`, `try_fallback_route`, `open_incident` |

A failure counts as transient when the run's `error` and `throttled` fetch outcomes
outnumber its `not_found` and `gone` ones and no document failed a hash or host check.
`error` is every answer without an outcome of its own, so a 401 counts as transient too.
A run that did not complete because it was stopped (section 2) is transient whatever its
counts are, unless a document failed a hash or host check: the 404s it met before that say
nothing about why it stopped (W61).
Triage looks only at the deciding rule's checks: for a run that did not complete, that
is the completion rule alone, because its other counts are partial.

**When a retry fails too.** A transient decision carries `failing_host`: the host with the
most `error` and `throttled` outcomes in `stats.fetch_outcomes_by_host`. For a run stopped
by a pause it is the host that asked for the pause, and for one stopped by its lock or the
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
values live in the process. Every merge to `main` restarts the worker (What's Up Docker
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
waits for `lawc release`.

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
| `lawc_source_state` | `source`, `runs`, `state`, `check` | 1. `runs`: `daily at 06:30`, `on a schedule` or `by hand`. `state` of the latest judged run: `published`, `held`, `rejected`, `refused`, or `none` yet. `check`: the check that decided |
| `lawc_source_state_run_id` | `source` | the id of that run |
| `lawc_source_last_published_timestamp_seconds` | `source` | when the latest published run finished, of any kind |
| `lawc_source_last_daily_timestamp_seconds` | `source` | when the latest published *daily* run finished; a run by hand does not count |
| `lawc_source_day_result` | `source`, `day` | what became of the last run that ended on each of the last 7 days, as a code (below) |
| `lawc_source_recent` | `source`, `nth`, `figure` | the newest 10 runs, `01` the newest: `run` (a code, below), `started`, `seconds`, `documents`, `changed`, `failed` |
| `lawc_source_day` | `source`, `kind`, `figure`, `day` | documents of the runs that ended that day: `documents` (read), `changed` (changed or withdrawn, by published runs only), `failed`, `unverified` |
| `lawc_source_day_runs` | `source`, `result`, `day` | runs that ended that day: a state above, or `stopped` (cancelled, or its process died) |
| `lawc_run_documents` | `source`, `kind` | what a run that is collecting or being published has staged so far |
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

- **A source adds 69 series, 1 per portal and 2 per document type** with W67, whatever happens: 109
  for nl_bwb, the most. A place in a list is a label (`nth`), never a run's id.
- **The hourly count has a loop of its own.** The worker's start, its runs and the readings of every 30
  seconds never wait for it; a stop cuts it off and gives it one second to close its connection. The database ends it after 50 seconds, for that transaction
  only, and the worker gives it up after 60. The last counts then stay, with their time, and it tries
  again in five minutes.
- **A type without a name** in `[about.types]` counts as `other`, so a new one is noticed. A type
  without documents has no series.

- **No alert reads them** (a test checks): a source without a schedule would alert for nothing.
- **No label holds text from the database.** A verdict's reason can quote a document, and some name
  private people. `check` is a word from a fixed list (`lawc.health.causes`); the reason stays in
  `run.verdict_reason`. Names and types come from `source.toml`.
- **A held run that still waits comes first,** also when a later run was judged. It waits until it
  is released, or until a later published run read at least the same days on the same route, without
  a failure (for a correction: until a later correction is published). When the tables cannot tell,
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
finished without an outcome (its patch is being checked, or that was cut off). No label holds a text of a session.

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
  (`webhook-dispatch`), `triage and upkeep` (`healer-triage`), `repair` (`healer`).
- **No exporter for Postgres:** the worker reads what the page needs, so there is no container or
  password to look after. While the worker is down these figures are missing, and the page says so.
- **The jobs of a day** are found by the id of the last event before it, in a query of its own: with that
  id as a subquery, Postgres reads every job there ever was (240 ms on a year of jobs, against 8).
- **A reading that fails** changes nothing, and the log says so once. The database gives up each query
  after 8 seconds.
- **No label holds a query, a path, a key or an account.**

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
    days. Then the runs that are going on, and the age of the figures, which are old when it grows.
  - *What was collected?* Bars per day, one colour per country: documents, changed documents, and
    backfills with corrections.
  - *What went wrong?* Bars per day: runs by result, and documents that failed or are unverified.
  - *How fast is each portal asked?* A table: each portal's state, when it was last asked, the rate
    set, the rate reached over 24 hours, the ceiling and the problems of seven days. Then the requests
    and the problems per day, and a graph per portal of the rate set (dashed; at half speed the state
    says so) and the rate reached, on a scale that ends at its ceiling. A new portal gets its graph by
    itself. `lawc_fetch_host_reached` is 0 when no request was recorded in 24 hours, which is not a
    rate: the page says "none recorded" and draws no line. That is also so while a run collects on
    an image from before W61, which does not record its requests.
  - *Repair agent*: what it does now, this month's money spent and left, the incidents by state, the
    last 10 sessions with their outcome and cost, and the money per month with the cap as a line. A
    month without a session says "none yet this month", not $0. Every step of a session is in
    `lawc agent show` ([repair agent §7.1](repair-agent.md#71-the-record-of-a-session)).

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
these rules treat that as normal, except "portals not read".

| Rule | Query `A` | Fires when | What to do |
| --- | --- | --- | --- |
| law-collector: source stale | hours since `lawc_health_last_good_run_timestamp_seconds` | more than 36 h | look at the source's recent runs and their verdict reasons; a run may be quarantined, held or not running at all |
| law-collector: source blocked | `lawc_health_run_verdict{verdict="blocked"}` | 1 | the source refused us, or its portal was closed already; never work around it. See "portal closed" |
| law-collector: portal closed | `lawc_fetch_host_closed` | 1 | no process asks this portal any more, after a bot check, a 403 or `lawc rates close`; only the owner opens it ([operations §2.1](operations.md#21-a-portals-request-rate)). It fires within a minute or two, also for a backfill container, and resolves ten minutes after the portal is opened: the query looks ten minutes back, so a deploy does not end it. A portal that closes again within those ten minutes sends no new message: look at `lawc rates` ten minutes after opening one. A run the worker judged `blocked` raises "source blocked" as well |
| law-collector: portal asked for a long pause | `lawc_fetch_host_pause_seconds` | more than 3600 | a run waits at most an hour, so runs that need the portal stop. Collect again after the time in the message, or end the pause with `lawc rates resume` when the portal is known to be back. It resolves in the last hour of the pause |
| law-collector: trial of a rate finished | `lawc_fetch_trial_result` | 1 | the message says whether the rate held, the answer times before and during the trial, and the command for the next step or the cause. The owner decides about a next step. It comes about six minutes after the trial, when the last answers are counted. A trial that ends because its portal closes has no message: "portal closed" speaks. It resolves by itself after three hours or at the next `lawc rates set`; that second message means nothing more |
| law-collector: portals not read | `lawc_fetch_portals_read_timestamp_seconds` | more than 900 s ago, or no data for an hour | the worker could not read the state of the portals for 15 minutes, or no worker answers. The metrics above keep their old values then, so a portal that closes sends no message. Look at Postgres and at the worker's log; `lawc rates` shows the portals. The query takes the last hour, so it also fires for a worker that starts again and again, and not at a deploy |
| law-collector: run quarantined | `lawc_health_run_verdict{verdict="quarantined"}` | 1 | read the run's `verdict_reason`; the incident (W12) tracks the fix |
| law-collector: run held for review | `lawc_health_run_verdict{verdict="held"}` | 1 | check the run's change summary, then `lawc release <run_id>` |
| law-collector: incident unhealed | `lawc_healer_incidents{state="unhealed"}` | above 0 | the repair agent gave up; fix the collector by hand |
| law-collector: agent budget exhausted | `lawc_healer_agent_budget_exhausted` | 1 | no repair sessions until next month, or raise the cap |
| law-collector: fix proposed | `lawc_healer_incidents{state="fix_proposed"}` | above 0 | review the agent's pull request; it never merges itself |
| law-collector: incident partly healed | `lawc_healer_incidents{state="partly_healed"}` | above 0 | review the agent's draft pull request, and fix the fields still failing by hand |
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

## 9. Known limits

- **One baseline per weekday,** not per route: a run on a fallback route is compared
  with the primary route's volume.
- **Public holidays** look like a low-volume weekday and quarantine that day's run
  (and alert). The next run rediscovers its items.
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

## 10. Verification

Verified on 2026-12-14 against Postgres 17 in the local stack with
`uv run pytest tests/health tests/pipeline/test_verdicts.py tests/pipeline/test_publish.py`:

- the acceptance runs (`test_health_acceptance.py`): healthy is `publishable`, volume halved
  is `quarantined`, all required values blank is `quarantined`, WAF responses are
  `blocked` (even when the run failed), and a busy day of four times the median with
  field rates intact is `publishable`; the same through `publish_run` against
  Postgres, with a baseline the evaluator reads from the database
- early rejection (`test_health_screening.py`, 2026-12-25): for each check of rules 1 to
  3, `screen` gives the same verdict, reason, causes and triage as `assess`, whatever the
  changed share; it says nothing about a publishable or held run
- each signal and check (`test_health_signals.py`, `test_health_checks.py`), the
  baseline query and the triage hook (`test_health_baseline.py`), triage
  (`test_health_triage.py`), metrics (`test_health_metrics.py`), the thresholds against
  the settings (`test_health_thresholds.py`), and the Grafana files
  (`test_health_grafana.py`)
- `tests/runs/test_machine_metrics.py` and `tests/api/test_api_traffic.py`: the figures of section 7.4
- `default_verdict_provider()` returns the health evaluator, and `held` results exactly
  when W6's hold rule says so for a run without unverified documents
  (`tests/pipeline/test_verdicts.py`)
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
