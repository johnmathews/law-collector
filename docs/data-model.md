# Data model

**Status:** active. **Last updated:** 2027-01-02. **Last verified:** 2027-01-02 ([tests against Postgres 17](#10-verification), with `LAWC_REQUIRE_STACK=1`). **Covers:** `src/lawc/db/**`, `migrations/**`. **Supersedes:** none.

> Purpose
>
> How law-collector represents a law, its versions, its articles and their dates, and
> what provenance travels with each version. Read it before touching the schema, writing
> a collector's `parse`, or writing a query that clients see.
>
> It describes the schema as built: the models in `src/lawc/db/models/` and Alembic
> migrations `0001`, `0003` to `0016` and `0018`, `0019` and `0021`. Migration `0002` adds the job queue's own tables
> (`procrastinate_*`, [the collector framework](collectors.md#7-scheduling-locking-and-the-job-queue)),
> which are not models; `0003` adds `staged_item`, where a run stages what it found
> until [the pipeline](pipeline.md) judges and publishes it; `0004` adds `api_key` and
> `api_usage`, the API's keys and their daily counts ([API](api.md)); `0005` adds
> `agent_session`, the repair agent's budget record ([repair agent](repair-agent.md#7-budget)); `0006`
> adds `watch`, `webhook_delivery`, `webhook_attempt` and `webhook_dispatch_state`, the
> watches and their signed deliveries ([webhooks](webhooks.md)), and an index on
> `expression (published_on, id)` for `GET /v1/publications`; `0007` adds `incident`,
> one broken source being healed ([repair agent §9](repair-agent.md#9-incidents)), and
> lets `fetch_state.last_outcome` hold `no_content`; `0008` adds `account`,
> `account_session` and `login_attempt`, the web app's accounts, sessions and sign-in
> attempts, and `api_key.account_id` ([web app](web-app.md)); `0011` adds `agent_step` and
> what a repair session did to `agent_session`; `0012` adds `missing_version` and an index on `expression.native_id`; `0013` adds `text_check`; `0014` adds `fetch_copy`; `0015` adds `fetch_host.slow_percent`; `0016` adds `first_batch_release`; `0018` adds where a text applies, the source's own dates and marks, the
> kind of a provision, and `watch.work_class`; `0021` fills out `unapplied_effect` and adds `effect_list`. Why the model looks like this:
> [ADR-0006](adr/0006-document-model-four-date-kinds.md) and
> [ADR-0007](adr/0007-change-detection-content-hash.md).

## 1. Concepts

The model borrows its concepts from Akoma Ntoso, the OASIS standard for legislative
documents.

| Concept | What it is | Example |
| --- | --- | --- |
| **Work** | The act itself, independent of version and language | The GDPR, Regulation (EU) 2016/679 |
| **Expression** | One version of a work in one language, with its dates | The Dutch text of the GDPR as consolidated on a given date |
| **Provision** | A unit inside a work, under a stable path, across all its versions | Article 5, paragraph 1 |
| **Provision version** | One distinct text of a provision in one language, stored once however many expressions contain it | The wording of article 5(1) from a given date |

A gazette publication, such as one Staatscourant item, is a work with one expression.

An expression lists its provisions through `expression_provision`: for each provision,
which provision version it contains and in what order. An article that did not change
between two consolidations points both expressions at the same provision version.

## 2. Identifiers

Each work has one native key from its source, plus aliases for every other identifier
that names it.

| Source | Native key | Aliases |
| --- | --- | --- |
| NL consolidated legislation | BWB id, such as `BWBR0001886` | Juriconnect references |
| NL gazettes and parliamentary papers | the publication id, such as `stcrt-2026-29643` | |
| EU (CELLAR) | the CELLAR UUID; `consolidated:<base CELEX>` for a consolidation series | CELEX, ELI, OJ id |

- `work.native_id` is unique per source. An alias (`identifier_alias`) is a scheme
  plus a value, unique per scheme: one CELEX value names one work. Schemes are free
  text in lowercase (`celex`, `eli`, `oj`, `bwb`, `juriconnect`).
- Identifiers are stored as text, with no check on their shape beyond "not empty",
  because real EU identifiers vary. CELEX values seen on 2026-12-11 include
  `C/2026/06423`, `52026AS122461` and `32026D06441`, and a fixed CELEX regex rejects
  some of them (F23).
- `Repository.resolve(value)` matches the value exactly against every alias and every
  native id, and returns each work it names. With a scheme, it matches aliases of that
  scheme only, so a collector that wants scheme lookups on its native key also stores
  that key as an alias. `GET /v1/resolve?id=` builds on it.
- `expression.native_id` is the source's id for one version (a BWB toestand, a
  consolidated CELEX). It is optional, unique per work and language, and is the key a
  collector uses to find an expression again and update it in place. An id that ends in `~2` or a higher
  number is ours: the text of an earlier version came back, at a source that publishes only its current text
  ([pipeline §3](pipeline.md#3-publishing-a-staged-document)).

## 3. The four kinds of date

Each expression carries four kinds of date, because sources need each of them. EU
consolidations can be dated years ahead (a consolidation valid from 2030-07-01 was
modified on 2026-12-11), and the Netherlands sets end dates on old versions after
the fact.

| Kind | Columns | Meaning |
| --- | --- | --- |
| Validity | `valid_from`, `valid_to` | When this text is the law. Required start; `valid_to` is NULL while it still is. |
| Efficacy | `efficacy_from`, `efficacy_to` | When it applies, where the source declares that separately from validity. NULL means "same as validity". |
| Publication | `published_on`, `gazette_ref` | When and where the official gazette published it. |
| Observed | `observed_at` | When law-collector first saw this expression. |

- **Intervals are half-open, `[from, to)`.** `valid_to` and `efficacy_to` are the
  first day the text no longer holds. A source that gives an inclusive last day, as BWB
  does with `einddatum`, is converted by adding one day: an `einddatum` of 2025-06-30
  is stored as `valid_to` 2025-07-01. The database refuses an end on or before its
  start.
- **An open end is NULL.** No sentinel dates.
- `source_declared` says whether the source stated the validity dates or law-collector
  inferred them. A source with no version history (German GII, in M2) gets
  `valid_from` set to the day it was first read and `source_declared = false`, and each version ends when
  the next one starts. The flag also
  tells which wording the text has to show when a file holds two
  ([collectors §5.1](collectors.md#51-the-marks-and-a-second-reading)).
- `source_changed_on`, on a version and on a provision in it, is the source's own date of last change. It
  decides nothing: no read uses it, and another date alone is no change.
- A source that later closes a version's `valid_to` updates that expression in place.
  It does not create a new expression.

## 4. Reading a version as of a date

`Repository.expression_as_of(work, date, language, by=...)` returns the expression a
client sees for a date. `provision_as_of` returns one provision of it.

- **Which dates.** Validity by default. With `by="efficacy"`, the efficacy interval,
  where an undeclared bound falls back to the validity bound: no `efficacy_from` means
  `valid_from`, and no `efficacy_to` means `valid_to`.
- **Which expressions.** Those of the work in the requested language whose interval
  contains the date, and that are not tombstoned.
- **When several contain the date, the latest start wins, then the latest
  `observed_at`, then the highest id.** Overlaps are normal, so they are resolved,
  not forbidden:
  - The Netherlands closes an old version only after the new one exists (F14). Until
    it does, both are open-ended. The later start is the version that replaced the
    other, so it wins from its first day.
  - A backfill observes old versions after new ones, so observation order is not
    version order. Ranking by start first keeps a backfilled 2018 version from hiding
    the 2024 one.
  - A source can reissue the same window (a corrected consolidation under a new
    version id). Then the later observation supersedes the earlier one.
  - The id makes the answer stable when everything else ties.
- A consolidation valid from 2030 is stored the day it is observed and served only for
  dates from 2030.
- This is why there is no exclusion constraint on overlapping intervals: the overlap
  in the second case above is a real state the data passes through every week.
- Limitation: a version made retroactive (valid from a date before the current
  version's start) is served only once the source also closes the earlier version.

## 5. Provenance

Publishers disclaim accuracy, and EU consolidated texts have no legal value, so every
API response says where its data came from. Each expression stores:

- `source_url` and `retrieved_at`: where and when its raw file was fetched
- `raw_sha256`: the SHA-256 of the original bytes, a key of `raw_snapshot`, whose
  `blob_key` locates them in Garage
- `authoritative`: `false` for consolidations, which are for information only
- `authentic_url`: the authentic version, such as the Official Journal PDF, if any
- `source_format` and `schema_version`: the format and schema the source declared
- `run_id`: the run that last wrote it, and `source_metadata` for source fields that
  have no column
- `source_metadata["integrity"]` (W34, a JSON key, no column): whether the bytes matched
  the hash the source declared, set by the run from the fetch
  ([fetch layer §4.1](fetch-layer.md#41-declared-hashes-and-integrity)). Absent when the
  source declares no hash (the API reports `none`); `{"status": "verified"}`; or, for a
  stale declaration, `{"status": "unverified", "algorithm", "declared_hash",
  "served_hash", "declared_size", "served_size", "source_last_modified"}`, the last being
  the file's `Last-Modified` header or null. A copy collected before 2026-12-18 has no
  key until it is fetched again. The API shows the status as `provenance.integrity`
  ([API §6](api.md#6-provenance))

The licence and attribution text come from the source's `source.toml`, not the
database.

## 6. Change, withdrawal and quarantine

- **Change.** A provision has changed when the hash of its normalised text differs
  from its previous version's hash. Source timestamps never decide it. The pipeline
  normalises number, heading and text, stores the normalised values, and hashes all
  three: `provision_version.text_sha256` covers every field the row stores, because two
  rows with one hash cannot both exist ([the rules](pipeline.md#4-normalisation-and-the-hash)).
- **Diff kinds.** Per provision: `added`, `removed`, `modified` or `renumbered`.
  Provisions are aligned by path, then by unique identical content at another path,
  then by a fuzzy fallback ([alignment](pipeline.md#5-aligning-provisions)). A
  renumbered article gets a new provision under its new path, and its first version's
  `predecessor_id` points at the old path's last version. A new number under the same
  path (same heading and text) is `renumbered` too, as a new version of that provision.
- **Change events** (`change_event`) are the feed clients page through. The database
  itself enforces three rules, by trigger:
  - **Append-only.** UPDATE, DELETE and TRUNCATE fail.
  - **Only from publishable runs.** An event with a `run_id` needs that run's verdict
    to be `publishable` at insert time (ADR-0007). An event without a run, such as an
    owner's takedown, is allowed.
  - **Ids appear in order.** The cursor is `id`, a bigint. Writers take a lock before
    drawing ids and keep it until commit, so a reader paging by "id greater than the
    last one I saw" never skips an event that commits later with a lower id. The cost:
    one event-writing transaction at a time, so writers add events at the end of their
    transaction.
- **Tombstones.** A work or expression the source withdraws, or that is taken down
  on request, gets one `tombstone` row (`source_withdrawn` or `takedown`). It
  disappears from every read path: every `Repository` method filters through one
  shared definition, and a test fails if a read method is added without a tombstone
  check. The change feed keeps one event of a tombstoned work: the `withdrawn` event,
  which clients need to delete their copies. On 2026-12-11 the Dutch gazettes withdrew
  1,835 items in one day (F6). The pipeline emits exactly one `withdrawn` event per
  withdrawn item; withdrawing it again emits none.
- **Staging and quarantine.** A run writes what it found to `staged_item`, not to the
  tables above. A run whose verdict is not `publishable` writes no expressions and no
  events, so `as_of` reads keep serving the last good data. Its staged rows and raw
  files stay, and a `held` run can still be released ([held and quarantined
  runs](pipeline.md#8-held-and-quarantined-runs)). The worker deletes the staged rows of
  runs that finished more than 3 days ago (`LAWC_WORKER_STAGED_ITEM_RETENTION_DAYS`),
  except a held or quarantined run's, each source's latest publishable run's, and those of a
  run that stopped at a portal that is still closed
  ([collectors §7](collectors.md#7-scheduling-locking-and-the-job-queue)); raw files and
  run rows stay.
- **Unapplied effects** (`unapplied_effect`, W11). Amendments that a source knows of and has
  not put in its text yet (F9). They belong to a law in one language, not to a version, and the rows are
  the list in the law's newest file ([pipeline §3](pipeline.md#3-publishing-a-staged-document)).
  `effect_list` says which file that is, also when its list is empty. An amendment can start in parts:
  `dates` has each day with its part, and `in_force_on` the first day. `date_to_come` is true when
  the source says that a day is still to be fixed. Without a day and with `date_to_come` false, the source says nothing of
  the day. The API shows them in `unapplied_effects` ([API §7.2](api.md#72-conventions-of-the-law-endpoints)).
- **Texts that differ from their file** (`text_check`, W88). A row counts when its run is published and
  the document is not withdrawn, and is open until a later comparison finds the live text right or a
  person says so ([health §9](health.md#9-does-our-text-say-the-same-as-the-file)). No API answer has it.
- **Missing versions** (`missing_version`, W75). Documents that a source lists and lawc does not
  have, so the API can say that a newer version exists
  ([API §7.2](api.md#72-conventions-of-the-law-endpoints)). A row names the law by the source's id,
  because a law without any version here has no `work` row.
  - **Comes:** when a run is published, for each document it could not collect whose start date the
    source gives (`stats.failed_versions`; a consolidated EU text needs its consolidation date). A held, quarantined or failed run writes none. For what
    was missing before W75, and what no run tried: `lawc compare --record`
    ([eu_cellar §4.4](sources/eu-cellar.md#44-comparing-a-list-with-what-is-published-w64)).
  - **Goes:** when the document is stored, under whatever law. A run removes a row in no other
    case, because a source may leave a document out for a while (W71). What the source has dropped
    for good, the operator removes by name with `lawc compare --record --remove-dropped`.
  - **The newest run wins:** releasing an older run changes no row that a newer one wrote.
    A re-parse counts as the run it reads again, and its rows name that run.
  - **A gap, accepted as rare:** when the source moves a document to another law and it then cannot be
    read, the law it left has no notice.
  - A document in the database is never missing, also when it was withdrawn.

## 7. Tables

| Table | Holds | Keys and rules |
| --- | --- | --- |
| `source` | One row per configured source | `key` unique (`nl_bwb`) |
| `run` | One collection run of a source | `kind`, `status`, `verdict` (below); `finished_at` set exactly when the status is not `running`; counts; `schema_versions` (declared version to document count, F15); `stats` |
| `fetch_state` | Validators each URL last answered with, for conditional GETs | Key (`source_id`, `url`); `etag`, `last_modified` (header text), `raw_sha256`, `last_outcome`, `last_status` (100–599) |
| `raw_snapshot` | Original bytes in Garage | Key `sha256` (lowercase hex); `blob_key` unique |
| `fetch_copy` | What a portal answered to each request of a run that only keeps daily copies ([collectors §6.6](collectors.md#66-keeping-daily-copies-without-publishing-collect_only)): `request_key` (the request in one form, [which](collectors.md#66-keeping-daily-copies-without-publishing-collect_only); not always as in `fetch_state.url`), `outcome`, `status` (NULL: no answer came), `raw_sha256` (the file; NULL when the answer has none), `media_type`, `fetched_at`, `final_url` (where a redirect ended; NULL without one) | Key (`run_id`, `request_hash`), the key's MD5, which Postgres computes: a request has one row in a run. `raw_sha256` a foreign key, so a file that a copy names keeps its row. About 310 bytes a row with its index, 0.5 GB for 1.6 million; runs that publish write none |
| `first_batch_release` | The owner's word that the first batch of a new source is right ([pipeline §2.2](pipeline.md#22-the-first-batch-of-a-new-source)): `run_id` (the run that published it), `works` (how many documents were public), `released_by`, `why`, `released_at`. Only `lawc batch release` writes it | Key `source_id`, so one for each source; `works` above 0; `released_by` and `why` not blank |
| `work` | Jurisdiction, native key, type | (`source_id`, `native_id`) unique |
| `identifier_alias` | Other identifiers per work | (`scheme`, `value`) unique; no shape check |
| `expression` | Language, the four kinds of date, provenance. Since `0018`, each NULL when the source does not say: `extent` (where the text applies, as codes of the source's `[extents]`), `source_changed_on`, `state` with `state_since` (the source's mark), `page_url` (the official page, for people) | (`work_id`, `language`, `native_id`) unique; language a lowercase ISO 639 code; ends after starts; `state_since` only with a `state` |
| `provision` | Stable path per work | (`work_id`, `path`) unique |
| `provision_version` | Hash, number, heading, text, predecessor, search vector | (`provision_id`, `language`, `text_sha256`) unique; not its own predecessor |
| `expression_provision` | Which version of each provision an expression contains, in order. Since `0018` also what the source says of the provision in that version beside its text, each NULL when it does not: `kind`, `extent` (NULL: the version's own holds), `source_changed_on`, `state` | Key (`expression_id`, `provision_id`); composite foreign keys keep work and language consistent; `ordinal` unique per expression, checked at commit |
| `unapplied_effect` | An amendment that is not in a law's text yet: `source_ref` (the source's id of it), `language`, the amending act (`affecting_ref`, `affecting_url`, `affecting_provisions`), `affected_provisions`, `effect_type`, `requires_applied` (whether the source will put it in the text; NULL: it does not say) (whether the source will put it in the text; NULL: it does not say), `dates` (a list of `{on, part}`, earliest first), `in_force_on`, `date_to_come`, `observed_at` (when first seen), `run_id` (the last run that changed the row). `expression_id` ties it to one version and `details` has more of the source: no source gives either | (`work_id`, `language`, `source_ref`) unique; `ix_unapplied_effect_newest` in the order of the API |
| `effect_list` | Of which file the list in `unapplied_effect` is: `raw_sha256`, `retrieved_at`, `run_id`. A row with an empty list too | Key (`work_id`, `language`) |
| `missing_version` | A document that a source lists and lawc does not have: `native_id` and `work_native_id` (the source's ids), `language`, `valid_from`, `name`, `reason` (`not_readable`, `not_delivered`, `not_collected`), `run_id` (the run that last tried it, and for a re-parse the run it read again; NULL when none is known to have), `observed_at` (when first noted) | (`source_id`, `native_id`) unique; (`source_id`, `work_native_id`) indexed |
| `text_check` | A text that a run compared with its file and that differs or could not be compared: `run_id`, `native_id` (the document), `raw_sha256` (the file), `shown_sha256` (our text as it was compared; NULL: not known), `state` (`differs`, `failed`, `not_checked`, `contradicts`; only the first two are ever open), `kinds` (such as `{"extra": 1240}`; of a `contradicts` row `number`, `other_number` or both), `detail` (a piece of the text, or the reason), `found_at`, `checked_at`, and `settled_at`, `settled_how` (`same`, `right`, `by_hand`), `settled_by`, `settled_why` | (`run_id`, `native_id`) unique; (`source_id`, `native_id`) indexed; `right` and `by_hand` need who and why |
| `tombstone` | Withdrawn works and expressions | Exactly one of `work_id`, `expression_id`; at most one per target |
| `change_event` | The change feed | Append-only; `id` is the cursor; a withdrawal carries no provision text; a modification changes the version |
| `staged_item` | What a run found, in order, until it is judged: each document (`DocRef`, raw snapshot, parsed document as JSON) and each withdrawal | `run_id` required; a document has a raw snapshot and a parsed document, a withdrawal neither; deleted 3 days after the run finished, unless the run is held, quarantined or its source's latest publishable run. A run that stopped at a closed portal keeps them until 3 days after it opened |
| `api_key` | One API key: public `prefix`, `key_sha256` (the SHA-256 of the whole key, never the key), `owner`, `label`, `daily_quota` (NULL: the default), `created_at`, `revoked_at`, `account_id` (the account that manages it in the web app; NULL for an operator-issued key, which works on `/v1` all the same) | `prefix` unique, 12 of `a-z0-9`; `key_sha256` unique, lowercase hex; `owner` not empty; quota above 0; revoked no earlier than created; revoked, never deleted; `account_id` a foreign key to `account`, indexed |
| `account` | A subscriber who signs in to the web app: `email`, `username`, `display_name`, `password_hash` (argon2id, a PHC string), `created_at`, `disabled_at` | `email` unique, lowercase and not empty; `username` unique or NULL, not empty; the hash starts `$argon2id$`; disabled, never deleted ([web app §2](web-app.md#2-accounts-and-the-operators-commands)) |
| `account_session` | One signed-in browser: `account_id`, `token_sha256` (the SHA-256 of the cookie's token, never the token), `created_at`, `expires_at` (the absolute end), `last_seen_at` (written at most once a minute), `revoked_at`, `user_agent` | `token_sha256` unique, lowercase hex; ends after it starts; `user_agent` at most 200 characters; `account_id` indexed ([web app §4](web-app.md#4-sessions)) |
| `login_attempt` | One sign-in attempt that checked a password: `email` (lowercased, as typed), `client_ip` (the throttling key: an IPv4 address or an IPv6 /64 network), `attempted_at`, `succeeded` (recorded false before the check, set true on a match) | indexes on (`email`, `attempted_at`) and (`client_ip`, `attempted_at`) for throttling; a throttled attempt is not recorded; rows past the window are pruned ([web app §6](web-app.md#6-sign-in-throttling)) |
| `api_usage` | A key's requests on one UTC day: `requests` (counted toward the quota) and `throttled` (refused with a 429) | Key (`api_key_id`, `day`); counts not negative; one atomic upsert per request ([API §4.3](api.md#43-the-usage-table)) |
| `agent_session` | One repair-agent session, or one refused: `session_key`, `source_key`, `model`, `month` (the first day of the UTC month it counts against), the caps in force, `reserved_usd` (the session cap while running), `spent_usd` (the proxy's committed amount: the metered spend plus the worst case of any request in flight when the session stopped, or the whole cap when that is unknown), `spent_is_cap` (true: the real cost is not known), `refusal_reason`; `incident_id` and `attempt`; `ended` and `ended_detail` (how the session ended); `outcome` and `outcome_detail` (the state it left the incident in, and why), `proposal` and `replay`, `pr_number`, `pr_url`; `model_calls` and the four token counts; `steps` and `steps_missing`; `texts_deleted_at` | `session_key` unique; `incident_id` a foreign key, indexed; `ended` only when settled; NULL is not known, also for sessions from before `0011`; `month` the first of a month, indexed; money `NUMERIC(12,6)`, not negative; `finished_at` set exactly when the status is not `running`; `spent_usd` set exactly when it is `finished` or `failed`; a refusal has a reason and reserves nothing ([repair agent §7](repair-agent.md#7-budget)) |
| `agent_step` | One step of a repair session, as the runner reported it: `nth` (from 1), `at`, `content` (JSON) | Key (`session_id`, `nth`); goes with its session, and after 90 days ([repair agent §7.1](repair-agent.md#71-the-record-of-a-session)) |
| `incident` | One broken source being healed: `key` (such as `20261215-3fa9c1`, in branch names), `source_key`, `state`, `run_id` (the run that opened it) and `last_run_id` (the latest failure that joined it), `reason` and `checks` (the triage's), `route`, `attempts` and `session_key` (the latest agent session), `detail` (why it is in its state), `proposal` and `replay` (the agent's accepted patch with its report, or the report alone, and the host's replay, JSON), `branch`, `pr_number`, `pr_url`, `opened_at`, `updated_at` (a joining run moves it too), `closed_at`, `investigating_since` (when the current agent session started) | `key` unique; a partial unique index on `source_key` where the state is not `healed` (`ix_incident_source_key_active`): at most one active incident per source; `closed_at` set exactly when `healed`; `investigating_since` set exactly when `investigating` (an incident past twice the session timeout has lost its session); `updated_at` no earlier than `opened_at`; `checks` a JSON array; `attempts` not negative; a pull request only with a branch; both runs are foreign keys to `run` ([repair agent §9](repair-agent.md#9-incidents)) |
| `fetch_host` | The pace of one portal: `rate_per_minute` (what the owner set; NULL: the start rate), `held_per_minute` (the last rate that held), `trial_since`, `changed_at`, `slow_until` with `slow_percent` (the part of the rate until then; NULL: half), `paused_until` with `pause_reason`, `last_at` (the last request of any process), `closed_at` with `closed_by` and `closed_reason`, `opened_at` | Key `host`, lowercase; closed says who and why. No check on the rate: a wrong one counts as the start rate ([fetch layer §3.1](fetch-layer.md#31-one-pace-per-host)) |
| `fetch_host_event` | Each change of a portal's pace: `kind`, `old_rate`, `new_rate`, `who`, `why`, `at`; `origin` for what was known before `0009` | `who` and `why` not empty; `origin` exactly when the kind is `known` |
| `fetch_slot` | A portal's answers in five minutes at one rate: `requests`, `statuses` (count per status), `server_errors`, `no_answer`, `refusals`, `pauses`, `first_byte` (count per time to the first byte, in buckets) | Key (`host`, `started_at`, `rate_per_minute`); one atomic upsert per request; never deleted, under 300 rows a day per busy portal |
| `fetch_issue` | One answer that was a problem: `at`, `run_id`, `url`, `status` (NULL: no answer), `outcome`, `rate_per_minute`, `detail` (what named the problem) | never deleted |
| `watch` | A client's subscription: the `api_key_id` that owns it, `endpoint_id` (signed into every delivery), `url`, `description`, the filters `jurisdiction`, `source_key`, `work_type`, `work_class` and `work_ids` (each NULL: any), `starts_after_event_id` (the dispatcher's cursor when it was created), `status`, `disabled_at` and `disabled_reason`, `last_delivered_at`, `created_at`, `deleted_at`; `sending_until` (the lease of its one request in flight), `consecutive_failures` and `paused_until` (its breaker: failed requests since the last success, and the end of its pause) | `endpoint_id` unique, `ep_` and 26 of `a-z2-7`; `url` 1 to 2,048 characters; `work_ids` 1 to 100 ids or NULL; disabled exactly when it has a time and a reason; `consecutive_failures` not negative; deleted by setting `deleted_at`, never removed ([webhooks §2](webhooks.md#2-watches), [§4](webhooks.md#4-delivery-retries-and-disabling)) |
| `webhook_delivery` | One change event for one watch: `message_id` (the `webhook-id`, the same on every attempt), `payload` (the exact body), `status`, `attempts`, `next_attempt_at` (moved to the end of its watch's pause while the watch is paused), `created_at`, `finished_at`, `reason` | (`watch_id`, `change_event_id`) unique, so an event reaches a watch at most once; `message_id` unique, `msg_` and 26 of `a-z2-7`; `next_attempt_at` set when pending; `finished_at` set exactly when not pending; a partial index on (`watch_id`, `id`) of the pending ones finds a watch's oldest due delivery; `change_event_id` has no foreign key (change events are append-only, so it always resolves, and a key would stop `TRUNCATE change_event` before the append-only trigger can say why) |
| `webhook_attempt` | One request of a delivery: `number`, `attempted_at`, `webhook_timestamp`, `status_code` (NULL: no answer), `error`, `duration_ms`, `succeeded` | (`delivery_id`, `number`) unique; number from 1; status 100–599; succeeded only with a 2xx |
| `webhook_dispatch_state` | The dispatcher's cursor: `last_event_id`, the last change event it matched to watches | One row (`id` = 1), created by `0006` at the newest event then; moved in the transaction that writes the deliveries ([webhooks §3](webhooks.md#3-from-a-published-event-to-a-delivery)) |

Values held as text with a check constraint (not Postgres enum types, so a migration
can add or remove one in a single transaction):

| Column | Values |
| --- | --- |
| `run.kind` | `scheduled`, `manual`, `backfill` |
| `run.status` | `running`, `succeeded`, `failed`, `cancelled` |
| `run.verdict` | `publishable` (healthy: publish), `quarantined` (failed health checks: publish nothing), `held` (too many documents changed: wait for review), `blocked` (the source refused us); NULL until judged |
| `fetch_state.last_outcome` | `ok`, `not_modified`, `blocked`, `not_found`, `gone`, `throttled`, `no_content` (a 204 the host does not declare; `0007`), `error` |
| `expression.state` | `no_longer_current`: the source keeps the text and says that it is out of date |
| `expression_provision.kind` | `rule`, `guidance`, `evidential_provision`, `other` |
| `expression_provision.state` | `not_in_force`: the source shows the provision before it holds, or after |
| `watch.work_class` | `legislation`, `regulator_rules`, `guidance`, `publication` ([the class of a document](collectors.md#23-classes-extents-and-kinds-of-provisions), which no column stores) |
| `change_event.kind` | `added`, `modified`, `removed`, `renumbered`, `withdrawn`, `state_changed` (payload: [change events](pipeline.md#6-change-events)) |
| `fetch_copy.outcome` | as `fetch_state.last_outcome` |
| `fetch_host_event.kind` | `known`, `set`, `trial_held`, `trial_ended`, `slowed`, `paused`, `resumed`, `closed`, `opened`, `note` |
| `fetch_issue.outcome` | as `fetch_state.last_outcome` |
| `staged_item.kind` | `document`, `withdrawal` |
| `tombstone.reason` | `source_withdrawn`, `takedown` |
| `watch.status` | `active`, `disabled` (after a 410 or about three days of failures; stays disabled) |
| `webhook_delivery.status` | `pending`, `succeeded`, `failed` (out of attempts, or a 410), `cancelled` (the watch was disabled or deleted, its key revoked, or the event's work or version withdrawn since) |
| `agent_session.status` | `running` (its cap reserved), `finished`, `failed` (both settled with the proxy's committed amount), `refused` (would have crossed the monthly cap; no container started) |
| `agent_session.ended` | `finished`, `failed`, `timeout`, `stopped` (its worker stopped) |
| `agent_session.outcome` | the states of `incident.state` |
| `incident.state` | `open`, `investigating`, `fix_proposed`, `partly_healed`, `unhealed`, `healed` (final) ([repair agent §9](repair-agent.md#9-incidents)) |

`FetchStateRepository.record_fetch` upserts a URL's state. An `ok` replaces the
validators and body hash with what it was given, None included. Any other outcome keeps
the stored ones where it gives none, so a 304, a block or an error never loses the
validators of the body already stored.

## 8. Search

`provision_version.search_config` holds a Postgres text-search configuration per row,
and `text_search` is a vector generated from it, with the heading weighted above the
body text, under a GIN index. Inserts through the models fill `search_config` from the
row's language (`lawc.db.search.search_config_for`). A query must use the same
configuration, for example `to_tsquery('dutch', 'huurovereenkomst')`, which matches
"huurovereenkomsten".

M1's four full-text languages (nl, en, de, fr) all have a stemmer. Postgres 17 has none
for nine EU languages (Bulgarian, Croatian, Czech, Estonian, Latvian, Maltese, Polish,
Slovak, Slovenian), which get `simple` (F21). The stored vectors must be recomputed when
a Postgres upgrade changes a stemmer, as PG 19 does for Dutch.

pgvector is installed by migration `0001` and unused until M1.1.

## 9. Working with the schema

- **Migrations.** `make migrate` runs `alembic upgrade head` on `LAWC_DATABASE_URL`.
  Name new revisions in sequence (`alembic revision --autogenerate --rev-id 0007 -m
  "..."`); there is one linear chain, and a test fails on a second head. Constraint
  names come from the naming convention in `lawc/db/models/base.py`, so autogenerate is
  stable. A test fails when the models and the migrations disagree; it and
  autogenerate skip the `procrastinate_*` tables.
- **A migration on a table in use.** `alembic upgrade head` runs beside the API and the worker. `0018` is the
  example: it takes its locks together, waits half a second at most for them, and tries again after a pause, so no
  request waits longer. An autovacuum gives way only to a session that waited `deadlock_timeout`, so the migration
  sets that to 50 ms for itself. Only a superuser can: under another role it says so in its output, and waits until the
  autovacuum is done. It fills nothing, and its checks are `NOT VALID`, because validating one reads the whole
  table. After its last try it ends with an error, and the database is as it was.
  `0021` takes its locks in the same way: a reader waits an eighth of a second at most. It stops when
  `unapplied_effect` has a row, because nobody could say of which language and file that row is.
- **The version before must still run.** Each migration is a transaction of its own, so a failure can leave the old API and
  worker on a newer database ([operations §2](operations.md#2-deploying-and-upgrading)). So a migration only adds: a column
  that may be empty or has a default, a table, an index, a wider check. What the old code still reads or writes goes in a later release.
  `0018` keeps to it: all its columns may be empty, and its check on `change_event` only allows one kind more.
  `0019` adds only indexes, which the old code does not notice.
  `0021` adds columns that may not be empty, but to a table that no code before it writes to.
- **An index on a large table.** `0019` is the example: `CREATE INDEX CONCURRENTLY`, outside a transaction, so nobody
  waits for it. An interrupted build is dropped and built again by the next run. Its three partial indexes serve the
  filters of `/v1/works`: `ix_expression_state`, `ix_expression_provision_kind` and `ix_expression_provision_extent`
  hold only rows with a state, a kind or an extent of their own.
- **New models** go in a new module under `src/lawc/db/models/`; the package imports
  every module in it, so Alembic sees them.
- **Writing.** The models declare no ORM relationships, so one flush does not order
  rows by foreign key. Flush a parent before adding rows that reference it, and flush a
  run's `publishable` verdict before adding its change events. Works, expressions,
  provisions, tombstones and change events are written only by `lawc.pipeline`.
- **Reading for clients.** Use `Repository`, or the shared `work_is_visible`,
  `expression_is_visible` and `effect_is_visible` filters in any new query.

## 10. Verification

Verified on 2027-01-02 against Postgres 17.12 (pgvector 1.0.0) in the local stack with
`LAWC_REQUIRE_STACK=1 uv run pytest tests/db tests/pipeline tests/api tests/healer tests/webhooks tests/runs tests/accounts`, which covers:

- `alembic upgrade head`, `downgrade base` and `upgrade head` again on an empty
  database (through `0021`), with nothing left after the
  downgrade; `0004` down to `0003`, `0005` down to `0004`, `0006` down to `0005`,
  `0007` down to `0006`, `0008` down to `0007` (keeping the keys), `0009` down to
  `0008` and `0010` down to `0009` (a `resumed` event becomes a note), and back, with the dispatcher's one row in place and the
  incident table's partial unique index; `0007`'s downgrade turning a stored
  `no_content` into `error` before it narrows the check; each watch's fairness state
  (its lease, `consecutive_failures` and `paused_until`) and the partial index on a
  watch's pending deliveries; the models and the migrations in agreement, and every
  text-valued check allowing exactly its model enum's values (`test_db_migrations.py`)
- `0018` down to `0016` and back with rows in each table: nothing is filled, the checks hold for new rows, and the
  events stay. `0012` and `0018` beside a publish that holds the tables: both finish. A reader waits half a second at most for
  `0018`. It sets `deadlock_timeout`, and goes on without that right. When it gives up, `alembic upgrade head` ends with
  an error and the schema is that of `0016` (`test_migration_beside_publish.py`)
- `0021` down to `0019` and back with rows, which the downgrade deletes: the schema is that of before. It stops at a row of
  before, and it and a publish that holds `work` both finish. While somebody reads the table for longer, it holds up
  nobody else for more than a moment. It sets `deadlock_timeout` as `0018` does, and goes on without that right
  (`test_migration_0021.py`)
- `0016` down to `0015` and back: one empty table, and nothing else changed (`test_db_migrations.py`). Going down loses the
  releases, so a new source then has its limit again
- `0014` down to `0013` and back, and `fetch_copy`: one row per request in a run, a better
  answer replacing a worse one, and no row from a run that publishes
  (`test_db_migrations.py`, `tests/runs/test_collect_only.py`)
- `as_of` before, at and after each boundary of a future-dated EU consolidation and of
  an NL version closed later, the overlap rule and efficacy (`test_db_as_of.py`)
- a tombstoned work left out of every read path (`test_db_tombstones.py`)
- the change-feed triggers, including two concurrent writers (`test_db_change_event.py`),
  and every constraint above (`test_db_constraints.py`, `test_db_fetch_state.py`)
- staging, publishing, quarantine and tombstones end to end (`tests/pipeline`)
- `api_key` holding only the key's hash, and `api_usage` counting per key per UTC day,
  with 20 concurrent requests admitting exactly the quota (`tests/api`)
- `agent_session`: reservations, refusals at the monthly cap, settlement, concurrent
  reservations of which only those that fit are admitted, and its constraints
  (`tests/healer/test_budget.py`); and what a session did, what came of it, the limits and the
  term of its texts (`tests/healer/test_record.py`)
- `incident`: one active incident per source, compare-and-set moves, the whole
  record round-tripping, and a lost session's incident found by `investigating_since`
  and swept to `unhealed` (`tests/healer/test_incidents.py`)
- a 204 stored as `no_content` in `fetch_state` by a real run
  (`tests/runs/test_run_jobs.py::test_a_204_is_recorded_as_no_content_in_fetch_state_and_the_runs_stats`)
- the webhook tables: an event reaching a watch at most once, the dispatcher's cursor
  moving in the same transaction as the deliveries (a crash between them writes
  neither), attempts recorded per request, one request in flight per watch, and the
  breaker pausing a watch's deliveries without using their attempts (`tests/webhooks`)
- the account tables: the checks on `account` and `account_session` (lowercase email,
  argon2id hash, hex token hash, an end after the start), only the token's hash stored,
  and sign-in attempts counted for throttling (`tests/db/test_db_migrations.py`,
  `tests/accounts`)

Each test process makes its own `lawc_test_<process id>_…` databases in the local Postgres and drops them when
it ends. A run that is killed leaves them behind. The next test run drops those whose process has ended, once
they are two hours old and not in use (`tests/db/conftest.py`, `tests/db/test_db_leftovers.py`).
