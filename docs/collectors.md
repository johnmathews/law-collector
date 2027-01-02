# Collector framework, runs and scheduling

**Status:** active. **Last updated:** 2027-01-02. **Last verified:** 2027-01-02 (§2.3: [classes](../tests/collectors/test_classes.py), [codes](../tests/runs/test_undeclared_codes.py); §5: [suite](../tests/collectors/test_contract_refused.py), [day](../tests/collectors/test_wordings.py); [`check-texts`](../tests/runs/test_text_check.py); §6.6: [copies](../tests/runs/test_collect_only.py)); 2026-12-31 (§6.5: [the look-back](../tests/runs/test_look_back.py)). **Covers:** `src/lawc/collectors/**`, `src/lawc/runs/**`, `src/lawc/cli.py`. **Supersedes:** none.

> Purpose
>
> How a source's collector is built, tested and run: the collector contract, the
> `source.toml` settings, golden fixtures and replay, the contract suite, what a run
> records, how runs are scheduled and kept apart, and the `lawc` command line. Read it
> with the [onboarding checklist](sources/README.md), which says what to find out
> about a portal before writing its collector. Downloads go through the
> [fetch layer](fetch-layer.md); the job queue is procrastinate
> ([ADR-0003](adr/0003-procrastinate-job-queue.md)).

## 1. The pieces

| Module | What it holds |
| --- | --- |
| `lawc.collectors.base` | the contract: `BaseCollector`, `DocRef`, `RawSnapshot`, `NormalizedDocument`, `Route`, `SourceHttp` |
| `lawc.collectors.source_config` | `SourceConfig`, the validated `source.toml` |
| `lawc.collectors.registry` | finds source packages and loads them (`Registry`) |
| `lawc.collectors.marks` | what a source says about its files besides its reader: `FileChecks`; the gate in front of every reader (section 5.1) |
| `lawc.collectors.contract`, `contract_marks` | the contract checks every source must pass; the second one has those of section 5.1 |
| `lawc.collectors.countries` | the name and the time zone of each jurisdiction, for the API |
| `lawc.collectors.scaffold`, `_template/` | `lawc new-source` and the package it copies |
| `lawc.runs.replay` | golden-fixture replay, value comparison, the purity guard |
| `lawc.runs.service` | `run_source`: one run of one source, recorded in `run` |
| `lawc.runs.reparse` | `lawc reparse`: a backfill's parse failures, or with `--all` every document of a quarantined backfill, re-parsed from storage as a new run (section 6.1) |
| `lawc.runs.correct` | `lawc reparse --expressions`: published documents, read again from storage as a new run (section 6.4) |
| `lawc.runs.reuse` | `lawc backfill --reuse-run`: a backfill that died, run again with the files it stored (section 6.3) |
| `lawc.runs.copies` | the table `fetch_copy`: who writes it, and which copies a source has (section 6.6) |
| `lawc.runs.collect_only` | the run of a source that only keeps daily copies (section 6.6) |
| `lawc.runs.read_copies` | `lawc read-copies`: reads a day's copies with today's reader, as a new run (section 6.7) |
| `lawc.runs.batch_release` | `lawc batch release`: the owner's word that a first batch is right (section 8) |
| `lawc.runs.rates` | what `lawc rates` shows and changes, and the gauge of closed portals (section 8) |
| `lawc.runs.compare` | `lawc compare`: a route's list against what is published (section 8) |
| `lawc.runs.look_back` | a daily run's second look at works that changed some time ago (section 6.5) |
| `lawc.runs.failures` | what earlier runs of a source could not collect, from their rows |
| `lawc.runs.locking`, `lawc.runs.fetch_state` | the per-source run lock; fetch state and raw rows in Postgres |
| `lawc.runs.jobs`, `lawc.runs.worker` | the procrastinate app, the periodic jobs, the worker process |
| `lawc.cli` | the `lawc` command, also the image's entry point |
| `lawc.pipeline` | stages a run's documents, judges the run and publishes it ([the pipeline](pipeline.md)) |

## 2. A source package

A source is a package under `src/lawc/collectors/<key>/`, where `<key>` is
`<jurisdiction>_<source>` in lower case (`nl_bwb`):

```text
nl_bwb/
  __init__.py      COLLECTOR = NlBwbCollector
  collector.py     the collector class
  second_reading.py  the marks in its files, and a second reading (section 5.1)
  source.toml      settings, validated at load
  fixtures/        golden fixtures (section 4)
```

The registry loads every directory there with an `__init__.py` and a `source.toml`,
except names starting with `_` (the template). The key in `source.toml` must equal the
directory name, and `COLLECTOR` must subclass `BaseCollector`.

`source.toml` is checked by pydantic models that forbid unknown keys, so a misspelt
setting is an error at load, not a silent default:

```toml
key = "nl_bwb"
name = "Basiswettenbestand"
jurisdiction = "NL"
enabled = false                    # the worker schedules enabled sources only
collect_only = false               # true: keep each day's answers and publish nothing (section 6.6)
read_copies = false                # true, only beside collect_only: the copies are read and published (section 6.7)
first_batch = 200                  # the most public documents until the owner has released them (pipeline §2.2)
schema_versions = ["bwb-1.0"]      # every file format version parse understands (F15)
refused_schema_versions = []       # versions named only to be refused: parse failures, not drift
# provision_kinds = ["rule"]       # optional, above the first table: the kinds of provisions that parse gives (section 2.3)
# [document_types]                 # optional: the portal's own types to ask for, and the fewest of each
# hmrc_manual = 240                # that a whole list names (section 2.2)
# files_of = ["hmrc_manual"]       # optional, above the first table: the types whose files are copied too (section 2.2)
# [[leave_out]]                    # optional: documents that a person left out (section 2.2)

[about]                            # what the owner's dashboards say about it (section 2.1)
# ... name, country, holds, description, publisher, languages, website, [about.types]

[classes]                          # the class of each type of [about.types] (section 2.3)
wet = "legislation"

# [extents]                        # optional: the parts of the country where a text can apply (section 2.3)
# XX-N = "The north"

[endpoints]                        # named URLs; collectors use config.endpoint("sru")
sru = "https://zoekservice.overheid.nl/sru/Search"

[hosts."zoekservice.overheid.nl"]  # the fetch layer's HostPolicy, one per host
accept = "application/xml"         # required: some APIs answer 406 without it
rate_per_second = 1                # the start rate; `lawc rates` changes it while runs collect
crawl_delay_seconds = 0
ceiling_per_minute = 60            # the most `lawc rates set` accepts; default: the start rate
max_concurrency = 1
# only_paths = ["/api/"]           # only for a host whose robots.txt forbids other paths: nothing else is asked
# bearer_setting = "..."           # only for a host that asks for a key: the setting that holds it, never the key

[schedule]
cron = "0 3 * * *"                 # five fields, checked by croniter
timezone = "Europe/Amsterdam"
overlap_hours = 48                 # each run looks back this far past the last one
initial_lookback_days = 2          # how far the first run looks back
look_back_days = 14                # read works changed in these days again (section 6.5); default 0

[health]                           # baselines for the health checks (W10)
volume_min = 0
volume_max = 5000
required_fields = ["expression.title", "provisions.text"]
change_threshold = 0.2             # share of published works one run may change before it is held

[licence]
name = "CC0 1.0"
url = "https://creativecommons.org/publicdomain/zero/1.0/"
attribution = "Bron: overheid.nl"
takedown = "Withdrawn regulations become tombstones in the next run."
```

`first_batch` is a number from 1 to 200. Each source that publishes needs it, and a file without it does not load. A source with
`collect_only = true` needs it from the moment that `read_copies = true` is set. Three sources may leave it out, by name:
`WITHOUT_FIRST_BATCH` in `lawc.collectors.source_config`. A higher limit needs a change to that code.

