# NL consolidated legislation (BWB)

**Status:** active. **Last updated:** 2027-01-02. **Last verified:** 2027-01-02 ([the class](../../tests/collectors/test_classes.py)); 2026-12-29 ([the fallback](../../tests/runs/test_run_jobs.py), [the sweep-order tests](../../tests/collectors/nl_bwb/test_sweep_order.py), [the stale-manifest tests](../../tests/collectors/nl_bwb/test_stale_manifest.py), [the schema-version tests](../../tests/collectors/nl_bwb/test_toestand.py); on 2026-12-27 the backfill counts, read from the production database). **Covers:** `src/lawc/collectors/nl_bwb/**`. **Supersedes:** none.

> Purpose
>
> How law-collector collects Dutch consolidated legislation from the Basiswettenbestand
> (BWB): what the source's concepts mean, which official interfaces the `nl_bwb`
> collector uses, how it finds changes, how it turns a BWB file into provisions, and
> what a normal day looks like. It follows the [onboarding checklist](README.md). The
> framework it plugs into is [the collector framework](../collectors.md); what happens
> to the documents afterwards is [the pipeline](../pipeline.md).

## 1. The BWB in plain terms

The BWB is the Dutch government's database of consolidated legislation: every act,
decree, ministerial regulation and treaty that applies in the Netherlands, rewritten
after each amendment into the text as it reads on a given day. KOOP (part of Logius)
runs it. wetten.overheid.nl shows it to people; law-collector reads the same data
through the machine interfaces only.

| Term | Meaning | Example |
| --- | --- | --- |
| **BWB-id** | The id of one regulation, the same across all its versions. `BWBR` is a national regulation, `BWBV` a treaty. It is the work's native id. | `BWBR0001840` (the Constitution) |
| **Toestand** | One consolidated version ("state") of a regulation, valid from a start date. Each toestand is one XML file and one expression in law-collector. | `BWBR0001840_2023-02-22_0` |
| **Label** | The toestand's name within its regulation: the start date plus a sequence number. Two toestanden can start on the same day (`_0`, `_1`), when a second amendment or a correction lands for that date. | `2023-02-22_0` |
| **Manifest** | One XML file per regulation listing every toestand: its dates, the SHA-512 hash and size of its file, and whether the file was deleted. | `bwb/BWBR0001840/manifest.xml` |
| **Inwerkingtreding** | The date a toestand starts to apply. | `2023-02-22` |
| **Einddatum** | The last day a toestand applies, **inclusive**. `9999-12-31` means it still applies. The BWB sets it on the old toestand when a newer one arrives, sometimes days later. | `2023-02-21` |
| **Juriconnect** | The Dutch standard for citing legislation. A reference such as `jci1.3:c:BWBR0001840&artikel=1` names article 1 of the Constitution, whatever the version. | |
| **Event file** | One XML file per day listing every toestand file added (`Toegevoegd`) or removed (`Verwijderd`) in the repository that day. | `bwb/_events/2026-12-11.xml` |

## 2. Access and rights

- **Interfaces.** Two official hosts, both through the [fetch layer](../fetch-layer.md)
  with the project's User-Agent:
  - `repository.officiele-overheidspublicaties.nl`: the event files, the manifests and
    the toestand XML files.
  - `zoekservice.overheid.nl`: the SRU search service (`x-connection=BWB`), one record
    per toestand with its dates and file location.
- **No HTML.** wetten.overheid.nl answers plain clients with a bot interstitial (F2). The
  collector never requests it. Its URLs appear in the data only as identifiers.
- **robots.txt** on both API hosts says `Disallow: /` (F10), while the government's
  reuse handbook invites reuse. W19 asks Logius to confirm daily commercial harvesting
  in writing before the public launch; the build does not wait for it.
- **Licence.** Legislation carries no copyright in the Netherlands (Auteurswet article 11),
  and the BWB is published as open data under CC0. Attribution text: "Bron:
  Basiswettenbestand, wetten.overheid.nl".
