# W12: incidents, fix pull requests and heal-status alerts

> Purpose
>
> Records how W12 was built on 2026-12-15, in two phases: the incident lifecycle, the
> heal driver and the GitHub App (phase 1), then the worker's triage and heal jobs and
> the weekend 204 (phase 2). It covers the decisions the plan did not settle.

## 1. Phase 1: incidents, the driver and pull requests

- **Incidents are a protocol with two stores.** `IncidentStore` has `SqlIncidentStore`
  (the `incident` table, migration `0007`) and `InMemoryIncidentStore` (the fake).
  Tests run each store test against both.
- **Six states and one table.** `TRANSITIONS` lists every allowed move. Any other move
  raises `InvalidTransitionError`. `healed` is final: a later failure opens a new
  incident.
- **One active incident per source.** A partial unique index on `source_key`, where
  the state is not `healed`, enforces it. A second failure joins the active incident.
- **Every move is a compare-and-set.** A save succeeds only if the stored state is
  still the one read, so two workers cannot both move one incident.
- **The gauge exports every state, zeros included.** `lawc_healer_incidents{source,state}`
  has a series for every state of every source seen, so an alert resolves when its
  count falls to 0.
- **The driver does nothing while the healer is off.** Otherwise it runs one session
  through W11's `run_budgeted_session`. It replays the patch on the host, in a
  read-only container with no network. All fixtures pass: `fix_proposed`. Some pass:
  `partly_healed`. None pass, or no patch: `unhealed`.
- **Python never reads the GitHub App's key.** `openssl dgst -sign` signs the JWT with
  the key file. `_request` refuses `PUT` and any merge path, so the App cannot merge.

## 2. Phase 2: the worker's triage and heal jobs

- **The hook only queues.** W10 calls `on_triage` inside the publish transaction,
  before the verdict is written. `SqlIncidentStore` commits in sessions of its own, so
  calling the tracker there would commit incident changes even when the publish rolls
  back. The hook queues `lawc.healer.triage` instead, and nothing else.
- **The triage job trusts the stored verdict, not the decision.** procrastinate's
  insert commits on its own connection, so the job can exist without the publish.
  While the run's verdict is NULL, the job looks again every 30 seconds, 20 times, then
  drops the decision. A stored verdict or reason that differs from the decision (the
  pipeline failed closed) drops it too. A test makes the provider raise after the hook:
  without the check, that publish healed an open incident.
- **Two seams were ruled out.** The first was deferring through the publish
  transaction's own connection (procrastinate 3.12 accepts one). It fails because the
  hook runs inside the savepoint, which a non-publishable verdict rolls back. The other
  was overriding `HealthEvaluator.record_outcome`, which runs after the commit. It
  fails because that method is synchronous and reads the evaluator's private state.
- **Triage always runs; the kill switch gates heal jobs only.** The coordinator
  accepted this (SURPRISE 14). Incidents, retries and fallback routes work while the
  agent is off. With `LAWC_HEALER_ENABLED=false` nothing queues a heal job at all.
- **Automatic runs are bounded by the run table, not by a counter.** The triage job
  counts the source's quarantined runs since the later of two times: its last
  publishable run, and the start of the window (`LAWC_HEALER_RETRY_WINDOW_SECONDS`,
  6 hours). Past `LAWC_HEALER_RETRY_LIMIT` (3), it queues nothing. Below the limit, the
  delay starts at `LAWC_HEALER_RETRY_DELAY_SECONDS` (300) and doubles per counted
  failure. Every automatic run that fails adds a row, so the loop ends without any new
  state. The run keeps the failed run's kind; a backfill is not run again.
- **Two queues of their own, one job at a time each.** `healer-triage` takes the short
  triage jobs, so they never wait behind a run or a heal. `healer` takes heal
  sessions, so a 30-minute session holds up nothing but the next heal. W15's three
  queues are unchanged; the worker now runs five workers.
