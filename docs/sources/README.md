# Onboarding a new source

**Status:** active. **Last updated:** 2027-01-02. **Last verified:** 2027-01-02 (§5: [bad sources](../../tests/collectors/test_contract_refused.py)); 2026-12-31 (§6: [the start](../../tests/health/test_health_short_runs.py)); 2026-12-30 ([the eu_cellar source-config pins](../../tests/collectors/eu_cellar/test_cellar_source_config.py)); 2026-12-27 ([the window rule](../../tests/runs/test_run_service.py), [the nl_bwb](../../tests/collectors/nl_bwb/test_bwb_source_config.py) and [nl_op](../../tests/collectors/nl_op/test_op_source_config.py) source-config pins). **Supersedes:** none.

> Purpose
>
> The checklist for assessing a new legal portal and building its collector. Work
> through it in order: the first section can rule a portal out before any code is
> written.
>
> The framework it refers to (`source.toml`, `lawc new-source`, golden replay and the
> contract suite) is described in [the collector framework](../collectors.md). The
> wider design is in [the architecture](../architecture.md) and
> [the data model](../data-model.md).

## 1. Access and rights

Settle these first. A portal that fails here is not onboarded, however good its data.

1. **Find the official machine interface:** an API, a bulk download, a change feed or
   a SPARQL endpoint. The official interface comes first. Web pages are a fallback for a
   portal with no interface or an inconsistent one, under
   [ADR-0022](../adr/0022-web-pages-as-a-fallback.md). No code for a page route exists yet
   ([issue #154](https://github.com/johnmathews/law-collector/issues/154)).
2. **Probe the HTML site once with a plain client** and record what comes back. A
   bot challenge there (as on EUR-Lex and wetten.overheid.nl) rules out any HTML
   fallback. An answer without a challenge is no licence to read the pages: that takes
   the conditions of [ADR-0022](../adr/0022-web-pages-as-a-fallback.md) and a person's
   decision.
3. **Read `robots.txt` on every API host,** and the portal's terms of use.
4. **Find the reuse licence** and confirm that it allows commercial resale. Record
   the attribution text the licence requires.
5. **Find the takedown duties.** Does the publisher withdraw items, and how does it
   signal that? Withdrawn items must become tombstones.
6. **If anything above is ambiguous, draft a letter to the source owner** that names
   the hosts, the request volume and the User-Agent, and asks one answerable
   question. The answer gates the source's public launch, and the build can go
   ahead meanwhile.
7. **Estimate the daily volume** per collection, and decide which collections and
   document types are in scope. Record a scope decision that is hard to reverse as
   an ADR.

## 2. Collection design

1. **Discovery signals.** List every way the source announces a change. Use two
   signals where one misses a kind of change: the Dutch event files miss end dates
   set on old versions, so the NL collector also queries SRU `dcterms.modified`.
2. **Routes and fallbacks.** Order the alternative API routes. The collector's
   `routes()` lists them, and self-healing switches between them. Give each route its
   true `hosts` and `history_days`: a fallback avoids a failing host and a route that does
   not reach the run's window.
3. **History depth.** Check how far back each route reaches. The CELLAR ingestion
   feed keeps about 13 months, so the EU backfill uses SPARQL.
4. **HTTP quirks.** Record required headers and odd status codes. BWB SRU answers
   `406` unless it receives an `Accept` header.
5. **Feed quirks.** Check that ids are real ids. CELLAR feed entries carry template
   text in the Atom `<id>`, so the EU collector keys on `notifEntry:cellarId`.
6. **Identifiers.** Choose the native key and list the aliases. Never validate an
   identifier's shape with a fixed pattern.
7. **Dates.** Map the source's fields to the four kinds of date in
   [the data model](../data-model.md#3-the-four-kinds-of-date), and note which ones
   the source declares.
8. **Languages.** List the languages, and confirm each full-text language has a
   Postgres text-search configuration.
9. **Schema versions.** Find where each file declares its format version. The
   collector records it on every run, and a change raises an event.
10. **Authority.** Decide whether the texts are authoritative, and find the link to
    the authentic version.

## 3. Build

1. **Scaffold the package** with `uv run lawc new-source <jurisdiction>_<source>`. It
   copies a working template into `src/lawc/collectors/<key>/`, disabled.
2. **Fill in `source.toml`:** what the source is, in plain English, with a name for each
   document type (`[about]`, [collectors §2.1](../collectors.md#21-what-the-source-is)), endpoints, one `[hosts]` policy per API host (start rate and
   ceiling, crawl delay, concurrency, the default `Accept` header), the schedule, the
   declared schema versions, the size of the first batch, the expected volume band, the required fields, the
   change-share threshold, the licence, the attribution text and the takedown policy
   ([the annotated example](../collectors.md#2-a-source-package)).
3. **Write the list of marks and the second reading before the reader** (`second_reading.py`, section 5).
4. **Implement the collector:** `routes()`, `discover(since)`, a pure `parse(raw)`
   and `declared_schema_version(raw)`; `fetch(ref)` rarely needs overriding. `parse`
   must not touch the network, the database or the clock, so every repair can be
   tested offline; replay enforces it.
5. **Record 5 to 20 golden fixtures** with expected JSON. Cover the edge cases found
   in section 2: a withdrawn item, a future-dated version, an odd identifier, a
   challenge page that must fail. `uv run lawc replay <key>` compares every field
   value; `--update` writes the expected files for review.
6. **Run the contract suite:** `uv run pytest tests/collectors`. It checks the
   package, routes, streaming discovery, fixture coverage, the golden replay, the country and the
   points of section 5 for every source.
7. **Write a backfill** over the route with the deepest history: override
   `backfill(start, end)`, mark the route `backfill=True`, and try it with
   `uv run lawc backfill <key> --from <date> --to <date>`.

### 3.1 How fast to ask the portal

Too fast can get law-collector blocked, and a bot check is never worked around. So a new portal
starts slowly, and each step up is a trial on real work
([operations §2.1](../operations.md#21-a-portals-request-rate)).

1. **Read what the portal publishes about limits:** the API documentation, the terms of use and
   `robots.txt`. Write it down with its source: `lawc rates note <host> --by <who> --why '<what it says>'`.
2. **Ask the portal's owner when nothing is published,** in the letter of section 1. Name the rate you
   would like to reach. Building goes on meanwhile.
3. **Set the start in `source.toml`:** 30 requests a minute (`rate_per_second = 0.5`), one at a time
   (`max_concurrency = 1`), with `ceiling_per_minute = 60`. The scaffold has these values. When the
   portal publishes a limit, the ceiling is 80% of it, and a start above the ceiling comes down to it.
   Sources that share a host must agree (a test checks).
4. **Run the first backfill at the start rate** and look at `lawc rates show <host>` after the first
   hour and the first day: errors, waits asked for and answer times.
5. **Use the rest of that backfill for the trials.** Each step needs the owner's yes, is at most 25%, and
   holds after 24 hours of collecting without strain. A message says how it went and gives the command
   for the next step. Daily runs are too short to finish a trial.
6. **Write the outcome in the source's own document:** the rate that held, the ceiling and why, and any
   refusal with its date. A higher ceiling is a pull request with that evidence.

## 4. Health baselines

Before the first scheduled run, set what normal looks like, so the health evaluator
can tell a quiet day from a broken parser:

- the expected daily volume band (`[health] volume_min`, `volume_max`)
- the required fields, which must not go blank (`required_fields`; each run counts
  the blanks in `run.stats`)
- the share of documents that may change in one run before the run is held for review
  (`change_threshold`)

The 28-day baseline takes over once the source has history.

## 5. Six points before a source publishes

The owner's rule of 2027-01-01, after an unknown mark in the EU files made 47,052 published texts wrong. No
source is an exception: the three of milestone 1 get their missing parts later.

1. **List every mark first.** Go through a large sample of the files and write down every kind of mark: deleted,
   inserted, footnote, table, raised figure, and in plain text the words that introduce an old or a
   coming text. Decide for each: show, leave out or refuse. Deleted text has more than one form at some
   portals: an element here, an attribute there. A person decides on each mark. *The suite fails without the list, and
   cannot see who made it.*
2. **Never skip an unknown mark silently.** *The program does this: the document fails as `unknown_mark`.*
3. **Check with a second method** that uses none of the reader's code. When a file has an old and a new wording,
   it gets the day that tells the right one. Find out whether the source states from which day a text holds: if it
   does not, the day of retrieval counts. *The suite breaks the fixtures on
   purpose, and fails when the check calls that good.*
4. **Compare hard cases with the official version:** a law with deletions, a large table, a formula, an annex,
   and a file with two wordings. Have a fixture of each, or write down why the source has none. Compare by hand where the
   portal refuses automated readers. *The suite asks for the fixtures or the reasons, and a person compares.*
5. **Publish a small batch first,** and the rest only after that batch passed. *The program holds every run that would
   bring the source above 200 public documents, until the owner has released the batch
   ([operations §2.5](../operations.md#25-the-first-batch-of-a-new-source), with the checklist).*
6. **Keep checking daily.** *The program does this, with the second method, for each text that a run reads, and
   again after each daily run for each text that differed.*

[Collectors §5.1](../collectors.md#51-the-marks-and-a-second-reading) has the code for points 1 to 4. A reviewer
looks at what no test can judge: whether the decisions and the reasons are right.

## 6. Launch

1. Publish the first batch, check it and have the owner release it
   ([operations §2.5](../operations.md#25-the-first-batch-of-a-new-source)). Before that, every run that brings more is held.
2. Run the source once by hand (`uv run lawc run <key>`), then set `enabled = true` in
   `source.toml`: once that is merged and deployed
   ([operations §2](../operations.md#2-deploying-and-upgrading)), the worker schedules it with its
   `[schedule]` cron.
   - Before that, a source parsed again after a backfill (`lawc reparse`) has every
     re-read finished and published: for nl_op, runs 26 to 29; for eu_cellar, run 43, which
     read the 415 failures of run 7's window again
     ([eu_cellar §4.6](eu-cellar.md#46-the-backfill-and-the-switch-on-w74)).
   - Enable it only once that run is published. A held or quarantined first run leaves no start: the first
     daily run then reads only `initial_lookback_days`, and nothing says what the hand run had listed.
   - After a backfill, give the hand run `--since` the backfill's last day. The first
     scheduled run reads from the last publishable run on the primary route, backfills
     excluded, less `overlap_hours`; with none, or after a hand run that found nothing, from the
     `since` of the source's first run. With
     no such run at all it reads only `initial_lookback_days`, and what changed in between
     is never collected. nl_op's catch-up run 32 (`event-files`) was that anchor
     ([nl_op §4.1](nl-op.md#41-the-backfill-and-the-switch-on)), and eu_cellar's was
     run 64 (`feed`).
   - Name what is still missing, with the reason. For eu_cellar, §4.6 lists 425 documents. The
     source itself cannot deliver 15 of them, in 8 consolidated texts: CELLAR answers HTTP 500.
3. Check the source's coverage page in the API guides: `docs-site/build.py`
   generates it from the `[licence]` table of `source.toml`, and the build fails if the
   licence or the attribution text is missing (`uv run python docs-site/build.py`).
4. Add the source to the table below.
5. Watch the first seven daily runs against an independent count from the source.

## 7. Sources

The M1 sources. Each is switched on (`enabled = true`) by its own pull request once its
backfill is published:

| Source | Package | Interfaces | Unit | Daily runs |
| --- | --- | --- | --- | --- |
| NL consolidated legislation (BWB) | `nl_bwb` | event files, SRU, manifests with SHA-512 | W7 | on since 2026-12-21 ([nl_bwb §4.2](nl-bwb.md#42-the-backfill-and-the-switch-on)) |
| NL national gazettes and parliamentary papers | `nl_op` | event files, repository SRU | W8 | on since 2026-12-24 ([nl_op §4.1](nl-op.md#41-the-backfill-and-the-switch-on)) |
| EU legislation and Official Journal | `eu_cellar` | ingestion feed, SPARQL, content negotiation | W9 | on since 2026-12-30 ([eu_cellar §4.6](eu-cellar.md#46-the-backfill-and-the-switch-on-w74)) |

Milestone 2. These sources only keep daily copies for now, so clients do not see them:

| Source | Package | Interfaces | Unit | Daily copies |
| --- | --- | --- | --- | --- |
| FCA Handbook, technical standards and glossary | `uk_fca_handbook` | the FCA's Handbook API, with a key | W5 | not yet: waits for a first copy by hand ([uk_fca_handbook §5](uk-fca-handbook.md#5-what-a-copy-costs)) |
| GOV.UK: HMRC manuals, guidance, regulations, consultations, CMA cases | `uk_govuk` | GOV.UK's search and content API, and its file server | W6 | not yet: waits for a first copy by hand ([uk_govuk §7](uk-govuk.md#7-the-first-copy)) |