- **Takedown.** The repository removes a toestand file by marking it `_deleted="true"` in
  the manifest. The collector turns that into an expression withdrawal, and the pipeline
  into a tombstone ([pipeline §7](../pipeline.md#7-withdrawals-and-tombstones)).
- **Volume.** On 2026-12-14 SRU listed 149,326 toestand records. A normal weekday changes
  15 to 20 regulations (2026-12-11: 65 toestand records in 15 regulations).

## 3. Finding changes: two signals and a manifest

A change at the source shows up in up to two places (F14), so the collector reads both:

1. **Event files** (`bwb/_events/<YYYY-MM-DD>.xml`), for every day from the day of
   `since` to today (Amsterdam time), at most 31 days back. They name toestand files
   added or removed that day, but not a changed end date on an older toestand.
2. **SRU** (`query=dcterms.modified>=<day of since>`, 1,000 records a page, following
   `nextRecordPosition`). It names every toestand whose record changed, including an
   older toestand whose einddatum was set, but no deletions.

On 2026-12-11 the event file named 14 regulations and SRU 15. The one SRU found alone,
`BWBR0051895`, was a repealed regulation whose only toestand got an einddatum that day:
the event file had nothing to say about it.

For each regulation either signal names, the collector reads its **manifest** and yields
one reference per toestand that a signal named or whose manifest entry changed since
`since` (`tijdstip_laatste_wijziging`):

- a toestand whose file is `_deleted="true"` becomes a **withdrawal** of that expression;
- a toestand an event file removed (`Verwijderd`, with no later `Toegevoegd`) that the
  manifest no longer lists becomes a withdrawal too;
- every other one becomes a **document** reference: the file's URL, its SHA-512 and
  size from the manifest (the fetch layer refuses a file whose hash differs, unless its
  size differs too: section 4.1), and the manifest's dates in `hints`.

Toestanden are yielded per regulation in label order (date, then sequence number), so a
`_1` is always observed after its `_0`. A regulation the repository has no manifest for
(`404`, `410`, or a redirect to the root) is skipped with a warning, as is a toestand a
signal names but the manifest does not list. Any other manifest failure (blocked, a
`5xx`, a `429`, a manifest that does not parse) breaks the route, so the run fails and is
retried instead of publishing without that regulation.

**Why the dates travel in `hints`.** A toestand file states its own start date but not
its einddatum, and the einddatum is set after the fact. So discovery copies the
manifest's dates into the reference, and `parse` reads the einddatum from there. When
only the einddatum changes, the file itself is unchanged (a `304` from the repository),
the parsed text is the same, and the pipeline updates the expression's `valid_to` in
place without a new expression or a change event
([pipeline §3](../pipeline.md#3-publishing-a-staged-document)).

**Quirks.**

- **SRU answers `406` without an `Accept` header** (F13). Both hosts' policies send
  `Accept: application/xml`, and `406` is not in `accept_statuses`, so a `406` is an
  error, never a success.
- **A day without an event file is a redirect, not a 404.** The repository answers `301`
  to its root, which answers `204`. The collector treats a `404`, or a redirect to the
  root, as "no events that day" (weekends, and today until the file is written). The
  fetch layer records that `204` as outcome `no_content` ([fetch-layer.md
  §4](../fetch-layer.md#4-outcomes)), which W10's triage does not count as a failure.
- **Events in a file are not in time order.** The collector orders them by
  `time_created`, so a `Verwijderd` followed by a `Toegevoegd` of the same file (a
  replaced file, as for the 18 toestanden of treaty `BWBV0001716` on 2026-12-11) counts
  as present.

## 4. Routes and backfill

`lawc run nl_bwb --route <name>` picks one; self-healing switches to the next when one
breaks.

| Route | Signals | Use |
| --- | --- | --- |
| `events` (primary) | event files and SRU, then manifests | every day |
| `sru` | SRU only, then manifests | when the event files are missing or broken |
| `manifests` | event files only, then a sweep of each named regulation's manifest | when SRU is down. The sweep still catches an einddatum set on an older toestand of a regulation that got a new one; it misses a repeal with no new toestand, which only SRU reports |
| `sru-all` (backfill) | SRU `cql.allRecords=1`, every record, then manifests | `lawc backfill nl_bwb --from D --to D` |

When SRU (`zoekservice.overheid.nl`) keeps failing, the source moves to `manifests` after
one failed retry ([health §6](../health.md#6-triage)). The next `events` run still starts
from the last `events` run, so it finds a repeal that `manifests` missed. When the
repository's file host fails there is no fallback: every route needs it for its documents.

The backfill pages through every SRU record (149,326 on 2026-12-14, 150 pages of 1,000)
and keeps the toestanden whose validity overlaps the window: `--from 2026-01-01 --to
2026-12-31` collects the law as it stood during 2026, and `--from 1800-01-01 --to
9999-12-30` collects everything. It reads each regulation's manifest once.

**Label order in the sweep.** SRU sorts labels as text, so `2026-05-01_10` can arrive
before `2026-05-01_9`, and the pipeline makes the later-retrieved (on a tie, later-staged)
of two same-date versions in a run current ([pipeline §3](../pipeline.md#3-publishing-a-staged-document)).
So the sweep holds the consecutive records of one regulation (after the window, manifest
and `since` filters) and, when the regulation changes or the records end, yields them in
label order (withdrawals too). Only a regulation's own records are held, never a page.

- **Buffer cap.** A regulation with 2,000 records held (`REGULATION_BUFFER_CAP`) is
  logged as a warning and flushed in order; whatever comes for it later is a split.
- **Splits.** SRU is not known to keep one regulation's records together. The sweep keeps
  the highest sequence it yielded per regulation and date. A regulation that comes back
  after it was flushed is logged and counted once per return in
  `lawc_collector_sweep_split_regulations_total{source="nl_bwb"}`. A returning label
  below one already yielded for its date is skipped, logged, and counted in
  `lawc_collector_sweep_stale_labels_skipped_total{source="nl_bwb"}`: it could never be
  current (the pipeline's `stale` rule). A higher label, or one on a new date, is
  yielded as usual. Different dates need no order: they apply correctly in any order.
- **Withdrawals.** A withdrawn toestand (`_deleted="true"`) is yielded in its place in
  label order and is never skipped or recorded in the map: a withdrawn higher label must
  not hide a live lower one of its date (with the higher one tombstoned, the lower is
  current), and a withdrawal returning late is still delivered.
- **Map bound.** The map holds about 150,000 (regulation, date) entries for the corpus;
  at 250,000 (`SPLIT_MAP_CAP`) it logs an error once and stops recording, so for
  regulations not yet recorded a split could again yield a lower label after a higher one.

Run the backfill **before** enabling the daily schedule. The pipeline's hold rule
measures a run's changed regulations against the regulations already published
([pipeline §2](../pipeline.md#2-verdicts)); with only a few days' worth published, an
ordinary day can exceed the threshold. For nl_bwb that was done before the switch-on
(section 4.2).

`lawc discover nl_bwb --date D [--route R]` runs discovery alone through the real fetch
layer: it reads event files, SRU and manifests, prints every reference and the counts,
and downloads no toestand file and writes nothing to the database.

### 4.1 Stale manifest entries

**What happens.** For many toestanden the manifest's `hashcode` and `size` describe a
file the repository has since re-rendered. Backfill window 1 (run 6, versions valid
from 2020-01-01) was refused 18,447 of 56,803 files for a SHA-512 mismatch on
2026-12-18. A read-only sample of 50 of them, fetched again:

- in all 50 the declared `size` also differs from the served file (served/declared 0.36
  to 20.5, median 6.0); none has the declared size with another hash;
- each served the same bytes on every request (the hash run 6 logged);
- the files' `Last-Modified` is mostly October 2017 (44), a few 2018 to 2020; the
  manifests kept the old values.

Run 1 (28 often-amended regulations) met 1 in 1,022; window 1 takes every version valid
since 2020, including each old regulation's long-standing current one, so about 32%.
The recorded case is `BWBR0001823` toestand `1997-01-01_0`: its manifest declares 4,521
bytes, the repository serves 37,754
([the fixture](../../tests/collectors/nl_bwb/test_stale_manifest.py)).

**The rule.** The collector passes the manifest's size with its hash, and the fetch
layer keeps a file whose size *and* hash both disagree as `unverified`
([fetch layer §4.1](../fetch-layer.md#41-declared-hashes-and-integrity)). A file of the
declared size with another hash is still refused. An entry without a readable `size` is
checked as before: any hash mismatch refuses the file.

**What it costs.** An unverified version is published like any other (its text is what
the repository serves), with `integrity: "unverified"` in its provenance
([API §6](../api.md#6-provenance)) and the declared and served hash and size in
`source_metadata["integrity"]`. The run counts it in `stats["unverified"]`; a run whose
unverified share is above `LAWC_HEALTH_UNVERIFIED_RATE_MAX` (daily runs) or
`LAWC_HEALTH_UNVERIFIED_RATE_MAX_BACKFILL` (backfills), both 0.05 by default, is held
for the owner's review and published with `lawc release`
([health §3](../health.md#3-checks-and-the-order-of-the-rules)). The owner can raise the
backfill limit for the Dutch backfill in the deployment's settings; a jump in the daily
rate is what needs a person.

### 4.2 The backfill and the switch-on

**The backfill** ran in four windows of validity dates, newest first. Each was held for
its unverified share (section 4.1), and the owner released each after reading a review
of a random sample:

| Run | Window | Versions | Unverified | What the release added |
| --- | --- | --- | --- | --- |
| 9 | 2020 onwards | 56,857 | 18,447 (32%) | 27,719 new regulations; 27,747 in all |
| 11 | 2010–2019 | 70,665 | 57,791 (82%) | 9,896 new regulations; 37,643 in all |
| 12 | 2000–2009 | 56,946 | 50,465 (89%) | 9,534 new regulations; 47,177 in all |
| 14 | 1800–1999 | 8,855 | 8,521 (96%) | 108 older versions of 57 regulations; still 47,177 |

Run 14 added little because a version valid before 2000 that was still in force in 2000
or later also overlaps run 12's window, so run 12 had already published 8,747 of its
8,855 versions, byte for byte. No run had a
parse failure. The refusals (a file of the declared size with another hash) were 16 in
all, 14 distinct versions, at most 0.02% of a run. The two that a later window asked for
again failed again with the same two hashes.

**The switch-on.** `enabled = true` from 2026-12-21, so the worker runs `events` at 06:30
Amsterdam time every day. The first scheduled run's `since` is the start of the last
successful run that is not a backfill, less `overlap_hours`: hand run 1 started on
2026-12-16 at 19:11 UTC, so 2026-12-14 at 19:11 UTC. Run at 06:30 CET on 2026-12-22, it
rereads about seven and a half days of event files and SRU records, which covers
what changed while the windows ran (window 1, the current law, was read on 2026-12-19).
What the backfill already published comes back unchanged. Hand run 1 met 1 unverified
file in 1,022, so the daily limit of 5% unverified files stays.

**The stale alert.** The last-good gauge is the finish of the latest publishable run of
any kind: run 14's, 2026-12-21 13:29 CET. `law-collector: source stale` fires after 36
hours, at 01:29 CET on 2026-12-23. If the switch-on reaches the worker after 06:30 CET on
2026-12-22, the first scheduled run comes after that: start one by hand once the worker
has rolled, with `lawc run nl_bwb --defer`.

## 5. From a toestand file to a document

The parser (`toestand.py`) reads BWB-toestand files with the standard library's XML
parser. It refuses a file with a DOCTYPE (no entity expansion) and anything whose root
is not `<toestand>`.

**Work.** Native id: the root's `bwb-id`. Type: the `soort` of `<wetgeving>` (`wet`,
`AMvB`, `ministeriele-regeling`, `zbo`, `verdrag`, ...). Its [class](../collectors.md#23-classes-extents-and-kinds-of-provisions)
for clients is `regulator_rules` for `zbo` and `pbo`, `guidance` for a `beleidsregel` or a `circulaire`, and `legislation` for
the others. A type that `source.toml` does not name has none. Aliases: `bwb:<BWB-id>` and
`juriconnect:jci1.3:c:<BWB-id>`.

**Expression.**

| Field | From |
| --- | --- |
| `native_id` | `<BWB-id>_<label>`, the label read from the root's `bwb-ng-vast-deel` (`.../BWBR0051895/2025-12-05/0` gives `2025-12-05_0`) |
| `language` | `nl` |
| `title` | the official `<citeertitel>`, else the `<intitule>` |
| `valid_from` | the root's `inwerkingtreding` |
| `valid_to` | the manifest's einddatum plus one day (stored half-open, [data model §3](../data-model.md#3-the-four-kinds-of-date)); none for `9999-12-31` |
| `source_declared` | true: the BWB states the dates |
| `authoritative` | false: consolidations are for information; the gazettes are authentic |
| `schema_version` | the XSD the file declares, such as `toestand_2016-1` (F15) |
| `metadata` | `einddatum` (as the source gives it), `zichtdatum_start`, `zichtdatum_eind`, the XSD URL, and `juriconnect`: each provision's path mapped to its Juriconnect reference |

A reference without an einddatum hint is refused (`ParseError`) rather than parsed as
open-ended, so a route that forgets the manifest cannot reopen a closed version.

**Provisions.** Every element carrying a `bwb-ng-variabel-deel` attribute, BWB's own
stable location of a unit (`/Hoofdstuk1/Artikel1`), becomes one provision, unless it is
a container (book, part, chapter, title, division, section, treaty text) or the title.
In practice: each article, the preamble (`aanhef`), the closing formula and signatures,
appendices and free text blocks. Containers are walked through; their headings are not
provisions.

| Field | From |
| --- | --- |
| `path` | `bwb-ng-variabel-deel`, unique within a file |
| `number` | `kop/nr` (`1`, `1.1`, `XXVIII`), or none |
| `heading` | `kop/titel`, without footnotes |
| `text` | the rest, one line per paragraph, list item, member (`lid`) or table row; a member or list item keeps its number in front (`1 Allen die ...`); table cells are joined with ` \| `; `meta-data` (sources, Juriconnect lists) is left out |

Articles marked `vervallen` (repealed) stay, with their "[Vervallen per ...]" text.

**Schema versions.** `source.toml` lists the versions the parser accepts.
`declared_schema_version` reads a file's version from its first bytes. A file that
declares a version not on the list is counted as schema drift by the run, and `parse`
refuses it, so no text parsed against an unknown schema is published and the run is
quarantined. That check is the format-drift alarm, and it stays.

| Version | Accepted since | How it differs from 2016-1 |
| --- | --- | --- |
| `toestand_2016-1` | 2026-12-14 | the reference |
| `toestand_2015-2` | 2026-12-19 (W35) | a strict subset: 2016-1 only adds `deel` inside `regeling-tekst` and the `redactie/@type` values `noodwetgeving` and `markering`; nothing is removed or renamed, so the same rules apply |

The version follows when the repository last rendered the file, not the law's date.
Files last written between January and September 2016 declare 2015-2. Files written
from December 2016 on, including the October 2017 re-render, declare 2016-1. In a
survey on 2026-12-19, 124 of 308 random toestand files from before 2020 declared 2015-2:
26% in 2010–2019, 54% in 2000–2009 and 43% before 2000. No other version turned up. The
repository publishes no listing of its schemas (`/Schema/BWB-toestand/` answers 404), so
the list comes from that sample. Window 1 of the backfill (from 2020) met only six 2015-2
files, which quarantined run 8 on 2026-12-19 before 2015-2 was listed.

## 6. Golden fixtures

`src/lawc/collectors/nl_bwb/fixtures/` holds eleven cases (table below):

- The seven toestanden recorded on 2026-12-14 are byte-identical to the source, and each
  matches its manifest's SHA-512.
- `toestand_2015_2` (2026-12-19) is byte-identical too, but does not match: its manifest
  entry is stale (§4.1), declaring 3,683 bytes for a 20,984-byte file.
- `manifest_not_toestand` is a recorded manifest as served; a manifest declares no hash
  of its own.
- `unknown_schema` is edited, and `challenge_page` is synthetic.

| Case | What it covers |
| --- | --- |
| `grondwet` | the Constitution, `BWBR0001840_2023-02-22_0`: an unnumbered article, chapters, additional articles numbered in Roman numerals |
| `bw1` | Burgerlijk Wetboek Boek 1, `BWBR0002656_2025-07-05_0`: 623 articles under books, titles, divisions and sections |
| `treaty` | treaty `BWBV0001716_2026-06-25_0`: four treaty texts, preambles, closing formula, a tariff table |
| `regulation_v0`, `regulation_v1`, `regulation_latest` | three toestanden of `BWBR0039792` (44 versions): two starting the same day (`_0`, `_1`), one closed and one open |
| `closed_later` | `BWBR0051895_2025-12-05_0`, whose einddatum the source set a year later (the SRU-only case of 2026-12-11) |
| `toestand_2015_2` | `BWBR0004769_1998-04-01_0`, recorded 2026-12-19: a file that declares `toestand_2015-2` (one of run 8's six), with articles, a preamble and a closing formula |
| `unknown_schema` | the `regulation_latest` file declaring `toestand_2099-1` (edited): refused |
| `manifest_not_toestand` | a manifest passed to the parser: refused |
| `challenge_page` | the wetten.overheid.nl interstitial (synthetic): refused |

The discovery tests replay the recorded event file and SRU page of 2026-12-11, and the
recorded manifests, through a mock transport (`tests/collectors/nl_bwb/recorded/`).

## 7. Health baselines

| Setting | Value | Why |
| --- | --- | --- |
| `volume_min`, `volume_max` | 0, 5,000 | see below |
| `required_fields` | `work.type`, `expression.title`, `provisions`, `provisions.text` | every toestand has a type, a title and at least one provision with text; `provisions.text` makes a parser that blanks the text quarantine (more than 20% blank) |
| `change_threshold` | 0.10 | see below |

**The volume band.** `volume_min` always applies; a volume above `volume_max` is noted until the
source has three publishable runs on the same weekday.
Volume is the run's discovered references (toestanden plus withdrawals). Measured:

- a working day: 65 toestanden of 15 regulations on Friday 2026-12-11 (event file and
  SRU); 80 records of 19 regulations for 2026-12-10 and 2026-12-11 together;
- weekends: no event file at all for Saturday 2026-12-12 and Sunday 2026-12-13, and
  none for a Monday before the morning batch. A run whose window holds only those days
  finds nothing, and with the 48-hour overlap a quiet holiday weekend can too. So
  `volume_min` is 0: any higher floor would quarantine a real empty day;
- the busiest windows: 2,670 records in the twelve days around 1 January 2026 (287
  regulations on 2026-01-03 alone), and 733 records around 1 July 2026. A daily run
  with its 48-hour overlap reads up to three days, so 5,000 leaves room for the yearly
  peak; a volume above it is only noted, never quarantined.

A discovery that silently finds nothing, or lacks many documents, is noticed by the documents that
must come back ([health §4](../health.md#4-did-the-run-get-everything)), not by its volume.

**The change threshold.** W6 holds a run when the regulations it changes are more than
the threshold's share of the regulations published before it. With the BWB loaded (about
40,000 regulations), a normal day's 15 to 20 regulations are 0.05%. The busiest window
seen, 2,670 records in the twelve days around 1 January 2026, is under 7% even if every
record were a different regulation changed in one run. 0.10 therefore holds no real day,
and still holds a source-side reprocessing of a tenth of the collection or more for
review. The framework default of 0.20 would not hold normal runs either, once the
backfill has run; before it, any threshold can (section 4).

## 8. Verification

Verified on 2026-12-14:

- `uv run lawc replay nl_bwb`: all ten golden fixtures match.
- `uv run pytest tests/collectors/nl_bwb`: parser, signal, manifest, route and backfill
  tests on recorded data, and the stack-backed test that a version whose einddatum is set
  later is updated in place, with no new expression and no change event
  (`test_valid_to_closed_later.py`).
- 2026-12-18 (W34): `test_stale_manifest.py` takes the recorded stale entry
  `BWBR0001823` `1997-01-01_0` from manifest to API: the size is read, the file is kept
  as `unverified` (and stays so after a 304), the run is held at 1 of 1 unverified and
  `lawc release` publishes it with its integrity record and `provenance.integrity`.
  `lawc replay nl_bwb` still matches all ten fixtures.
- 2026-12-19 (W35): `test_toestand.py` parses the `toestand_2015-2` fixture under the
  2016-1 rules and checks that a version `source.toml` does not list is still refused
  (seen red with the check switched off). `lawc replay nl_bwb`: the ten earlier fixtures
  are unchanged, and the new one matches.
- 2026-12-21 (switch-on): `test_bwb_source_config.py` pins `enabled = true`, nl_bwb as
  the only enabled source, the schedule and the hold settings. The section 4.2 table was
  read from the production database's runs (read-only) after run 14's release: 47,177
  regulations.
- `uv run lawc discover nl_bwb --date 2026-12-11` against the live source (2026-12-14,
  every route) found every regulation the 2026-12-11 event file and SRU list for that
  day: the event file names 14 regulations (68 events), SRU 15 (65 records), together 15.
  Route `events` found those 15, `sru` 15 and `manifests` 14 (no SRU, so it misses
  `BWBR0051895`, whose einddatum was set without a new toestand), with nothing missing
  or extra.