- **A heal holds no lock a run needs.** The heal job has only a queueing lock,
  `lawc.heal:<source>`: at most one waits per source. It takes no procrastinate
  `lock`: procrastinate leaves a killed worker's job `doing`, and such a lock would
  block later heals for good. Tests show a run of the source going ahead during a
  session, and no pooled connection checked out across one.
- **The driver is built lazily**, as W15 builds its webhook runtime. A worker with the
  healer off, or without `LAWC_HEALER_BUNDLE_DIR`, still collects and triages. A heal
  job then fails with the reason.
- **A publish during a session leaves the incident alone.** `investigating` cannot
  move to `healed`, so `on_triage` returns the incident unchanged while a session
  runs. The session's outcome stands, and the next publishable run closes the
  incident.
- **The gauge is set at worker start**, after the queue schema wait, so a restarted
  worker shows every stored incident. A failure there is logged; the worker carries on.
- **Heal attempts are capped per incident.** An `unhealed` incident that a new failure
  joins was queued for healing again. A source broken for a week then bought a paid
  session per failing run, limited only by the $50 monthly budget. Now an incident gets
  at most `LAWC_HEALER_MAX_ATTEMPTS_PER_INCIDENT` sessions (2), checked in two places:
  - the triage job queues no heal job past it;
  - the driver refuses past it too, so a heal job queued before the cap was reached
    starts no further session.
  The driver logs one warning when the last allowed session ends `unhealed`. The
  incident stays `unhealed`, so the existing alert covers it.

## 3. The weekend 204 (plan §10)

- A day with no BWB event file answers 301 to the repository root, which answers 204.
  The fetch layer called that `error`, and W10's triage read it as transient.
- **`FetchOutcome.NO_CONTENT`** is now the outcome for a 204 the host does not
  declare. It is not a success, nothing is stored, and it is not retried. W10's
  transient and persistent tuples are unchanged, so they ignore it.
- **The database needed it too.** `fetch_state.last_outcome` has a CHECK constraint, and
  storing `no_content` failed a whole run (an nl_bwb test showed it). The coordinator
  granted option C (SURPRISE 15): `0007` widens the CHECK, and its downgrade first
  turns stored `no_content` rows into `error`. A new test compares every text-valued
  CHECK with its model enum, because the drift test does not compare CHECKs.
- The nl_bwb collector still finds the empty day by the redirect to the root
  (`final_url`). Its existing test, `test_a_missing_event_file_is_no_events`, still
  passes.

## 4. Attempt 2: the gate's findings

The gate returned CHANGES with three blocking findings and four cheap fold-ins. Each fix
started with a test that failed for the reason the gate gave.

**Lost sessions (blocking 1).** A worker killed mid-session left its incident
`investigating` for good, with no alert.
- *A dedicated timestamp, not `updated_at`.* A failing run that joins the incident moves
  `updated_at`, so a source failing every few minutes (retries) would keep a dead
  session looking alive. `incident.investigating_since` is set exactly while
  `investigating` (a CHECK says so) and only a transition sets it. It went into `0007`
  itself, since W12 has not merged: a local database that already ran the old `0007`
  needs `alembic downgrade 0006` and `upgrade head` (no data worth keeping there yet).
- *Twice the session timeout, from settings.* `IncidentTracker(stale_after=...)`;
  `HealerRuntime.from_settings` passes `2 x LAWC_HEALER_SESSION_TIMEOUT_SECONDS`. No new
  setting.
- *`investigating -> unhealed` was already in `TRANSITIONS`*, as the move of a session
  that gives up. `investigating -> healed` stays out: a publishable run first sweeps a
  stale incident to `unhealed` ("session lost"), then heals it, so the history shows
  both. A live session still keeps a publishable run from closing its incident.
- *Where it sweeps:* at worker start (before the gauge, logged not raised), and at the
  start of every triage and heal job. The heal job sweeping first means a heal queued for
  a lost session's incident heals it again. A lost session keeps its attempt: it may
  have cost money.
- *The alert reads a timestamp, not an age.*
  `lawc_healer_investigating_since_timestamp_seconds{source}` (0 when none) stays right
  between refreshes; the rule fires on `time() -` it past 3600 s. The rule hard-codes
  twice the default timeout, documented beside the setting; exporting the threshold as
  a metric seemed more than the problem needs. The sweep makes this rule a backstop for
  a hung worker.