Every endpoint's host must have a `[hosts]` policy, and the fetch layer refuses any
other host. Sources that share a host must agree about its rate, ceiling and concurrency (a test
checks). `bearer_setting` takes only a name from `lawc.config.PORTAL_KEYS`; any other is an error at load, which does not
repeat the value, in case somebody put the key itself there ([fetch layer §2.2](fetch-layer.md#22-a-key-for-a-portal)). `refused_schema_versions` (default empty) lists versions the collector names
but refuses on purpose, such as nl_op's editing-tool export
([nl-op §5](sources/nl-op.md#5-from-a-publication-to-a-document)): `parse` raises for
them, so such a file counts as a parse failure, not as schema drift. A name in both
lists is an error at load. `required_fields` takes paths from `REQUIRED_FIELD_PATHS` in
`lawc.collectors.base`: `work.*`, `expression.*`, `provisions` and `provisions.*`.

### 2.1 What the source is

The key and `name` say little to a reader who does not know the portal, and there will be
hundreds. So `[about]` says in plain English what the source is, for the owner's dashboards
([health §8](health.md#8-grafana-dashboard-and-alert-rules)). It is required, and the API does
not return it.

```toml
[about]
name = "Dutch laws and regulations"            # at most 45 characters: one line in a table
country = "Netherlands"                        # the same for every source of a jurisdiction
holds = "Acts, decrees, ministerial regulations, treaties"   # at most 60
description = "Every Dutch act, decree, ministerial regulation and treaty, as it reads after each amendment. The main source for Dutch law."
publisher = "KOOP: Basiswettenbestand (BWB)"   # with the portal's own name
languages = ["Dutch"]
website = "https://wetten.overheid.nl"         # for people; no collector asks it

[about.types]                                  # each `work.type` that parse gives, in English
wet = "Act of parliament"
```

Every type of a fixture must have a name (the contract suite checks). nl_op and eu_cellar have a
fixed list of types, and a test compares it. nl_bwb takes the type from the file, so a new one can
appear; the dashboards count a type without a name as "other".

### 2.2 What to ask for, and what to leave out

All three are optional, and only a collector that reads them has any use for them. Today that is `uk_govuk`.

- **`[document_types]`** names the types of documents to ask for, in the portal's own words, each with the fewest that a whole
  list names. With fewer, the collector reports a gap. Put 0 where there is no such number. A collector can give a type a meaning of its
  own: `html_publication` of `uk_govuk` is never in the list, and counted only in a copy of everything.
- **`files_of`** names those of these types whose files (PDF, Word) are copied too. A name that `[document_types]` does not have is an error at load.
  It stands above the first table of the file. The row of each copy keeps it (`stats.copies.files_of`), so a later reading asks for the files that the copy has.
- **`[[leave_out]]`** names one document that fails every day, which would keep every copy incomplete:

  ```toml
  [[leave_out]]
  address = "https://www.example.org/api/document/12"   # the `url` in the run's failed_documents
  reason = "answers 500 every day"
  since = 2027-01-31
  ```

  All three are required, and the host must have a `[hosts]` policy. A person adds it, in a pull request. The collector does
  not ask for it, counts it in the run's `skipped`, and names it with its reason in every run's log. In a copy of everything `uk_govuk` also
  warns about an address that matched nothing, such as one with a typing error.

### 2.3 Classes, extents and kinds of provisions

Three words that clients can filter on. What a source does not say stays empty.

- **`[classes]`** gives each type of `[about.types]` its class: `legislation`, `regulator_rules`, `guidance` or
  `publication`. Each source that publishes needs it. When a type mixes two, the source's own label on the document decides:

  ```toml
  [classes]
  staatsblad = "legislation"
  staatscourant = { label = ["document_types", "OVERHEIDop.Rubriek"], starts_with = "algemeen verbindend voorschrift", then = "legislation", otherwise = "publication" }
  ```

  `label` is a place in the work's `metadata`. A document without the label is `otherwise`. The class is not stored
  (`lawc.collectors.classes`), so another rule here holds for every document at once, and no event tells it.
- **`[extents]`** lists the parts of the country that the source names, each code with its name. Use ISO 3166-2 codes
  where they exist.
- **`provision_kinds`** lists the kinds that the reader gives to provisions: `rule`, `guidance`, `evidential_provision`
  and `other`. It stands above the first table of the file. Leave it out when a document is of one kind: its class says it.

A document with a code or a kind that is not declared here is not published. The run counts it as a failure
of `parse`, and names it.

## 3. The collector contract

A collector subclasses `BaseCollector`, gets its `SourceConfig` as `self.config` and a
`SourceHttp` as `self.http`, and implements:

| Method | Does | Rules |
| --- | --- | --- |
| `routes()` | the API routes, primary first | each `Route` names its hosts; `backfill=True` marks a route with deep history, and `discover=False` one that can only backfill (eu_cellar's scoped routes) |
| `discover(since, *, route=None)` | yields a `DocRef` per changed item | an async generator: it streams, never builds the whole list |
| `backfill(start, end, *, route=None)` | yields `DocRef`s for a date window | optional; override it only together with a `backfill=True` route |
| `fetch(ref)` | returns a `RawSnapshot` | the default fetches `ref.url` through `self.http` and checks `ref.sha256`/`sha512` |
| `parse(raw)` | returns a `NormalizedDocument` | pure: no network, database, clock or randomness |
| `declared_schema_version(raw)` | the version the file declares, or None | a cheap sniff that never raises; must agree with `parse` |

`self.http.get(url)` fetches through the [fetch layer](fetch-layer.md) with the
source's host policies and conditional GET: it sends the stored ETag or
Last-Modified, and on `304` returns the stored body. It returns a `Fetched`: the
fetch-layer result and the body. `require_body()` gives the body, or raises
`FetchFailedError` for any outcome other than `ok` or `not_modified`. `get` also takes
`incomplete_if`, the response headers that mark an answer as cut short (eu_cellar:
`X-SQL-State` on a partial SPARQL answer): the fetch layer retries it under the host's
retry policy and, cut on every try, returns an `error`, counted so in the run's fetch
outcomes ([the fetch layer](fetch-layer.md)).

`self.http.post_json(url, body)` asks a question with a JSON body and returns a `Fetched` too
([fetch layer §2.1](fetch-layer.md#21-a-post-that-only-reads)). `Fetched.snapshot(ref)` makes the `RawSnapshot` of a
document from either, so a collector whose documents come by POST overrides `fetch` in one line.

`self.route(name)` resolves a route name and raises `UnknownRouteError` (a `ValueError`)
for an unknown one.

A collector may implement `CollectsNamedWorks`: it can then collect works named by their
ids, in place of a window (`lawc backfill --works`;
[eu_cellar §4.3](sources/eu-cellar.md#43-collecting-named-works-w51)).

A collector may also implement `CountsWorks` (`lawc.collectors.base`): the routes it can
count (`countable_routes()`), `count_works(routes, start, end)` (the distinct works of
those routes' parts together, by a read-only query) and its averages
`documents_per_work` and `seconds_per_document`. `lawc count` (section 8) uses it;
eu_cellar's scoped routes are the only ones today. Its seconds are an estimate since the
request rate changed ([eu_cellar §4.1](sources/eu-cellar.md#41-the-scoped-backfill-w32)).

A collector may also implement `ComparesWorks`, which adds to `CountsWorks` what `lawc compare`
(`lawc.runs.compare`) needs to hold a route's list against the published documents: the list page
by page, what a run would collect of each work, and why a work is not in the list. Only
eu_cellar's two in-force routes can be compared
([eu_cellar §4.4](sources/eu-cellar.md#44-comparing-a-list-with-what-is-published-w64)).

A collector may implement `LooksBack`: `look_back(since, may_go_on, listed)` yields the works changed since a day, in
batches, without those its `discover` read already, and an alias that names each document's work also
when the source moves it. It asks `may_go_on` before each list of works, and tells `listed` how many works they
named and which of them failed. The run then collects what is not stored yet
(section 6.5). Only eu_cellar does.

`version_of(ref)` gives a reference's start date and name from the reference alone, so the API can
name a version that could not be collected ([data model §6](data-model.md#6-change-withdrawal-and-quarantine)).
The default is None; only eu_cellar gives them. A collector that wraps another has to pass it on
(`lawc.runs.reuse`, `lawc.runs.reparse`). A re-parse also takes over the entries of the run it reads
again (`stats.reparse.failed_versions`).

`emits_withdrawals` is a class attribute, true by default. A source with no signal for a
withdrawal at all sets it to false (eu_cellar only). It is a promise, and the run holds the
source to it: a `WITHDRAWN` reference from such a source fails the run. In return, a later
run that died without a withdrawal count does not block a re-parse (section 6.1).

A `DocRef` names one item: `native_id`, the document `url`, optionally the
`expression_native_id`, `language`, `route`, expected `sha256`/`sha512` and `hints`
for `parse`. A withdrawn item is a `DocRef` with `kind=DocRefKind.WITHDRAWN` and no
URL; the run hands it to the sink, which makes it a tombstone (F6). A run skips a
second `DocRef` with the same kind, ids, language and URL.

`NormalizedDocument` is what `parse` returns: the work (jurisdiction, native id,
type, aliases by scheme), the expression (fields named as the `expression` columns in
[the data model](data-model.md), with the four kinds of date and provenance:
`source_url`, `retrieved_at`, `raw_sha256`, `source_format`, `schema_version`), and
the provisions in document order (path, number, heading, text; paths unique). Its
validators reject intervals that end before they start and timestamps without a
timezone. `unstated` names what the source's answer left out, for a source whose answers
are incomplete for a time ([pipeline §3](pipeline.md#3-publishing-a-staged-document)).

Some fields are only for a source that says them. Leave them out otherwise:

| Field | On | Holds |
| --- | --- | --- |
| `extent` | expression, provision | the codes of `[extents]` where the text applies; on a provision only when it differs from the version's |
| `source_changed_on` | expression, provision | the source's own date of last change |
| `state`, `state_since` | expression | the source's mark on the whole version (`no_longer_current`), and its date |
| `state` | provision | `not_in_force`: the source shows a provision that does not hold |
| `kind` | provision | one of `provision_kinds` |
| `page_url` | expression | the official page, for people |
| `first_seen` | expression | true for a source that publishes only its current text, without dates of its own |
| `unapplied_effects` | document | the amendments that the source knows of and has not put in the text yet |

With `first_seen`, `valid_from` is the day of retrieval in the source's time zone, `source_declared` is false and there
is no `valid_to`: publishing keeps the first day and sets the ends. The `native_id` has to change with the source's content
(its date of last change and a short code of that content, never of our text), and holds no `~`.

**`unapplied_effects`** is a list of `UnappliedAmendment`, or None when the file does not say. An empty list says that
there are none, and publishing then deletes the stored ones ([pipeline §3](pipeline.md#3-publishing-a-staged-document)).
So give None, never an empty list, for a file that has no such list. Each amendment has:

- `source_id`: the source's own id of it, the same in every file and once in a list;
- `affecting`: the amending act as the source cites it. `affecting_url` is its official page. An http address is
  refused, so turn it into https;
- `affecting_provisions`, `affected_provisions`, `effect_type`, and `requires_applied` (whether the source still has to
  put it in the text), each None when the source does not say;
- `dates`: each day on which it starts to hold, with the `part` if only a part does (`for specified purposes`);
- `date_to_come`: true when the source says that a day is still to be fixed, for all of it or for a part.

`parse` raises `ParseError` for a file it cannot read.

## 4. Golden fixtures and replay

Each case in `fixtures/` is three files:

| File | Holds |
| --- | --- |
| `<case>.raw.<ext>` | the bytes exactly as the source served them |
| `<case>.meta.json` | the `DocRef`, `source_url`, `retrieved_at` and `media_type` of the fetch |
| `<case>.expected.json` | the `NormalizedDocument` that `parse` must return, as JSON |

An expected file of `{"parse_error": "<text>"}` says that `parse` must raise
`ParseError` with that text in its message: use it for a challenge page or a broken
file. Record 5 to 20 cases, covering the edge cases found during onboarding.

`lawc replay <key>` parses every case and compares the result with the expected file
field by field, so a changed value fails even when the shape is right:

```text
FAIL    demo/example
    provisions[0].text: expected 'This Act applies to everything.', got 'This Act applies to examples.'
0/1 fixtures match
```

Long texts are shown as a unified diff. Replay also fails when `parse` is not
deterministic (it parses twice), when `declared_schema_version` disagrees with the
parsed `schema_version`, or when that version is not in `schema_versions`.

While parsing, a purity guard is on: an audit hook refuses sockets and subprocesses,
and the clock (`datetime.now`, `date.today`, `time.time` and the like) is hidden in
the collector's own modules. A violation fails the case even if `parse` swallowed the
error.

`lawc replay <key> --update` rewrites the expected files from the current parser.
Review the diff before committing it: it is how a parser change is accepted.

## 5. The contract suite

`tests/collectors/test_contract.py` runs every check in `lawc.collectors.contract`
on every source package, the template, and two test-only sources in `tests/collectors`: `toy_source`
with JSON files and `page_source` with web pages. A source passes when:

1. it loads: valid `source.toml`, matching key, a `COLLECTOR` class;
2. it lists at least one route, route names are unique, and every route names hosts
   that have a `[hosts]` policy;
3. `discover` (and `backfill`, if overridden) are async generators, and `backfill` is
   overridden exactly when a route says `backfill=True`;
4. it has at least one document fixture, a fixture that parses covers every declared
   schema version, and a `parse_error` fixture that `declared_schema_version` names with
   it covers every refused one;
5. every fixture replays cleanly (section 4);
6. built without a fetch layer (replay, the repair sandbox), `self.http.get` raises
   `NetworkDisabledError`;
7. every type that a fixture parses to has a name in `[about.types]`;
8. its jurisdiction is a country with a name and a time zone: a code of ISO 3166-1 (`GB`, not `UK`) or `EU`,
   its name in `[about].country`, and its own zone in `[schedule].timezone`. The API takes "today" from
   them. A code that ISO leaves free, such as `XX`, is for examples and cannot be enabled. For `NL`, `EU`,
   `DE` and `GB`, whose zones the API has itself, only the name is checked and not the zone. Check that one by
   hand, because the day of a version can come from it (section 5.1);
9. it has its list of marks, its second reading and its hard cases, and the count of the marks and the
   second reading notice a broken file (section 5.1);
10. once it is enabled, the word `TODO` is nowhere in its `source.toml`, not in a comment either;
11. each extent and each kind of provision in a fixture is declared in `source.toml` (section 2.3);
12. a `first_seen` version in a fixture starts on the day of its retrieval, in the source's time zone.

Checks 4, 5, 7, 9, 11 and 12 need a reader, so a source with `collect_only = true` passes without them until it has
`read_copies = true`. The others stay. A source with `enabled = false` is free of check 10 only: a run by hand publishes too.

`lawc new-source <key>` copies `_template` into a new package that passes them all. Each `TODO` in it is for
the author. Once its jurisdiction is a real country, the suite asks for the country's name and zone and for
the reasons for missing hard cases. Once it is enabled, it asks for the rest of `source.toml`. Replace its
endpoints, marks, parser and fixtures with the source's own, keeping the suite green.

### 5.1 The marks, and a second reading

A portal marks parts of a text: deleted, not in force yet, a table, a footnote. A reader that skips a mark
without a word publishes a wrong text. In the EU files that went wrong 47,052 times. So the class of a
source that publishes has `checks`, a `FileChecks` (`lawc.collectors.marks`). This one is for a portal with
`<del>` and `<ins>` in its files:

```python
def count_marks(body: bytes) -> dict[str, int]: ...  # {"del": 2, "ins": 1}, also names nobody knows
def compare(
    body: bytes, shown: Iterable[ShownText], deleted: Collection[str], *, on: date
) -> Reading | None: ...


CHECKS = FileChecks(
    marks={"del": Decision.LEAVE_OUT, "ins": Decision.SHOW, "math": Decision.REFUSE},
    count_marks=count_marks,
    second_reading=compare,
    hard_cases={
        HardCase.DELETION: Example("act_with_deletion", "del"),
        HardCase.TABLE: "the portal gives each table as a picture, without text",
        HardCase.FORMULA: Example("act_with_formula", "math"),
        HardCase.ANNEX: "its acts have schedules, which are ordinary sections",
        HardCase.WORDINGS: "the portal has one file for each version, with one wording",
    },
    unknown_mark="<{name}>{passage}</{name}>",
)
```

**A whole example, for web pages,** is the test-only source
[`page_source`](../tests/collectors/page_source/second_reading.py).

**The marks**

- **A mark** is whatever tells how to read a piece of text: an element, the value of an attribute, or words
  ("Earlier wording") in a format that has nothing else. Its name is written as the file writes it.
- **Every element is a mark, also those around the act.** `html`, `body`, `h1` and `p` are `SHOW`; `head`, `nav` and
  `footer` are `LEAVE_OUT`. A new element in the page is then noticed too. Let the second reading go through the tags
  one by one, because a parser that repairs pages can drop a `<head>` that the suite puts in the middle.
- **`LEAVE_OUT`** is for text that is never shown, on no day. Text that is shown on some days is `SHOW`, and so is a
  mark that never holds text, such as `<br>`.
- **One element with two meanings** is counted by its name, and beside it by what tells the meaning. In `page_source` each
  raised figure counts as `sup` (`SHOW`), and the number of a footnote also as `sup><a` (`LEAVE_OUT`). When
  nothing in the file tells them apart, the decision is `REFUSE`.
- **`unknown_mark`** says how a mark stands around a passage in the file. Inside JSON, write a quotation mark as `\"`.
  `other_forms` is for a mark that is left out and stands in another form:
  `{'class="old"': '<p class="old">{passage}</p>'}`. The suite says so when it needs one.
- **`open` and `close`** give the suite the text in UTF-8 and put it back. A ZIP needs none. For a file in another
  character set they convert it. Nothing can write a PDF again, so there `open` gives the extracted text, `close`
  gives that text as it is, and both functions also take it in place of the PDF.

**The second reading**

- **`second_reading`** is `compare` above. The first three arguments come by position, `on` by name. The `kinds` of the
  `Reading` are empty when our text is right, and `sample` has a piece of text for each kind. `deleted` has the paths
  of the provisions whose text is our own line.
- **Both functions are pure, stand in `second_reading.py`, and use none of the reader's code,** nor shared
  code that the reader calls, not through a cache either. Otherwise a fault of the reader is in the check as well.
- **They never raise an error for a wrong text or an unknown mark.** An error is no answer. Return the difference.
- **It stands in `checks`,** never on the class itself: only that in `checks` is tested. The suite refuses the
  other one of every source but `eu_cellar`.

**The day.** A file can have two wordings side by side, as in Finland ("Aiempi sanamuoto kuuluu:") and Sweden
(`U:` and `I:`). The one in force on the day `on` is right, and the other one is a difference. A run, the look
after it, `lawc check-texts` and the suite all take that day from one function in `lawc.collectors.marks`:

```python
def day_of(
    valid_from: date | None, retrieved_at: datetime, *, source_declared: bool, timezone: str
) -> date: ...
```

- **The source states the first day of the version** (`source_declared` is true): `on` is `valid_from`.
- **It states none:** set `source_declared` to false. `valid_from` is then ours ([data model §3](data-model.md)),
  and says nothing about the wording. `on` is the day on which the file was retrieved, in the source's
  `[schedule].timezone`.
- **The reader uses `day_of` too,** the one function that it shares with the checks:
  `day_of(None, raw.retrieved_at, source_declared=False, timezone=self.config.schedule.timezone)`. The second
  reading takes the day from `on` only.
- **A coming wording without a date** is not in force on any day yet, so it is not shown. The fixture for
  `HardCase.WORDINGS` needs one with a date, or no day can tell the two apart.

**In a run,** `read_decided` counts the marks first. An unknown or refused mark fails that document alone, as
`unknown_mark`, with the names and how often each occurs, and no text of the reader is used. The reader is still
asked whether the file is a page for people, such as "the portal is being maintained". If it raises
`WebPageError`, the stage is `web_page`, and the run sees that the portal is down. **Raise it for a sign of such
a page,** such as its title or a class that only those have, and never because something of an act is missing: that can be
a new layout, which is a `ParseError`. When the count itself fails, the reader's own error is the reason, if
it has one. Replay and the repair agent have the same gate.

**The second reading compares a text each time that a run reads its file,** and a text that differed again after each
daily run until it is right ([health §9](health.md#9-does-our-text-say-the-same-as-the-file)).

**After the list is mended,** the stored file is read again, without a change at the portal:

- a daily run lists the document again for `overlap_hours`, and for `look_back_days` if the source looks back;
- after that nothing lists it: run `lawc run <key> --since <the day of the failed run>`;
- for a backfill: `lawc reparse <key> --run N`.

The alert about the name ends with the decision, not when the document came. So look at `failed_documents`.

**The suite breaks the source's own fixtures.** It chooses the places itself, evenly, among those from which the
reader takes our text:

| Broken | Who has to notice |
| --- | --- |
| in our text: a passage or a whole article gone or doubled, other words, two words that changed places, two articles that changed numbers | the second reading |
| in the file: a passage gone or doubled | the second reading |
| in the file: each mark that is left out, put around text that we show | the count, and the second reading: that text may no longer be shown |
| in the file: marks with invented names around a passage, and each known mark with an invented name | the count |
| the day: long ago and far ahead, for the fixture with two wordings | the second reading, on one of the two |
| the day of retrieval: long ago and far ahead, for that fixture if the source states no first day | nobody: the reader has to show the wording of that day |

The check fails when one of them calls that good or raises an error, and when a fixture is not clean unbroken or not
clean after `open` and `close`. Three passages at least must stand in the files word for word.

**What it cannot see,** and a reviewer must:

- whether a person decided on each mark. A list that a program made from the fixtures passes;
- whether a decision is right, and whether the reason for a missing hard case is true;
- a mark with the decision `SHOW` that neither reading shows, such as a `<sup>` that both drop: 10³ becomes 103;
- whether the second reading has the reader's fault in code of its own;
- whether the source really states the first day, where `source_declared` is true;
- a mark that no fixture has, when it is no `LEAVE_OUT`. A mark of signs only, such as `***`, is never renamed;
- a mark in a form that neither `unknown_mark` nor `other_forms` shows;
- a coming wording whose day comes while the portal changes nothing. Our text is right for the day on which the file
  was read, and only a new reading shows the new wording. So such a source has to list the document again on that day.

**The exceptions** are the sources of milestone 1, by name, in `EXEMPT` (`contract_marks.py`): `nl_bwb` and
`nl_op` have none of this (W87 and W93 add it), `eu_cellar` has no decision for each mark (W93). Its second reading
is checked, without the XHTML files, which it cannot read, and is the only one on a class. A test pins the three with all
that each is free of, so no source and no exception is added.

## 6. Runs

`run_source(env, source, *, kind, since, window, route, sink)` runs a source once:

1. It checks its arguments (a backfill needs a window and a backfill route; a window
   belongs to backfills only; the route must exist; a run that is not a backfill
   cannot take a backfill-only route, `discover=False`) and raises `ValueError` before
   writing anything. `lawc run --defer` and `lawc backfill --defer` make the same check
   before queueing, and `lawc discover` before its first request.
2. It upserts the `source` row and takes the source's run lock (section 7). If another
   run holds it, it raises `SourceBusyError` at once.
3. It fails any `running` row the source still has, with error `abandoned: ...`: the
   process that wrote it died, since it no longer holds the lock.
4. It inserts the `run` row (`status = running`) and commits it.
5. It discovers: `discover(since)`, or `backfill(start, end)`. Without `since`, it
   starts `overlap_hours` before the start of the last successful run on the primary
   route, or `initial_lookback_days` ago on the first run (the rule is below).
6. For each new `DocRef`: a withdrawal goes to the sink; a document is fetched (the
   bytes into the blob store, a `raw_snapshot` row, `fetch_state` updated), its
   declared schema version counted, parsed, and passed to the sink with its raw
   snapshot. A document that fails is counted, and the run goes on. A document the
   fetch layer kept as `unverified` (its declared size and hash both disagree: a stale
   record, [fetch layer §4.1](fetch-layer.md#41-declared-hashes-and-integrity)) is not a
   failure: it is counted in `stats["unverified"]` and `lawc_fetch_unverified_total`,
   and the run puts its integrity into the document's `expression.metadata["integrity"]`
   (`with_integrity`) before the sink, so the staged document and the published
   expression's `source_metadata` keep it. `parse` never sees it.
   Then a run that is not a backfill looks back, if the source asks for it (section 6.5).
7. It finishes the row in one update: `status`, `finished_at`, the counts,
   `schema_versions`, `stats` and `error`.

`status` says whether the run completed, not whether it was healthy:

| Status | When |
| --- | --- |
| `succeeded` | discovery finished, even if some documents failed |
| `failed` | discovery broke off (an error in the collector), or no request may go out any more: the portal refused one or is closed, it asked for too long a pause, it gave no answer to request after request ([fetch layer §3.5](fetch-layer.md#35-a-host-that-stays-silent)), or the database that holds its pace stayed away ([fetch layer §3](fetch-layer.md#3-host-policy-and-pace)); `error` says why |
| `cancelled` | the process was stopped mid-run (a worker shutting down), or a person cancelled a run stopped by hand (`lawc runs cancel`, section 7) |

One refusal does not fail its run: `eu_cellar` counts the works once more after the last page
of a scoped backfill, and only logs an error of that count. A refusal there closes the portal,
but the run can end `succeeded`. Its verdict is `blocked` all the same, so nothing is published.

`run_source` leaves `verdict` NULL and writes no expressions, provisions or change
events. So does the run of a source that only keeps copies, and nothing judges it later (section 6.6). Without a sink, parsed documents are counted and dropped. Scheduled jobs,
`lawc run` and `lawc backfill` call `lawc.pipeline.run_pipeline` instead, which passes
`StagingSink` as the sink (each document and withdrawal becomes a `staged_item` row),
then judges the run, writes `verdict` and publishes only a `publishable` run
([the pipeline](pipeline.md#1-stage-judge-publish)). It also passes `since`: the start
of the source's last *published* run minus `overlap_hours`, so a quarantined or held
run's items are discovered again.

**Only the primary route moves the start** (`lawc.runs.service.discovery_start`, for both).
Another route can miss what only the primary lists: `nl_op`'s `event-files` misses a
change to the metadata alone. So a fallback run, or a hand run with another `--route`,
publishes what it finds, and the next primary run still reads from the last primary run.
After a long outage that window is long, and most of it comes back unchanged. A run that got
too little does not move it either, until lists were short on seven days; a run that found nothing never does, nor
one with a later `--since` than its start would have been
([health §4](health.md#4-did-the-run-get-everything)). A backfill
never moves the start, and a run without a recorded route counts as primary. Until a
primary run has moved the start, a run reads again from the `since` of the source's first run, on any route.
Renaming the primary route, or putting another first, has the same effect until a run on the new primary
succeeds.

`run.stats` holds:

| Key | Value |
| --- | --- |
| `route`, `since`, `window` | what the run asked for |
| `works` | only for a run of named works, which has no `window`: their ids, each once |
| `fetch_outcomes` | fetch-layer outcomes, counted (`ok`, `not_modified`, `blocked`, ...) |
| `fetch_outcomes_by_host` | the same per host, by the host that gave the final answer. Triage reads the failing host from it ([health §6](health.md#6-triage)) |
| `withdrawn`, `duplicates` | withdrawals seen; repeated `DocRef`s skipped |
| `unverified` | documents fetched and kept as `unverified` (a stale declared size and hash); not failures. Health holds a run with too many ([health §3](health.md#3-checks-and-the-order-of-the-rules)) |
| `failures` | failed documents by stage: `fetch`, `web_page` (a page for people came in its place), `host_not_allowed`, `hash_mismatch`, `parse`, `invalid_document`, `unknown_mark` (section 5.1); a re-parse also `snapshot_missing`, `snapshot_ambiguous` and `not_rediscovered` (section 6.1) |
| `unreadable_works` | how many works had a document that was fetched and could not be read ([health §3](health.md#3-checks-and-the-order-of-the-rules)) |
| `listed` | not for a backfill: the ids of what the run listed, each by its `expression_native_id`, else its `native_id`. `again`: those that changed in the last `overlap_hours`, which the next run must list too; `other`: the rest; up to 5,000 of each, and `cut` when there were more |
| `starts_late` | only for a run whose `--since` is later than its start would have been; never for a source's first run |
| `again_after` | only for a daily run made once more: the id of the run that got too little |
| `short`, `start_moved` | only for a run that got too little: what it lacked, or what the source moved on without ([health §4](health.md#4-did-the-run-get-everything)) |
| `unpublished` | only when some did not come back: the documents that a held, quarantined or failed run had listed, as `count` and up to 1,000 ids under `missing` ([health §4](health.md#4-did-the-run-get-everything)) |
| `failed_documents` | the first 50 failures: native id, URL, stage, reason, `raw_sha256`, and `name` where the source's list has one (`DocRef.name`). A character Postgres cannot store is written as `\ufffd` |
| `failed_snapshots` | every `parse`, `invalid_document` and `unknown_mark` failure, and each stored file that a reader took for a web page (`web_page`), up to 10,000: `[expression_native_id, raw_sha256]`, so a re-parse pairs it with its stored file by hash (section 6.1) |
| `failed_refs` | the first 5 files that could not be read (the same three stages): `raw_sha256` and what a golden fixture's `.meta.json` holds, with the whole reference and its hints. The repair agent makes a fixture from it ([repair agent §5](repair-agent.md#5-the-agents-tools)) |
| `failed_expressions` | every failure of a document with an `expression_native_id`, up to 10,000: `[expression_native_id, stage, digest]`. The stage is `too_large` for a file over the download limit. The digest is of what was read: the format and the source's description, and for an `unknown_mark` the list of marks (section 6.5) |
| `failed_versions` | the same failures, up to 10,000, when the collector can say which version it is (`version_of`): `[expression_native_id, native_id, language, valid_from, name, reason]`. Publishing writes them to `missing_version` ([data model §6](data-model.md#6-change-withdrawal-and-quarantine)) |
| `skipped` | works that discovery left out, per reason. Also for a run that failed in discovery, whose count can be the reason. Only for a collector that counts them (`BaseCollector.skipped`; eu_cellar), so a missing key does not mean none |
| `look_back` | only when the source looks back: what it did (section 6.5) |
| `reparse_of`, `reparse` | only for a re-parse: the run it re-parsed, and its pairing and `--all` counts (section 6.1) |
| `reuse` | only for a rerun with `--reuse-run`: the run whose files it took, and how many (section 6.3) |
| `copies` | only for a run that keeps copies and publishes nothing: whether its copy is complete, and why not (section 6.6) |
| `read_copies` | only for a run that read a day's copies: the run that made them, their day and when it began (section 6.7) |
| `corrects` | only for a correction with `--expressions`: how many documents and stored answers it read, and what it could not read (section 6.4) |
| `read_again` | the versions whose file was read a second time ([pipeline §3](pipeline.md#3-publishing-a-staged-document)): `versions`; `differ`, those that read differently; `unclear`, the provisions of which nobody can say whether the law or the reader changed them; `unread`, the versions that could not be read, with up to 100 `names` |
| `remarks` | what a reader decided and a person should look at: how many of each of the `kinds`, and the `first` 50 with the document's id and the place |
| `second_reading` | only for a source with a second way of reading its files ([health §9](health.md#9-does-our-text-say-the-same-as-the-file)), its look-back included: how many texts were `checked`, and of those `differs`; `failed` and `not_checked`; `contradicts`, the files that are at odds with themselves; `other_number`, the texts with an annex or recital that we give another number than its title has; `signs_by_name`, the texts with a sign of a formula that we show by its name (`[IE]`); `settled_before`, the rows that a person had found right already; `unsaved`, the document, file and state of each row that could not be written, which the next daily run or `lawc check-texts --open` writes; `kinds`, the texts with each kind of difference; `unknown`, up to 50 names with their number of files and the first document, and `unknown_left_out`, how often a text had another one. The documents are in `text_check` |
| `required_fields` | per `health.required_fields` path: `{"blank": n, "total": n}` over parsed documents |
| `schema_drift` | only when present: `{"undeclared": {version: count}, "declared": [...]}` |
| `web_pages` | only when one came: the web pages in place of a document or a list, also in the look-back ([fetch layer §4.2](fetch-layer.md#42-a-web-page-in-place-of-a-document)) |
| `outcomes_set_aside` | of `fetch_outcomes`, the failed requests that were not a document's last one, and the last one too when it brought a web page. Triage leaves them out ([health §6](health.md#6-triage)) |
| `not_acceptable` | only when above 0: the documents whose last answer was a 406. Triage counts them with the 404s |
| `refused` | only when a portal refused a request: its answer |
| `closed_host` | only when a host refused a request or was closed: that host. The run's staged documents stay until it is open again |
| `stopped`, `stopped_host`, `stopped_requests` | only for a run that ended early through no fault of its collector: `lock`, `database`, `pause`, `no_answer` or `key` (a portal's key is missing or is no key). For a pause the host that asked for it, and for `no_answer` the silent host and the number of its requests in a row without an answer; `error` has the last one's reason. Triage counts it as passing and runs the source again, except for a backfill: that one waits for `--reuse-run` ([health §6](health.md#6-triage)) |
| `cancelled` | only for a run cancelled by hand: `{"by": "operator", "reason", "at"}` (`lawc runs cancel`) |
| `closed` | only for a run that was not published and that nobody needs any more: `{"by": "operator", "reason", "at"}` (`lawc runs close`) |

**Progress.** `stats` is written when the run ends. Until then a run logs one INFO line
every 1,000 discovered documents, with the failures by stage:
`progress: 12000 discovered, 11950 files (11400 reused), 11940 parsed, 60 failed (fetch 50, parse 10)`.

**Schema drift (F15).** Every document's declared schema version is counted in
`run.schema_versions`, even when parsing fails. A version that `source.toml` lists in
neither `schema_versions` nor `refused_schema_versions` goes into `stats.schema_drift`, a
warning log line, the `lawc_run_schema_drift_total{source,schema_version}` counter and
`RunOutcome.schema_drift`. It does not stop the run: the health checks and the healer
(W12) act on it. A refused version is known: its file fails `parse`, so it counts in
`failures.parse` and `failed_snapshots` (and in `schema_versions`), never in
`schema_drift`. Finished runs also count in `lawc_runs_total{source,kind,status}`.

**Skipped items.** Items a source's discovery sees and deliberately leaves out, such as an
out-of-scope collection or class, or an item with no text in a collected language, count in
`lawc_collector_skipped_items_total{source,reason,collection}`. The counter lives in
`lawc.collectors.metrics` so every source shares one registration; `nl_op` and
`eu_cellar` count into it. Skips are not failures. eu_cellar's are also in `run.stats.skipped`.

### 6.1 Re-parsing a run's failures (`lawc reparse`)

`lawc reparse <key> --run N` (`lawc.runs.reparse.reparse_run`) re-parses the documents
backfill N failed to parse, after a parser fix, from the raw files already stored. It
sends **no request to the source**. It is a new run through `run_pipeline`: kind
`backfill`, run N's route and window, staged, judged by the usual rules (the health
checks and the hold) and published only if publishable.

1. **Refusals.** It reads run N's row and refuses, with exit `2` and nothing written:
   an unknown run, a run of another source, a run that has not finished or did not
   succeed (its discovery broke off, so it cannot be replayed), a run with no
   window (a daily run: its discovery depends on the day it ran), a run with no `parse`,
   `invalid_document` or `unknown_mark` failure and no stored `web_page` (without `--all`, section 6.2), and a re-parse
   (`stats.reparse_of` set; re-parse the original run instead). Both modes also refuse
   on withdrawals (below). A backfill started without `--route` records the source's
   primary route; when that route cannot backfill, the re-parse uses the collector's
   default backfill route, as run N did.

   **Withdrawals**, in both modes, with or without `--all`. A re-parse re-stages no
   withdrawal, and a withdrawal of a work that was never published writes no
   tombstone (publish only counts it in `stats.publish.unknown_withdrawals`), so no
   row can say what was withdrawn. One coarse rule, closed on missing data, therefore
   applies to run N and to every later run of the source (a higher id than run N's: ids
   only increase, and runs are serialised by the source's lock, so no clock is read): a
   run passes only when it is finished and either withdrew nothing (`stats.withdrawn`
   is 0) or was published with every withdrawal tombstoned (verdict `publishable` and
   `stats.publish.unknown_withdrawals` exactly 0). A tombstoned work stays withdrawn:
   publish lifts a tombstone only for a copy retrieved after the withdrawal, and a
   re-parse's copies keep run N's time. So the re-parse is refused while a later run is
   still running or recorded no whole-number `withdrawn` (an abandoned run, closed
   with no stats, counts: collect the window again; except for a source that declares
   `emits_withdrawals = False`, whose finished run without a count withdrew nothing); when a later run withdrew works
   and is not publishable (quarantined, held, blocked, failed, never judged) or its
   `unknown_withdrawals` is missing or above 0; and when run N itself did. The message
   names up to 20 run ids and the `lawc backfill` that collects the window again. The
   later-run check runs once before anything is written and again at the start of the
   re-parse's backfill, under the source's run lock, which the pipeline holds until the
   publish ends: no run can start in between, and a refusal there fails the new run
   (quarantined, nothing published). That recheck leaves out the re-parse's own run,
   which is running: it is the source's newest run, since every run row is written
   under that lock.
2. **Discovery from storage.** The run's HTTP transport is `StoredResponses`. A GET is
   answered with the body stored for that exact URL: `fetch_state(source, url)` names
   its `raw_snapshot`, and the blob store holds the bytes. Any other request, a URL
   without a stored body, or a blob missing from the store raises at once and fails the
   run; the transport has no network code. A stored body whose `raw_snapshot` was
   created, or whose URL was fetched, after run N finished is still used, and counted
   and named in `stats.reparse.discovery_newer_than_run` (`count` and up to 1,000
   URLs). Discovery runs through the normal fetcher, so the host allowlist applies, but
   on a virtual clock: there is no source to pace for, so a replay of hundreds of
   requests takes seconds. Real runs keep their pacing.
3. **Only run N's parse failures.** The source's collector is wrapped
   (`StoredDocuments`), and its backfill skips withdrawals and yields only run N's
   `parse`, `invalid_document` and `unknown_mark` failures, and the stored files that a reader took for a
   web page, so a new format is read once the reader knows it (`stats.reparse.selection`):
   - `recorded`: when `stats.failed_snapshots` names every one (one entry per parse
     failure, under the 10,000 cap), exactly those expressions; the rest count as
     `skipped_not_failed`.
   - `key`: otherwise (a run from before W38, or past the cap): every expression
     `failed_documents` names as a parse failure, and by elimination every other
     discovered reference except those run N staged (`skipped_staged_by_run`, read from
     its `staged_item` rows while the retention job keeps them), those run N had
     (`skipped_published_by_run`: published by run N, `expression.run_id` = N, or with a
     file first stored within run N, `started_at` to `finished_at` inclusive) and those
     its `failed_documents` names at another stage (`skipped_other_failures`). The
     second rule keeps the selection when the retention has deleted run N's rows: a
     failure writes no expression and its file is referenced by none, so it is never
     skipped by it. Without it, a reference whose rows are gone was paired by key, and
     another file with its key stored during run N counted as a new version.
   - Refused by elimination: a run that did not publish (blocked, never judged, or a
     quarantined run whose rows were deleted by hand) once it holds fewer staged
     documents than it parsed. Its good documents were never published, so nothing
     else tells them from its failures. Collect its window again instead.

   Known limits of `key` mode, which a run with a complete `failed_snapshots` does not
   have:
   - `failed_documents` names only run N's first 50 failures. A fetch failure past
     those cannot be told from a parse failure, so it is re-parsed and comes out
     `snapshot_missing` (run N stored no file for it).
   - A new version is recognised only by a file stored during run N. A new version
     whose bytes were first stored before run N (a hand run's, say) counts as
     `already_published`.
   - Once run N's rows are gone, a reference run N staged with bytes first stored
     before it, whose expression a later run has re-tagged, passes neither signal and
     goes through the published check. If exactly one unreferenced file stored during
     run N shares its key, that file is taken as a new version, and if it parses, its
     text is published over the right one. On run 7 (2026-12-21, read-only, from
     sha256-checked copies): 946 such references, still tagged run 7, and none shares a
     key with any of the 464 unreferenced ZIPs stored up to its finish.

   An expression the source already has (the `expression` table, tombstoned rows
   included) is taken only as a **new version** (`new_versions`): when the file run N
   recorded for it, or else the one its key pairs with, stored during run N, is not the
   published file and is newer than every published file of the expression (a file an
   in-place update has since replaced is no new version). Otherwise it counts as
   `already_published`.

   **Nothing recorded is dropped.** Each expression run N recorded a raw file for (a
   complete `failed_snapshots`, or the parse failures `failed_documents` names) must be
   rediscovered and taken, or found published. Once discovery ends, every other one is a
   `not_rediscovered` failure: its stored discovery response changed since run N, or
   today's collector leaves it out. It is counted in `failures`, named in
   `failed_documents` (with the work id and URL run N named, else the expression id and
   no URL) and in `stats.reparse.not_rediscovered` (`count` and up to 1,000
   `expressions`). Health counts it as a fetch failure, so the run is not publishable.

   Each yielded document is paired with a stored file:
   - by the hash run N recorded for that expression (`stats.failed_snapshots`, then
     `stats.failed_documents`);
   - else by the collector's pairing key, when it has one (`PairsStoredSnapshots`, a
     `typing.Protocol`; [eu_cellar §4.2](sources/eu-cellar.md#42-re-parsing-failures-from-storage-w38)):
     among the stored files of its media type stored no later than run N's finish
     (earlier files count too: a hand run's). Left out are files a published
     expression refers to and files staged by a run that is publishable, still
     running, or succeeded and waits for its verdict (publish pending). A held or
     quarantined run's files stay in, so a re-parse that was held can be retried and
     still pairs them. The files are read once, before the first
     document; a storage error other than a missing file fails the run.

   No file is a `snapshot_missing` failure; two or more, or a reference that names
   several acts (eu_cellar: several OJ references or collections, compared with the
   series filled in, so `2026/1695` in OJ-L and `L/2026/1695` are one),
   `snapshot_ambiguous`.
   Both are counted in `failures`, named in `failed_documents` and in
   `stats.reparse.unpaired` (up to 1,000), never skipped, and health counts them as
   fetch failures. A source without a pairing key re-parses only what run N recorded by
   hash: the first 50 failures before W38, up to 10,000 since. `parse` is the
   collector's own.

   A document paired by hash is read from the blob store directly, unless its collector
   has its own `fetch` and no pairing key: such a `fetch` may read more than the
   document's URL (nl_op downloads the publication's `metadata/metadata.xml` and passes
   it to `parse` in `hints["metadata"]`, which `parse` requires). The re-parse then calls
   that `fetch` through `StoredResponses`, with the document's URL **pinned** to the file
   run N recorded; every other URL it asks for is a **companion**, answered from
   `fetch_state` like discovery, counted in `companion_served`, and named in
   `companion_newer_than_run` (`count` and up to 1,000 URLs) when stored after run N.
   A fetch that does not read the recorded file is a `snapshot_missing` failure. The
   fetch stamps "now"; the re-parse sets `retrieved_at` back to the file's
   `raw_snapshot.created_at`. Before W41 such a failure was rebuilt from its discovered
   reference alone, so every nl_op failure failed at parse again. The toy source and
   eu_cellar (`PairsStoredSnapshots`) keep the direct read.

   **Integrity, as a fresh fetch.** A file read directly is checked with the fetch
   layer's own `verify_body` against the digests its reference declares (after
   `stored_snapshot_ref`, for a paired one): a declared hash that differs while the size
   matches, or no size is declared, fails as `hash_mismatch`, as the fetch would; a hash
   and size that both differ give `unverified`, counted in `stats.unverified` and by the
   unverified rule; a match gives `verified`. `source_last_modified` is the
   `Last-Modified` header `fetch_state` stored with that file for its URL, as the fetch
   layer takes it from the response; none once the URL names another file. A pinned
   fetch runs through the fetcher, which verifies it itself, and `StoredResponses`
   answers the pinned URL and every companion with that stored header. Before W41 a
   directly read failure came back `none` whatever its declaration, so a stale one
   escaped the unverified hold. eu_cellar declares no digests, so its failures stay
   `none`, as its fetch leaves them; nl_bwb declares SHA-512 and size.
4. **Nothing about the source changes.** The run writes no `fetch_state` row
   (`RunEnvironment.fetch_state_store`), stores no blob and no `raw_snapshot` row (a
   read-only blob store), and counts its fetches in a private metrics registry
   (`RunEnvironment.fetch_metrics`) that no `/metrics` endpoint shows: `lawc_fetch_*`
   never reads a re-parse as requests to the source. Collector-level counters that
   discovery moves (such as `lawc_collector_skipped_items_total`) count again.
5. **Stats.** `stats.reparse_of` is N; `stats.reparse` holds `selection`,
   `by_recorded_hash`, `by_key`, `missing`, `ambiguous`, `unpaired`, `new_versions`,
   `already_published`, `skipped_not_failed`, `skipped_staged_by_run`,
   `skipped_published_by_run`, `skipped_other_failures`, `withdrawals_skipped`,
   `not_rediscovered`, `candidates`
   and `keyless_candidates` (the stored files read for a key, null when none was
   needed), `discovery_served` and
   `discovery_newer_than_run`; `companion_served` and `companion_newer_than_run` once a
   companion URL was read; and with `--all` the keys of section 6.2. The command prints
   the run's outcome as `lawc backfill` does, with `reparse_of` and `reparse` added.

It takes the source's run lock as any run does, until its publish ends: while another
run of the source goes, it fails at once with `SourceBusyError` (exit `3`).

### 6.2 Re-reading a whole quarantined run (`lawc reparse --all`)

`lawc reparse <key> --run N --all` (`reparse_run(..., all_documents=True)`) re-reads
**every** document of a quarantined backfill from storage into a new `backfill` run,
not only its parse failures, with no request to the source. It is for a backfill whose
good documents never published because the run as a whole was quarantined (too many
parse failures, or schema drift), once the parser or `source.toml` is fixed. The new
run is staged, judged by the usual rules and published only if publishable; run N
itself is not touched and stays quarantined (`lawc release` still refuses it).

- **Staged documents, from their rows.** Run N's `staged_item` document rows are read
  by keyset on `(run_id, id)`, 500 a query, only the columns needed: the reference, the
  raw file's hash, and the staged document's `retrieved_at`, `source_url` and integrity
  record. Each is re-parsed from `blob(raw_sha256)` with its **staged** reference, as run
  N's fetch left it (nl_op's `hints["metadata"]` included): the exact bytes and hints run
  N parsed. This path needs no discovery and no `fetch_state`, so a later run that
  fetched the same URLs again changes nothing. Memory stays bounded by a batch (measured
  below). A file missing from storage is a `snapshot_missing` failure,
  counted in `staged_missing`.
- **Parse failures, by the replay.** When run N has parse failures, the replay of
  section 6.1 follows (selection by `failed_snapshots`, the pinned fetch for companion
  URLs), leaving out any expression already read from staging
  (`failures_already_staged`): such a failure is never `not_rediscovered`, even when the
  replay no longer lists it. A run with no parse failure does **no replay** at all.
- **Run N's other failures are carried.** A document run N could not fetch, or that
  failed an integrity check (`fetch`, `hash_mismatch`, `host_not_allowed`: every stage
  of `stats.failures` other than `parse`, `invalid_document`, `unknown_mark` and a stored `web_page`), has nothing staged to
  re-read. Each one comes back as a reference whose fetch fails at its original stage,
  so the new run counts it in `failures`, names it in `failed_documents` (with the work
  and expression ids, URL and reason run N named, for its first 50; a placeholder id
  `run-N-<stage>-<n>` after that) and in `stats.reparse.carried_failures`. Each failure
  stays one: two failures of one expression at different URLs come back as two, and a
  named failure that `failed_documents` cannot tell from an earlier one (it records no
  language) takes a placeholder id rather than being dropped. The health rules then judge the
  same fetch and integrity rates over the same denominator as run N and as a fresh
  backfill of the window (documents fetched plus fetch failures,
  [health §3](health.md#3-checks-and-the-order-of-the-rules)): a run quarantined for too
  many fetch failures stays quarantined, and a window with documents missing never
  publishes as if it were whole. Only `fetch_outcomes` is not carried, which the
  verdict does not read (it only marks a fetch-failure finding as transient for
  triage).
- **`retrieved_at` is never "now".** A staged document keeps the staged document's
  `expression.retrieved_at` (run N's fetch); a failure takes its file's
  `raw_snapshot.created_at`. Publish checks a copy's age before its content: a copy
  retrieved before the published one (any version a later run published) is `stale`
  and skipped, never overwritten, even when its bytes are the same. Only a copy at least
  as recent as the published one is compared, and then the same bytes come out
  `unchanged`: a second `--all` of the same run, after the first published, changes
  nothing and writes no change event ([pipeline §1](pipeline.md#1-stage-judge-publish)).
  A failure taken as a new version through the pinned fetch is `stale` in the same way
  when a later run published a newer copy.
- **Integrity kept.** The staged integrity record (`expression.metadata["integrity"]`)
  is turned back into the snapshot's integrity, so the run writes the same record again:
  a source that declares digests (nl_bwb) keeps it and registers no
  `metadata_updates`. An `unverified` document counts in `stats.unverified` again, as in
  run N.
- **A run that staged a withdrawal is refused.** A document added and then withdrawn
  within the window would be re-staged without its withdrawal, and its withdrawn text
  published; re-staging the withdrawal instead would stamp it with today's time, which
  could tombstone a work the source has served again since. Collect such a window again.
- **Withdrawals** refuse as in section 6.1, step 1: a later run that is still running,
  has no `withdrawn` count, or withdrew works without being published with every
  withdrawal tombstoned. Run N, quarantined, applied none of its withdrawals, so any
  `stats.withdrawn` above 0 refuses it too, even after the retention deleted its rows.
- **Rows deleted during the re-parse fail it.** The backfill counts the staged rows it
  read against run N's `parsed_count` from the check; fewer (a hand delete while the
  re-parse ran) fails the run, which is quarantined and publishes nothing.
- **A run the source refused is refused**, whatever its stored verdict: any
  `stats.fetch_outcomes.blocked` means the collection is incomplete. Its window is collected
  again once the owner has opened the portal, never by working around the block.

**Refusals** for `--all` (exit `2`, nothing written), besides those of section 6.1 (an
unknown run, another source's, unfinished, not succeeded, no window, a re-parse):

| Run N | Refused because | The message points to |
| --- | --- | --- |
| `publishable` | its good documents are published already | `lawc reparse <key> --run N` without `--all` |
| `held` | it waits for review | `lawc release N`, then a re-parse without `--all` |
| `blocked` | the source refused it: its collection is incomplete | once `lawc rates` shows the portal open: `lawc backfill <key> --from ... --to ...` |
| no verdict | its publish has not run, or died | `lawc publish N` |
| parse failures not all in `failed_snapshots` | `--all` needs each failure named | a re-parse without `--all`, or collecting the window again |
| staged document rows other than `parsed_count` | the retention or a hand delete removed rows | collecting the window again |
| a staged withdrawal | re-staging the documents without it could publish withdrawn text | `lawc backfill <key> --from ... --to ...` |
| a later run still running, or with no `withdrawn` count (both modes) | it may yet withdraw, or its withdrawals are unknown | waiting for it to finish, or collecting the window again |
| a later run with `withdrawn` above 0, unless `publishable` with `unknown_withdrawals` 0 (both modes) | a withdrawal of a never-published work writes no tombstone | collecting the window again |
| run N's own `withdrawn` above 0, or missing (both modes; for `--all`, any) | a re-parse re-stages no withdrawal | collecting the window again |
| any `fetch_outcomes.blocked`, whatever the verdict | the source refused requests: the collection is incomplete | `lawc rates`: only the owner opens the portal. Then collecting the window again |

**A limit: release and republish.** The withdrawal check runs when the re-parse starts
and again under the lock, not later. A re-parse run that ends `held` (the unverified or
hold rule) is published by `lawc release`, or by the dead-publish republish, and neither
repeats the check: check the later runs by hand before releasing one
([operations §2](operations.md#2-deploying-and-upgrading), "Before `lawc release` of a
re-parse run"). The check inside `release_run` and `republish_run` is a follow-up.

**Stats.** `stats.reparse.selection` is `all`. Besides section 6.1's keys (which count
the failures' replay), `stats.reparse` holds:

| Key | Value |
| --- | --- |
| `from_staged` | documents read from run N's staged rows |
| `staged_missing` | staged documents whose raw file is gone from storage (`snapshot_missing` failures) |
| `carried_failures` | run N's failures at every stage other than parsing, carried: `count`, `stages` (by stage) and up to 1,000 `documents` (work ids, or placeholders past run N's first 50 named) |
| `failures_already_staged` | recorded failures whose expression was already read from staging, whether the replay listed them or not (never `not_rediscovered`) |
| `companion_served`, `companion_newer_than_run` | companion URLs the failures' fetch read, and those stored after run N (`count`, up to 1,000 `urls`), apart from `discovery_newer_than_run` |

**Measured** (2026-12-22, local stack: Postgres and Garage in Docker on an Apple-silicon
laptop): `--all` of a 3,000-document toy backfill (about 5 KB of text a document, 2,990
staged and 10 parse failures) took 73 s with a peak RSS of 122 MB, 14 MB above the
process after its imports; a second `--all` of the same run, with everything published
already, took 34 s and peaked at 118 MB. Most of the time is staging and publishing the
new run. Memory does not grow with the run: rows are read 500 at a time.

### 6.3 Running a dead backfill again with its files (`--reuse-run`)

`lawc backfill <key> --route R --from D --to D --reuse-run N`
(`lawc.runs.reuse.rerun_reusing`) is for a backfill that did not finish: its process was
killed, it was cancelled, or it failed after days of collecting. It is an ordinary backfill: a new run, live discovery, fresh
metadata, the source's own completeness checks, the usual health rules and publish. Only
`fetch` differs. A document's file comes from the blob store, with no request, when all of
this holds:

- run N staged the same expression;
- both references have a `source_modified`, and it is the same;
- URL, language and `accept` are the same. A staged reference holds the format fetched, so
  a document run N got in a fallback format is asked for again in the first one;
- the file is there, matches its SHA-256, and matches any hash the source now declares.

Everything else is fetched. **A reused file is always parsed again**, with today's parser and
the new reference. The staged document is read only for when and where its file was fetched,
so `retrieved_at` keeps that time and publish's `stale` rule still works.

`stats.reuse` holds `of_run`, `staged` (documents run N staged), `reused`, and `fetched`: the
documents asked of the source, by reason (`not_staged`, `changed`, `undated`, `other_format`,
`missing`, `damaged`, `storage_error`, `hash_mismatch`). Reused files count in the run's `fetched` total, and
`fetch_outcomes` counts requests only.

**Refusals**, with exit `2` and nothing written:

- an unknown run, or another source's;
- a run still going: its status is `running` and the source's lock is held;
- a run that finished: it has a verdict, or waits for it (`lawc publish N`). A `failed` run
  is judged at once, `quarantined` or `blocked`, but it did not finish, so it can be reused
  (W54);
- a run without staged documents, or collected through another route;
- a source whose `fetch` reads companion files (nl_op);
- no `--route`, or `--defer`.

**When the rerun does not finish either**, reuse the rerun: it staged again what it took
from run N, and what it fetched itself. If it stopped before it had read all of run N's
documents, run N may still hold more. Reuse the one with the most staged documents; the
other's are not read.

**Run N's rows.** Those of a failed run stay if its verdict is `quarantined`. If it is
`blocked` (the source refused a request), they stay while the portal is closed and for 3 days after
the owner opened it ([operations §2.1](operations.md#21-a-portals-request-rate)). The
rerun closes a killed run as abandoned, as any run of the source would, which starts the same
staging retention. The hourly retention job skips every source whose lock is held, and the rerun
holds it until its publish ends.

**Measured** (2026-12-26, the image in a 1 GiB container, Postgres 17 in another, on an
Apple-silicon laptop): 100,028 eu_cellar documents, 95,174 of them reused, made by copying
4,028 real files under new ids. The peak RSS was 669 MB, reached on the largest files (24
were accepted, from downloads of 34 to 118 MB); before those it was 258 MB. Reading and
parsing took 15 minutes and the publish 28. The database grew by 5.3 GB: 1.8 GB staged and
3.5 GB published. The largest page we hold (130 MB) is over the reader's limit: it was
fetched, stored and refused at a peak of 421 MB.

### 6.4 Correcting published documents (`lawc reparse --expressions`)

A parser fix changes nothing that is already published: a run reads a document again only
when the source changes it. `lawc reparse <key> --expressions FILE`
(`lawc.runs.correct.correct_expressions`) reads the named documents again with today's parser,
from the raw files they were published from, with no request to the source. The file holds one
`expression.native_id` a line; `-` reads standard input.

It is a new `backfill` run through the pipeline, staged and judged as any run, and **always
held**, whatever its share: nothing changes until a person runs `lawc release`. The hold is in
the pipeline's own rule, so a publish that the worker takes up after a crash is held too.

- **Checked first.** Each document must be published, in one work and not withdrawn, and have
  stored metadata of its time (below). Otherwise the command exits `2`, names the documents and
  writes nothing.
- **Only the text changes.** The provisions come from the parser, each with its kind, extent, date and
  state, and with the list of those that a
  later act deleted (`deleted` in the expression's metadata, `eu_cellar`). Every other field of the
  document and its work keeps its published value, and no alias is added. Where the parser reads
  such a field differently, the difference is counted and named (`kept`, `kept_in`): a title
  that a parser fix would change needs another way. Aliases are not compared.
- **A version with a number of ours**, `<id>~2` ([pipeline §3](pipeline.md#3-publishing-a-staged-document)): name it as it
  is published. Its collector and its stored metadata know it under the source's own id. Its dates are ours, so they are
  kept and are not counted as a difference. The second reading writes its row under the source's id too, and publishing
  puts the published one in it.
- **No `state_changed`.** A correction keeps the state of the version.
- **The amendments that are not in the text yet** are written too: when the stored list is of this file and no later
  run wrote it, or when the law has no list and the file is the newest of its published versions in that language. So
  this command mends the lists that a reader read wrong, and gives a source its lists when its reader has learned to
  read them: [for all laws of a source](operations.md#2-deploying-and-upgrading), name the newest file of each.
- **The metadata.** The parser needs the source's metadata of the work, and the published rows
  hold only a part of it. The source's last answer to each question is stored, so each document
  is read with the newest answer that was stored before the run that published it had finished.
  That can be an older one than it was published with, when a later run asked the same question
  again. So no field is taken from it, and `kept` then also counts what differs between the
  two answers.
- **A newer copy is left alone** (`stale`): one retrieved later, or written by a later run. And
  `lawc release` refuses a correction when a newer one of the source is published, because its
  text could be older. So release corrections in the order they ran.
- **A document that cannot be read** is a counted and named failure, and its published text
  stays: the parser refuses it (`parse`), its raw file is gone (`snapshot_missing`), or its
  metadata no longer puts it in scope, or puts it in another work (`not_rediscovered`). The
  health rules count them: the run is quarantined above 5% of `parse`, and above 20% of the
  other two.

A corrected document gets events with `correction: true` and carries the correction's `run_id`,
so `lawc compare` calls it `not listed` when it leaves the list, not `gone`: compare before
correcting. A document that reads the same gets no event. It keeps its `run_id`, unless the reader now
records more about it, as the list of deleted provisions of a consolidated Formex text.

The hold's reason says how many documents could not be read and how many read differently in
another field. `stats.corrects` holds `documents`, `answers` (the stored answers read),
`missing` (raw files), `not_described`, `kept_documents` and `kept` (documents by field). At most
10,000 documents are named in each of `unread` and `kept_in` (with the fields of each); the
command's output leaves the names out. A document that the parser read and the database refused
is not in `unread` but in `stats.failed_snapshots`, by id. `stats.window` is null. A correction cannot itself be re-parsed: name the
documents again.

**Collectors.** It needs `DescribesFromStorage` (`collectors/base.py`): `described_works` says
which works a stored answer describes, and `described_documents` makes their references from
it. Only eu_cellar has it ([eu_cellar §4.5](sources/eu-cellar.md#45-correcting-published-documents-w59)).

### 6.5 The look-back

A source can describe a work incompletely, or fail to send its file, and never announce that it is
complete. After `overlap_hours` no run would ask again. With `look_back_days` set, each run except a
backfill reads the works changed in those days again after its normal documents, and collects every
document that **has no row** (`lawc.runs.look_back`). It withdraws nothing.

It also collects a published document whose **text stayed because the new file was a second choice**
(`stats.publish.kept_texts` of a run in that time, [pipeline §3](pipeline.md#3-publishing-a-staged-document)),
once the source lists a better file. When that is read, the row has a later `retrieved_at` than the run
that kept the text, and the look-back leaves the document alone again.

**It leaves out:**

- Any other document with a row, also a withdrawn one, and every document of a withdrawn work.
- What this run tried already.
- A document that a run of the last `look_back_days` + 2 days **refused**, whatever the run's kind or
  verdict, as long as the source describes it the same way: the same format and the same metadata
  (`failed_expressions`). An incomplete description can cause a refusal, and the complete one is then
  tried. So is one with an unknown mark, once the list of marks is mended (section 5.1). After a fix of the reader, collect the work by hand (`lawc backfill --works`): `lawc reparse`
  does not take a daily run.
- A document of a work that is published **under another id**. The source moved it, and collecting it
  would open a second work beside the published one. It is counted and named (`other_work`).
- A document that would keep the whole run back: a required field blank over the health limit
  (`blank_field`), or a schema version that `source.toml` does not name (`schema_drift`, before the file
  is read). It counts as a refusal. For such a version the run logs a warning and names it in
  `look_back.schema_drift`.

**The order:** the oldest changes first. A document whose download failed in an earlier run comes after
all others, the one tried longest ago first.

**It ends early** at the first of these, and the rest waits for the next run:

- **1,000 documents**, about an hour at the EU's pace;
- **90 minutes**, checked before each download, and before each list of a source with several;
- **a host that stays silent** ([fetch layer §3.5](fetch-layer.md#35-a-host-that-stays-silent)), counted on from the
  normal documents. It ends the look-back only: the run asks nothing more, and publishes the day;
- **10 failed downloads in a row**, an outage: each can take many seconds of retries, and the day's
  documents wait for the look-back. An answer that the file does not exist (404, 406 or 410) neither
  counts nor starts the count again.

**The verdict** is about the normal documents. The look-back's volume, failures, request outcomes, blank
fields and schema versions stay apart, so it can neither hide a quiet feed nor keep back a good day. Only
the share of changed works counts, because its documents are published with the rest.

**When it fails**, or the source asks for a long pause, the run goes on with what it has, says why in
`look_back.error` and logs a warning. A source with several lists reads what the others name when one
fails. The error names that list first, however the look-back or the run ends, and `works_waiting` counts what
the lists had named by then (`Listed`). A document whose data the database refuses fails alone. Four things end the run as they always do: a refusal or bot check
(nothing is published), a lost lock, an absent database and a stop by hand. It does not start when the
normal part broke off.

**After a held run** the next run finds the same documents again, because they have no row yet. If both
are released, the second changes nothing: a document with the same text is not published twice.

`stats.look_back`:

| Key | Value |
| --- | --- |
| `since`, `works`, `skipped` | the first day, the works read, and those without a document per reason |
| `found` | documents without a row, and `texts_again`: those tried, `refused_before`, `other_work` and `documents_waiting` |
| `texts_again` | of these, the published documents whose text had stayed |
| `collected`, `failed`, `failures` | what was tried, and the failures by stage |
| `refused_before` | left out, because a run refused it as it is described now |
| `other_work`, `other_work_documents` | left out, because its work is published under another id; the first 50 by name |
| `documents_waiting`, `works_waiting` | for the next run: documents found and not tried, and works not read |
| `fetch_outcomes` | its requests by outcome. A refusal (`blocked`) counts for the run too |
| `failed_documents`, `failed_snapshots`, `failed_expressions`, `failed_versions` | as for the run itself |
| `schema_drift` | only when it left out files for it: the undeclared versions, counted |
| `error` | only when it ended early or could not read a list: why. Also there when it ended the run |

### 6.6 Keeping daily copies without publishing (`collect_only`)

Some portals serve only today's text, or refuse a question about an earlier day. What changes between two copies is
then lost for good. With `collect_only = true` in `source.toml`, a source is collected every day before its reader
exists: each answer is kept, and nothing is published (`lawc.runs.collect_only.collect`).

**What a run does.** It discovers and fetches as any run, with the same pace, conditional requests and locks. It never
calls `parse`, a second reader or the look-back. It stages nothing, gets no verdict, and never opens an incident. Its
row has `stats.copies`, from its first moment on, so a run that was killed says too what it is. `run_pipeline` refuses
such a source, and a backfill is refused: its days could not be told from a daily copy later.

**The rows.** Each request writes one row of `fetch_copy` ([data model §7](data-model.md#7-tables)): discovery's as well
as a document's, an answer that did not change, and one without a file (404, 410). The same request twice in one run
leaves the later answer, but a failed try never replaces an answer. The row is written in the transaction that writes
the `raw_snapshot` row. Runs that publish write none.

**Which request a row is of.** Its key is the address in the form in which it is sent, so a space, an `é`, a capital in
the host or `:443` makes no other request; for a POST also its body. A request that asks for another form of a document
than the host's own settings do, with `Accept` or `Accept-Language`, has that in its key too: two languages at one address
are two rows, and a document that is listed in two formats is fetched in both. Such a request is never conditional,
because the validators are kept per address. So give a host the `accept` that most of its requests need. `final_url` says
where a redirect ended.

**A complete copy** is a run that

- reached its end (`succeeded`), through the primary route;
- has an answer to each request. An answer is the file, "not changed", or a statement that there is no file: a 404,
  410, 406 or 204. A network error, a 5xx, 401, 402, 403 or 429, a bot check and a web page in place of a document are
  none, whatever the status of the bot check;
- has no gap that the collector itself found (`BaseCollector.gaps`), such as a list that names far fewer documents than
  it should. Each request can have its answer all the same;
- has a list that does not stand still, for a collector that asks only what its list names as changed. It sets
  `BaseCollector.knows_until` to the newest change in the list. More than 7 days before `began` is a reason against the copy
  (`lawc.runs.copies.STANDS_STILL`). Not sooner: on a weekend or a holiday nothing may change;
- has no failed document: a declared hash that does not fit, a host without a policy, or a 204 in place of a
  document, also counts as failed. One that answered 404, 406 or 410 is `without_file`, not failed;
- did not start later than it was due (`--since`).

Only what the [fetch layer](fetch-layer.md) recognises counts as a bot check or a web page. A page that a reader would refuse is kept as
an answer, because nothing reads it yet.

A 404 does not make a copy incomplete, because the portal has answered: asking again gives the same, and one removed
document would keep every later copy incomplete. `stats.copies` holds `complete`, `why` (the reasons against it),
`requests`, `failed` (those without an answer), `without_file`, `new_files` and `new_bytes` (files that we did not have yet), `taken_over`,
`goes_on_from` and `began`. `knows_until` is there when the collector sets it, and `document_types` and `files_of` when the source has them:
the names, in the order in which the copy asked for them.

**The start of the next run** is `began` of the last complete copy, less `overlap_hours`. `began` is when the first run
of that copy started, so a copy made in several runs leaves no gap. A source that published before it was switched to
this mode starts from its last published run when that is later. Before the first complete copy, every run starts from
the `since` of the first one, or `initial_lookback_days` ago when that is earlier. So a first run with a later `--since`
is not complete, and the next one starts as if it had not been there. A run that is not complete never moves the start.

**What the copies have.** `SourceHttp.last_answers()` gives a collector, for each address, when the complete copies before this one
last got a file for it. With that it can ask for a document that it never got, or that the list names as newer, however late the list
names it. `overlap_hours` is then only a second net. The answers of a copy that is not complete do
not count. It takes about 2 seconds for a year of copies of 118,000 documents. A source that publishes gets nothing there.

**What had no good answer.** An answer can be no use and no fault of the run: a 404 for a document that the list names, or a redirect with a
200. The collector puts such a document in `BaseCollector.ask_again`, with what it needs to ask for it. A complete copy keeps that in its
`ask_again`, and the next one gets it from `SourceHttp.to_ask_again()`. Only for a few: many are a gap.

**What is asked by the day** goes by `SourceHttp.copy_began`, when the copy began. A later reading gets the same there. An answer's own
`fetched_at` is then the time of the reading, so a request that went by that would differ.

**Again on the same day.** When a run of the worker's gives no complete copy, the same run is queued again after 5, 10
and 20 minutes, within the limits of any other run (`LAWC_HEALER_RETRY_*`), and only while that is still the same day.
That holds too when the portal stayed silent ([fetch layer §3.5](fetch-layer.md#35-a-host-that-stays-silent)): the next
run goes on from what that one has. The limit counts the tries of the last 6 hours, so tries of more than about 80 minutes
are made again until midnight. Not after a refusal (the portal is closed then; only the owner opens it), and not
after `lawc runs cancel`. Nor is a queued run with another route or a later `--since` than was due: it can never be
complete.

**Taking turns.** The worker makes one run at a time, and a slow portal can need a whole day for a copy. So in the worker a
copy gives way after 90 minutes (`lawc.runs.collect_only.TURN`), between two documents:

- The run ends as `cancelled`, with the reason "it gave up its place to the other runs" in `stats.copies.why`. The same run is
  queued again at once, behind the runs that wait, and goes on from it. With nothing in the queue it goes on within seconds.
- All turns make one copy. Its `began` stays that of the first one, so what is asked by the day does not change on the way.
- The 90 minutes count from the first document that the portal is asked for. So each turn gets at least one. A request that
  has begun is finished first, with every pause that the portal asks for.
- What an earlier turn asked is not asked again before the last turn has ended, also when it failed or the collector cannot use
  the answer. Else such documents at the start of a list would fill every turn. A failed one counts against the copy, and the
  copy's next try asks it.
- Giving way is no failed try, and raises no alert. The daily email says nothing of it, unless the copy is not done when its day ends.
- No turn begins on a later day of the source than the one before it. One that is under way at midnight still uses its 90 minutes, so a
  copy that is nearly done is not lost. The queue takes one waiting run of a source, so a turn that waits past the time of the next daily
  run keeps that one out. Then it makes the copy of the new day in its place.
- A turn does nothing when another run has completed the copy meanwhile, or when its source was switched off. One that a person
  queued goes on with a source that is off.

A run that a person queues while a turn is under way takes the place of the next turn. When it has another route or a later `--since`, the
day's copy does not go on after it. The daily email then says so, with the command, and the alert no longer waits.

A copy by hand (`lawc run`) keeps its place, as it has a process of its own. So does a queued run with a later `--since` than was
due: nothing goes on from it. A source that publishes never gives way.

**Going on.** A run goes on from the one before, and asks nothing again that one has, when that run is not complete and

- its last answer is of today; or
- the source has no complete copy yet, and that run was cut short. So a first copy of days survives a restart. A run that
  stopped because the portal stayed silent is not cut short in this sense: broken documents can end every run so, and the
  old answers of all others would then be kept for ever. Make a first copy
  beside the worker ([operations §2.4](operations.md#24-a-source-that-only-keeps-copies)): the worker makes one run at a time.

A run through another route, and one that a person gave a later `--since` than was due, is passed over, and the one before
it counts. Whoever went on from a late one would leave out the same days.

When the run before went on past midnight, today's copy takes over what came since, and its `began` is that midnight. So what is asked by the
day is that of today.

It asks the lists again, from the same `since`, and takes a document's answers from the earlier rows. Those rows stay
where they are: `goes_on_from` names their runs, the newest first, and `lawc.runs.copies.answers_of` gives the whole
copy. Each answer has to be of the day on which the new run started. So after a run over midnight, what came before
midnight is asked again: an answer of yesterday is not today's. Only while the source has no complete copy does an answer
of any day count.

`lawc run <key> --reuse-run N` names a run to go on from, with the same rule for the day. One whose last answer is of an
earlier day is refused once the source has a complete copy.

**An answer that the collector cannot use** is asked for again too. `SourceHttp.post_json(..., usable=...)` says which: JSON
that was cut off, or a 404 that may be a fault of the portal. Without `usable`, every answer is taken over. `SourceHttp.get`
takes it too, and also asks it about the stored file behind a 304: one that is no good is downloaded again, in whole.

**What the documents hold.** A collector may set `counted`, any JSON. It goes in the run's `stats.counted` when the run ends, also
when it fails. `uk_govuk` counts there the documents and the files that it copies, and the files that it does not
([uk_govuk §5](sources/uk-govuk.md#5-files)).

**A damaged file** in the store (its bytes do not fit its hash) is asked for again without validators, and the good bytes
are written over it ([fetch layer §5](fetch-layer.md#5-raw-snapshot-store)). One that the store no longer has is asked
for again too.

**Which day.** A copy belongs to the day on which its run started, in the schedule's own `timezone`.

**Without a reader** a collector subclasses `CollectorWithoutReader` in place of `BaseCollector` and has no `parse`;
`schema_versions` may be empty. Loading such a class without `collect_only = true` is an error, so a source is never
switched to publishing without its reader.

**Clients do not see the source** (`Registry.public`): it is not in `GET /v1/sources`, in a filter, in a count or in the
guides, until its copies are read (`read_copies = true`, section 6.7). `lawc sources` and `lawc run` show it, with its
mode.

### 6.7 Reading the copies later (`lawc read-copies`)

`lawc read-copies <key> [--day D] [--skip-earlier] [--works ID ...]` (`lawc.runs.read_copies.read_copy`) reads one copy with the
source's reader, as a new `backfill` run through the pipeline: staged, judged and published as any run. It sends no
request. Discovery runs again from the `since` of the copy's run, and each request gets the answer of that day. When it
failed that day, it gets the one that a run before it in the same copy had, with the time of that one. A
document was seen when its answer came, so `retrieved_at`, `observed_at` and the time of a withdrawal are the copy's. A
change event's `recorded_at` stays the time of its publish, because clients read the change feed from there.

**It needs `read_copies = true`** beside `collect_only = true` in `source.toml`: the copies are being read and published.
So it also needs `first_batch`, and its reading is held at that limit as any run ([pipeline §2.2](pipeline.md#22-the-first-batch-of-a-new-source)).
Clients then see the source as any other, in each list, filter and guide, and the contract suite asks for its reader and
its fixtures. Its daily runs still only keep copies. Without the setting `read-copies` is refused, as it would publish
documents and events of a source that no client can find. The setting alone, or with a `CollectorWithoutReader`, is an
error at load.

**Which copies.** Each whose run reached its end, also one that is not complete: a document without an answer is then a
counted failure, and the health rules judge the run. That holds too for a run that a later one went on from: it can have
listed a document that the later one did not. It is read before that one. A run that was cut short is never read by
itself, only as part of the run that went on from it.

**Oldest first.** Without `--day` it takes the oldest copy that is not read yet. A copy counts as read once its
reading is published. A reading that was quarantined or cancelled leaves its copy to be read again, for example after the
reader was mended.

**A part of a copy, for the first batch.** `--works ID ...` reads only those documents, by their ids in the source. The
copy does not count as read, so it is read whole later. That is how a new source with more documents than its first batch
may have starts with its oldest copy, and loses nothing ([operations §2.5](operations.md#25-the-first-batch-of-a-new-source)).
The run's row names the documents (`stats.read_copies.works`), and `left` counts the copy itself too. A document that the
copy does not list ends the run as failed, with nothing published. While a reading of the whole copy is held, a part of
that same copy can still be read, and of no other. Closing the run of a part leaves the copy to be read. When the oldest
copy was given up, `--works` without `--day` is refused: a batch from a later one would put it out of reach.

**Giving a copy up.** `lawc runs close N`, with N the run that read it, leaves the copy out, and the next one is read. The
command lists such copies under `given_up`. `--day D` reads one all the same, as long as nothing newer is published.

Refused, with exit `2` and nothing written:

- a day with an earlier copy that is not read, unless `--skip-earlier` says to leave those out for ever;
- a day before one that is read or published already: its texts would come after newer ones;
- while an earlier reading is held or waits for its publish: `lawc release N`, `lawc publish N` or `lawc runs close N`;
- a source without a reader or without `read_copies = true`, and a day without a copy (the message names the days that
  there are).

**It works while the source still has `collect_only = true`, and that is the order to use:** ship the reader with
`read_copies = true`, read every copy, and only then take both lines away. The first daily run that publishes ends the
reading of older copies. It starts from the last complete copy that was read.

**What a collector must keep to** so that its copies can be read: its requests depend only on `since`, the route,
`[document_types]`, `last_answers()`, `to_ask_again()`, `copy_began` and earlier answers, never on the clock or on the time of an answer. The reading gives it the types that the copy asked for, in their
order, those of them whose files it asked for, and the answers from before that copy. It also takes all it needs from an answer's body and its final address, because
headers are not kept. A redirect is played again, so `final_url` and `source_url` are those of that day. Keep the host's
`accept` and its policy for each host as they were until the copies are read: a request is found by what it asked.

## 7. Scheduling, locking and the job queue

The worker (`lawc worker`) runs procrastinate on Postgres. `lawc.runs.jobs` defines
three tasks on the `runs` queue:

- `lawc.scheduled_run`, registered once per **enabled** source as a periodic job with
  the source's `cron` and `timezone` (`periodic_id` is the source key). procrastinate
  defers a missed occurrence up to 10 minutes late, and no later.
  **On a local stack (`LAWC_ENV=local`) no source is registered**, and the worker says so when it
  starts: the machine can share its internet address with the server, whose pace it does not know.
  `lawc run` by hand still works, and so does the housekeeping.
- `lawc.run_source`, for runs asked for by `lawc run --defer`, `lawc backfill
  --defer`, or the triage job (a retry on the run's route, or a fallback `route`),
  due after a delay (`defer_run(..., delay=)`).
- `lawc.publish_run`, queued by the housekeeping job below for a run whose publish
  died; it publishes that run again (`lawc.pipeline.service.republish_run`). It carries
  the source's `lock` `lawc.run:<key>`, so it never runs beside a run job of the
  source, and its own `queueing_lock` `lawc.publish:<run_id>`, so it never stops a
  scheduled run from being queued.

The first two run the source through `lawc.pipeline.run_pipeline`, or for a source that only keeps copies through
`lawc.runs.collect_only.collect` (section 6.6). The verdict provider is the
`verdicts` argument of `create_app`, by default W10's health evaluator
(`lawc.pipeline.default_verdict_provider()`).

**The triage hook (W12).** `run_worker` passes `create_app` a `healer` factory. The app
then gives the evaluator an `on_triage` hook that only queues `lawc.healer.triage` on
the `healer-triage` queue, with the decision. The hook runs inside the publish
transaction, and the job reads the run's stored verdict before it acts, so a publish
that rolls back or fails closed never moves an incident or queues a run. A fallback
runs on the collector's next route in `routes()` order that can discover
(`jobs.next_route`): a backfill-only route (`discover=False`) is skipped, since a fallback
reruns the run's day through `discover`; a route that discovers and also backfills
(eu_cellar's `sparql`) stays a fallback. A route whose `history_days` does not reach the
run's window is skipped, and after a repeated transient failure so is a route that
contacts the failing host ([health §6](health.md#6-triage)). Retries and
fallbacks are bounded per source and window, and a daily run that got too little is made once more
after three hours; heal jobs go to the `healer` queue, only
with `LAWC_HEALER_ENABLED=true`
([repair agent §9.1](repair-agent.md#91-how-the-worker-wires-it)). Before it acts, each
triage and heal job moves any incident whose repair session was lost (`investigating`
for longer than twice `LAWC_HEALER_SESSION_TIMEOUT_SECONDS`) to `unhealed`. Inline
`lawc run` has no hook: only runs the worker runs are triaged.

The same app also holds the webhook tasks, on two queues of their own: the dispatcher
`lawc.webhooks.dispatch` (a periodic job, every minute) on `webhook-dispatch`, and
`lawc.webhooks.deliver` (one attempt of one delivery; first attempts at priority 10,
retries at 0) on `webhooks`. `run_worker` passes `create_app` a `webhooks` factory and
runs six procrastinate workers in one process on that app (`queue_workers`):

| Queue | Jobs at a time | Holds |
| --- | --- | --- |
| `runs` | 1 | run jobs (up to an hour each) |
| `webhooks` | `LAWC_WEBHOOK_CONCURRENCY` (4) | webhook deliveries |
| `webhook-dispatch` | 1 | the webhook dispatcher |
| `healer-triage` | 1 | W12's triage jobs, the wait before a short run is made once more (`lawc.run_again`), and the worker's housekeeping (all short) |
| `healer` | 1 | heal sessions (up to 30 minutes each) |
| `digest` | 1 | [the daily email](daily-email.md#5-how-it-is-sent) and the look whether it was sent (both short) |

So a slow webhook receiver never holds up a run or the dispatcher, nor a long run the
webhooks ([webhooks §3](webhooks.md#3-from-a-published-event-to-a-delivery)), and
neither a run nor a heal session holds up triage. The dispatcher and triage do not share
the runs worker because that worker's one slot can be taken by a run for an hour.

**Housekeeping (W18).** `create_app` registers two periodic tasks on `healer-triage`,
when given `maintenance` (`run_worker` passes it). Not on `runs`: its one slot can hold
a run for an hour, and recovery must not wait behind the very run it is there to
recover. Both are short, so triage waits seconds behind them at most.

- `lawc.recover_stalled_jobs`, every five minutes and once at the worker's start. A job
  left `doing` by a worker that died (an OOM kill, the VM lost, Docker's kill past the
  stop grace period) keeps its procrastinate `lock`, so no other run of that source would
  start. A `doing` job whose worker has sent no heartbeat for
  `LAWC_WORKER_STALLED_AFTER_SECONDS` (300; procrastinate beats every 10 s), or whose
  worker row is gone, is retried once and failed the second time, which releases the
  lock. How long a job has run does not matter: a live worker's job is never touched.
  The retried run closes the dead run's `running` row as abandoned (section 6) and
  starts from the last published run; the publish is one transaction, so a run killed
  mid-publish published nothing, and a rerun of documents already published adds
  nothing. A killed worker's job is recovered within 5–10 minutes (300 s with no
  heartbeat, then the next 5-minute tick). The pass at start catches only a worker that
  went silent more than 300 s before, as after a restore from a backup: right after a
  deploy the old worker's last heartbeat is seconds old. (procrastinate deletes the row
  of a worker silent for 30 s when a new worker starts; its jobs then count as stalled
  at once, and the next tick, within 5 minutes, recovers them.)

  Then, in the same job (W26), the runs whose publish died: `succeeded`, verdict NULL,
  no run that only keeps copies, with staged items, finished within the staging retention (the retention job's own
  cutoff), no session holding the source's run lock (read from `pg_locks`, never
  taken), and no run job of the source `doing` with a heartbeat younger than
  `LAWC_WORKER_STALLED_AFTER_SECONDS`. Elapsed time plays no part, so a slow publish,
  which holds the run lock to its end, is never taken for a dead one. Each is logged,
  counted in `lawc_runs_dead_publishes_total{source}` and given a `lawc.publish_run`
  job; one already waiting for the run is left to it. The job takes the run lock (taken:
  it does nothing), counts the attempt in `run.stats["publish_recoveries"]` and
  publishes; after two attempts that died too it quarantines the run, which the "run
  quarantined" alert shows. A republish cancelled by a stopping worker takes its attempt
  back; one queued before the retention cutoff and run after it does nothing. A dead run job is recovered first, in the same pass, so its
  lock no longer hides the source. `lawc publish <run_id>` does the same by hand, with
  no cap ([pipeline §8](pipeline.md#8-held-and-quarantined-runs)). A run a person
  stopped on purpose while it published (`docker stop` on a backfill's one-off container) looks
  the same; one stopped while it collected closes itself as `cancelled`. So `lawc runs cancel <run_id>` (W34, `lawc.runs.cancel`) marks it `cancelled` under
  the source's run lock: the sweep, a publish job already queued for it and `lawc
  publish` all take only `succeeded` runs with no verdict, so none publishes it. It
  refuses while the lock is held, and a run that already has a verdict
  ([operations §2](operations.md#2-deploying-and-upgrading)).
- `lawc.prune_staged_items`, every hour at minute 17. It deletes the staged items of
  runs that finished more than `LAWC_WORKER_STAGED_ITEM_RETENTION_DAYS` (3) ago, a
  thousand per transaction and at most twenty transactions per job, then logs how many
  are left for the next job: a backfill's backlog is worked off over a few hours. It
  keeps those of a run still `running`, `held` (`lawc release` publishes them) or
  `quarantined` (they are reprocessed), and of each source's latest publishable run (the
  repair agent's evidence, [repair agent §9](repair-agent.md#9-incidents)). The run rows
  stay. It deletes nothing of a source whose run lock is held (W26: a run, or a
  republish streaming a run's rows), and its cutoff is the one the dead-publish sweep
  uses, so it never deletes from a run that may still be published
  ([pipeline §8](pipeline.md#8-held-and-quarantined-runs)).

Two locks keep runs of one source apart:

1. **The job lock.** Every run job of a source carries procrastinate's `lock` and
   `queueing_lock` `lawc.run:<key>`. A second worker does not start a run job while
   one is `doing`, and at most one more waits (`AlreadyEnqueued` otherwise).
2. **The run lock.** `run_source` holds a Postgres session advisory lock,
   `pg_try_advisory_lock(1818326883, source_id)`, on its own connection for the whole
   run; `run_pipeline` takes it first (`holding_source`) and keeps it until the run is
   published (W26), so the lock shows a publish in progress too. This also covers
   inline `lawc run` and any process the job lock cannot see. Postgres releases it when
   the connection ends, so a crashed worker never leaves a source locked. A job that
   finds the lock taken ends with `status: busy` and no run.

   **A run can outlive that connection (W61):** it waits up to 10 minutes for a Postgres that
   is away. So it checks the lock before each request, before it stores a document, and once more
   before it ends, and takes it again when it was lost. It stops as `failed`, with the reason in
   `error` and `stats.stopped`, when the lock is taken, or when its own row is no longer
   `running`: another run came meanwhile. The lock can also be held by the lost connection itself,
   which Postgres may keep for a while after a network fault. `--reuse-run` continues a backfill
   that stopped like this. Triage counts it as passing ([health §6](health.md#6-triage)).

The worker serves `/metrics` on `LAWC_METRICS_PORT` (9100). Started before the
migrations (a fresh `make up`), it waits, logging `run make migrate`, until
procrastinate's tables exist, then moves any incident whose repair session was lost with
the last worker (a deploy killed it mid-session) to `unhealed`, sets the incident
gauges from the `incident` table, restores each enabled source's last-good gauge and
the verdict of its latest judged run from the database
([health §7.1](health.md#71-the-health-evaluators-metrics)), and recovers stalled jobs. A step that fails logs a warning and the worker starts anyway.
While it runs, it reads those two gauges and each portal's state again every 30 seconds, so
they also show what another process did, such as `lawc release`. As often, it reads the figures of the
sources, the repair agent, Postgres and the job queue ([health §7](health.md#7-metrics)).
On SIGTERM or SIGINT all five of its workers take no new job and give the jobs in hand
`LAWC_WORKER_SHUTDOWN_GRACE_SECONDS` (30) to finish. Then procrastinate cancels the
rest: a run is closed `cancelled`, and its job queues the same run again as a new job
before it ends `aborted`, so the next worker reruns it at once and a deploy never counts
as a stall. A run already waiting covers it instead. An abort someone asked for is not
queued again, and neither is a run that a person cancelled (`lawc runs cancel`). The production Compose file gives the worker 60 seconds in all
([operations §2](operations.md#2-deploying-and-upgrading)). A queue's worker that
breaks, or stops when no stop was asked for, stops the others and the process, so
Docker restarts the worker instead of leaving that queue unserved.

**Upgrading procrastinate.** Migration 0002 applies procrastinate 3.12.0's
`schema.sql`, vendored next to it in `migrations/versions/`, so the schema is part of
the one linear Alembic chain (procrastinate's own Alembic branch is not used). The
installed version is pinned by a test against `QUEUE_SCHEMA_VERSION` in
`lawc/runs/queue_schema.py`. To upgrade: bump the dependency, add a migration that
runs procrastinate's `sql/migrations/*.sql` files between the two versions in order,
raise `QUEUE_SCHEMA_VERSION`, and run the up/down/up tests. The model-drift test and
`alembic revision --autogenerate` ignore tables named `procrastinate_*`
(`queue_schema.include_name`).

## 8. The `lawc` command

| Command | Does |
| --- | --- |
| `lawc api` | serves the HTTP API: the `/v1` endpoints, the reference at `/docs` and `/healthz`, and its `/metrics` on `LAWC_API_METRICS_PORT` (9102; [the API](api.md)) |
| `lawc worker` | runs scheduled and queued jobs until stopped |
| `lawc sources` | lists sources: key, enabled, cron, timezone, routes, and `only keeps copies` for one that publishes nothing |
| `lawc run <key> [--since T] [--route R] [--defer]` | runs a source now through the pipeline and prints the outcome, verdict and change summary as JSON; `--defer` queues it. For a source that only keeps copies: whether the copy is complete, and `--reuse-run N` goes on from run N (section 6.6) |
| `lawc read-copies <key> [--day D] [--skip-earlier]` | reads the oldest copy that is not read yet, or that of day D, and publishes it as any run, with no request to the source (section 6.7); exit `2` for a copy it refuses, `3` while the source is busy |
| `lawc backfill <key> --from D --to D [--route R] [--defer]` | collects a date window (inclusive); with `--reuse-run N`, runs dead backfill N again with the files it stored (section 6.3) |
| `lawc backfill <key> --route R --works ID [ID ...]` | collects only the named works, in place of a window ([eu_cellar §4.3](sources/eu-cellar.md#43-collecting-named-works-w51)); not with `--defer` or `--reuse-run`; exit `2` for a list it refuses |
| `lawc discover <key> --date D [--route R]` | runs discovery alone, from the start of day D (UTC) to now, through the real fetch layer with the source's host policies: prints each reference (kind, native id, version id) and the counts; downloads no document and writes nothing to the database or the blob store |
| `lawc count <key> [--route R ...] [--from D --to D]` | counts, read-only, the works the routes would read in a backfill (default: every route that can count, and today for both dates), through the real fetch layer: per route the works, estimated documents and days, and with more than one route the sum, the overlap (sum less the distinct count of their union) and the distinct total. Only a `CountsWorks` collector's countable routes can count; anything else is exit `2` ([eu_cellar §4.1](sources/eu-cellar.md#41-the-scoped-backfill-w32)) |
| `lawc compare <key> --route R [--record [--remove-dropped DOCUMENT ...] [--dry-run]]` | compares, per work and language, a route's list with the published documents: what is missing, what was refused before, what gives no document, and what is gone with the reason found; ends with the `lawc backfill --works` commands for what is missing. Collects nothing and writes no document, run or staged row; `--record` writes down in `missing_version` what is missing, and `--dry-run` with it only prints that; exit `1` when the result is incomplete, `2` for a source or route that cannot be compared, `3` while a run holds the source ([eu_cellar §4.4](sources/eu-cellar.md#44-comparing-a-list-with-what-is-published-w64)) |
| `lawc rates` | lists each portal's rate, the rate reached, its ceiling and its state; `lawc rates show <host>` gives its record per rate, its problems and its history; `lawc rates set <host> <rate>`, `close <host>`, `open <host> --rate N`, `resume <host>` (ends a pause) and `note <host>` change it while runs collect and ask `--by` and `--why`; exit `2` for a change the rules refuse ([operations §2.1](operations.md#21-a-portals-request-rate)) |
| `lawc release <run_id> [--reason TEXT]` | publishes a `held` run against the current state ([held runs](pipeline.md#8-held-and-quarantined-runs)), then heals the source's active incident as a publishable worker run does (left alone while a session is investigating it) and prints it as `incident` (key and state, or null); exit `1` if the run published but the heal failed |
| `lawc batch release <key> --run N --by WHO --why TEXT` | records that the owner has released the first batch of a new source, which run N published, and prints the record. Only the owner gives the word for it, after the checklist of [operations §2.5](operations.md#25-the-first-batch-of-a-new-source). Exit `2` when it refuses: nothing published, a run of another source or one that does not hold the batch, an earlier release, an empty name or reason, or a second reading with something open |
| `lawc publish <run_id>` | publishes a finished run that was never judged, because its publish died (the worker was killed mid-publish); the maintenance sweep does this on its own, at most twice ([held and quarantined runs](pipeline.md#8-held-and-quarantined-runs)); exit `3` while the source is busy |
| `lawc reparse <key> --run N [--all]` | re-parses backfill N's parse failures from the stored raw files, with no request to the source, as a new backfill run through the pipeline, and prints its outcome as `backfill` does (section 6.1); with `--all`, every document of quarantined backfill N, its staged documents from their rows (section 6.2); exit `2` for a run it refuses, `3` while the source is busy |
| `lawc reparse <key> --expressions FILE` | reads the published documents named in FILE again from storage, as a new run that is always held for `lawc release` (section 6.4); exit `2` for a list it refuses, `3` while the source is busy |
| `lawc check-texts <key> DOCUMENT ... \| --open \| --contradicts \| --other-number \| --not-checked \| --unknown` | compares published texts with their stored files a second time, with no request to the source, and writes down which differ; `--right --by WHO --why TEXT` settles one that is right, or that a person compared by hand because the comparison fails; `--unknown` compares nothing and lists the names in the files that the code does not know ([health §9](health.md#9-does-our-text-say-the-same-as-the-file)); prints a JSON line each; exit `1` when one is not right, `2` when nothing is open for `--right` |
| `lawc runs cancel <run_id> [--reason TEXT]` | marks a run stopped by hand `cancelled`, so the dead-publish sweep never publishes it (section 7); exit `1` while the source's run lock is held (nothing changes), `2` for an unknown run or one that already has a verdict; a run already cancelled is left as it is |
| `lawc runs close <run_id> --reason TEXT` | says that nobody needs the work of a run that was not published, so [the daily email](daily-email.md#4-what-counts-and-when-it-is-resolved) leaves it out; writes `stats.closed` and changes nothing else ([operations §2](operations.md#2-deploying-and-upgrading)); exit `1` while the source's run lock is held, `2` for an unknown or published run or one to cancel instead; a run already closed keeps its first reason |
| `lawc replay <key> [--case C] [--update]` | replays golden fixtures (section 4) |
| `lawc new-source <key> [--dest DIR]` | scaffolds a source package |
| `lawc keys create --owner O [--label L] [--quota N]` | issues an API key and prints it once; `lawc keys list` lists keys without their secrets, `lawc keys revoke <prefix>` revokes one at once ([keys from the command line](api.md#9-keys-from-the-command-line)) |
| `lawc keys demo` | seeds the local demo API key once and prints it; refused unless `LAWC_ENV=local` is set explicitly ([the demo key](api.md#9-keys-from-the-command-line)) |
| `lawc openapi [--output FILE]` | writes the API's OpenAPI description (stdout by default); CI runs it so a description that cannot be built fails the build ([the API](api.md#8-the-reference-at-docs-and-openapijson)) |

`run`, `backfill`, `release`, `reparse`, `read-copies`, `check-texts` and `publish` log their work on stderr as the
JSON lines the worker writes; stdout carries the outcome alone.

`--since` takes a date (midnight UTC) or an ISO date-time with a timezone. A later one than the automatic
start publishes what it finds, and the next daily run still reads all the days. A held run
also prints, on stderr, why it is held and the `lawc release <run_id>` that publishes
it, or that the first batch of a new source has to be released first; a quarantined one why it is quarantined. Exit codes:
`0` success (for `run`: the run was published or held, or its copy is complete); `1` a failed or quarantined
run, a copy that is not complete, a replay mismatch, a discovery or count that broke off, a release that could
not publish, or a `runs cancel` or `runs close` while the source's run lock is held; `2` a usage error,
such as an unknown source or run id, a missing key for a portal (`discover`, `count`, `compare`), a route that cannot count, a `lawc run` through a
backfill-only route, a run that `release` cannot release, `runs cancel` cannot cancel, `runs close` cannot close
or `reparse` cannot re-parse, or that `--reuse-run` cannot reuse (the message says why and what to do); `3` the source is busy; `143` SIGTERM stopped `run`, `backfill` or `compare`. A run that a person cancelled while it ran ends with `1`. In the image the entry point is
`python -m lawc`, so `docker compose run --rm worker run nl_bwb` works too.