**Mentions and keywords (blocking 2).** Paths in a patch are limited to
`[A-Za-z0-9_./-]` (after the `a/`/`b/` and package checks). All agent text in the body
goes through `_inert`: a zero-width space after `@`, inside `#12` (so also
`owner/repo#12`), `GH-12`, the nine closing keywords and `github.com`. `&` is escaped
too, so `&#64;` cannot spell a mention. `_cell` also turns backticks into `'`, so a
name cannot end its code span. The title goes through `_inert` as well, though only
host text reaches it. The test helper `live_references` checks the whole body, so the
host's own wording avoids the keywords ("a partial repair", not "a partial fix").

**A faked replay (blocking 3): the recommended design, adopted as briefed.**
- The container runs `python -m lawc.healer.driver parse-fixtures <source> <nonce>` from
  the bundle's unpatched copy of the module, and prints parsed documents (or the
  ParseError's text, or an error) as one JSON line between nonce markers. No verdict.
- `prepare_replay` lists the fixtures from the registry's own copy of the source, puts
  back each existing raw and meta file, lists every existing fixture file the patch
  changed or deleted, and removes every `*.expected.json` from the mounted tree.
- `judge_replay` compares each document with the host's expected file using
  `lawc.runs.replay.compare` (read only, reused). Every expected fixture needs exactly
  one result; missing, repeated and unknown ones fail. One well-formed block only.
- A fixture the patch adds is replayed against the patch's own expected file and marked
  "(new)": that is how the agent adds the failing form, and the reviewer checks it.
- A patch that changes or deletes any existing fixture file (raw, meta or expected, a
  little wider than the gate asked) is `partly_healed` at most, a draft, with the files
  listed first under a warning.
- What is left: the patched code shares the parse step's process, so it can print a
  block of its own with the right nonce. It passes only with the right documents, which
  means hard-coding the expected output in the diff.
- The trick tests run the container's command for real in a subprocess
  (`LocalDocker`), so a patch's own prints and `os._exit` are in play. Against the old
  code all four gave `fix_proposed`.
- Criterion 3's partial patch changed: it used to edit an expected file, which is now
  a tampering case. It now drops the toy-2 headings, so `schema_v2` fails (3 of 4).

**Fold-ins.**
1. `test_a_failing_run_goes_through_triage_and_heal_to_exactly_one_pr` runs a
   quarantined run through the triage job and the heal job, with the real driver, a stub
   agent and the fake GitHub. It passed at once (no code change was needed). Breaking
   the triage job's heal queueing made it fail, so it does test that path.
2. A patch touching `source.toml` starts the body with a warning.
3. *The attempt is given back on a refusal* rather than counted after the budget check.
   The check lives in `run_budgeted_session` (`sandbox.py`, outside the footprint), and
   counting only after a session ends would let a lost session (a dead worker) retry
   forever for money. A refused session's budget row keeps its key, so each try now
   gets a key of its own: `<incident>-<attempt>-<4 hex digits>`.
4. An updated pull request follows the current draft state through GraphQL
   (`convertPullRequestToDraft`, `markPullRequestReadyForReview`; REST cannot). GraphQL
   could merge, so `_request` allows only those two fixed strings there, besides
   refusing `PUT` and merge paths as before. GitHub Enterprise's `/api/graphql` is
   derived from an `/api/v3` API URL.

## 5. Left open

- Triage covers only the runs the worker runs. An inline `lawc run` has no hook; wiring
  one needs `src/lawc/cli.py`, outside W12's footprint.
- A worker that stops while a session runs waits for the session to end (up to 30
  minutes), as for any job in hand. One killed instead (a deploy's timeout) loses the
  session; section 4 sweeps its incident.
- Follow-ups from the gate, not done here: `save` writes every column, so a triage join
  racing a transition can be lost; `open()` does not catch `StaleIncidentError`;
  force-moving a `heal/...` branch would drop commits the owner pushed to it.
