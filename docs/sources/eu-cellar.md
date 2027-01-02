# EU legislation and the Official Journal (CELLAR)

**Status:** active. **Last updated:** 2027-01-02. **Last verified:** 2027-01-02 (§5: [second reading](../../tests/collectors/eu_cellar/test_cellar_second_reading.py)); 2026-12-31 (§5: [the mark](../../tests/collectors/eu_cellar/test_cellar_xhtml.py), [deletions](../../tests/collectors/eu_cellar/test_cellar_deleted.py); §3.1: [the look-back](../../tests/collectors/eu_cellar/test_cellar_look_back.py)); on 2026-12-30 (§4.5: [the correction](../../tests/collectors/eu_cellar/test_cellar_correct.py)); before that §4, §7. **Covers:** `src/lawc/collectors/eu_cellar/**`. **Supersedes:** none.

> Purpose
>
> How law-collector collects EU legislation and the Official Journal from CELLAR, the
> Publications Office's repository: what the EU's publishing concepts mean, which
> official interfaces the `eu_cellar` collector uses, how it finds new and changed
> works, how it turns a Formex or XHTML file into provisions, and what a normal day
> looks like. It follows the [onboarding checklist](README.md). The framework it plugs
> into is [the collector framework](../collectors.md); what happens to the documents
> afterwards is [the pipeline](../pipeline.md).

## 1. EU publishing in plain terms

The Publications Office of the European Union publishes the **Official Journal** (OJ),
the EU's gazette, and keeps every act, consolidated text and many other documents in
**CELLAR**, a repository with a SPARQL endpoint and a REST interface. EUR-Lex, the
website people read, shows the same data, but it answers automated clients with a web
firewall challenge (F1). law-collector reads CELLAR only.

CELLAR describes everything with **FRBR**, a library model with four levels:

| Level | Meaning | Example |
| --- | --- | --- |
| **Work** | The abstract document, the same in every language. One CELLAR UUID. In law-collector: one work, except a consolidation, which is a version of its act's consolidation series (section 5). | the GDPR, `cellar:3e485e15-11bd-11e6-ba9a-01aa75ed71a1` |
| **Expression** | The work in one language. In law-collector: one expression per language collected. | the GDPR in English |
| **Manifestation** | One file format of an expression: `fmx4` (Formex), `xhtml`, `pdfa1a`/`pdfa2a` (PDF) and others. | the English GDPR as a Formex ZIP |
| **Item** | One file of a manifestation. | `L_2016119EN.01000101.xml` |

The identifiers that name a work:

| Identifier | Meaning | Examples |
| --- | --- | --- |
| **CELLAR UUID** | CELLAR's own key for the work. Stable; the work's native id in law-collector, except for consolidations (section 5). | `3e485e15-11bd-11e6-ba9a-01aa75ed71a1` |
| **CELEX** | The EUR-Lex document number: a sector digit, the year, a type letter and a number. Sector `3` is legislation (regulations, directives, decisions), `5` preparatory and other OJ C documents, `0` consolidated texts. Its shape varies (F23), so it is never checked against a pattern. | `32016R0679`, `02016R0679-20160504`, `52026M12631(01)` |
| **ELI** | The European Legislation Identifier, a URI. `/oj` names the act as published; a date names a consolidated version. | `http://data.europa.eu/eli/reg/2016/679/oj`, `http://data.europa.eu/eli/dir/2011/16/2030-01-01` |
| **OJ reference** | Where the OJ published it. Since October 2023 the OJ publishes each act on its own with a number per series: `C/2026/6591` is act 6591 of the C series of 2026. Older acts are cited by issue: `JOL_2016_119_R_0001` is OJ L 119 of 2016, item 1. | `C/2026/6591`, `C_202606591`, `JOL_2016_119_R_0001` |

The documents and formats:

- **OJ L and OJ C.** The OJ has two series. **L** (legislation) carries regulations,
  directives, decisions and their corrigenda. **C** (information and notices) carries
  communications, notices, opinions and preparatory documents. Each published act is an
  `official-journal-act` work in CELLAR.
- **Legislation, sector 3.** Acts with a CELEX of sector 3 are `resource_legal` works
  of sector 3. Acts published before the act-by-act OJ (such as the GDPR, 2016) are
  not `official-journal-act` works; the collector takes them as `resource_legal`.
- **Consolidated texts.** After an act is amended, the Publications Office merges the
  amendments into a new **consolidated version**, a separate CELLAR work of class
  `act_consolidated` with its own UUID and a CELEX such as `02016R0679-20160504` (base
  act 2016/679, version of 4 May 2016). A consolidation can be dated years ahead: the
  version of a directive that applies from 2030-01-01 was published in December 2026.
  **A consolidated text has no legal value.** Each one says so: "This text is meant
  purely as a documentation tool and has no legal effect" (F17). Only the acts as
  published in the OJ are authentic. law-collector keeps every consolidation of one act
  as a dated version of one work, the act's **consolidation series** (section 5).
- **Formex** is the Publications Office's XML format for the OJ and consolidated texts
  (version 4; its schema files are numbered `formex-02.xx` to `formex-06.xx`, the older
  families in acts of 2005 and 2006). CELLAR serves a Formex manifestation as a ZIP: a
  descriptor (`*.doc.xml`) and the act's XML files, one per annex, plus any images the
  text refers to (a consolidation can carry hundreds). **XHTML** is the HTML rendering, served for nearly
  every act.

## 2. Access and rights

- **Interfaces.** One host, `publications.europa.eu`, through the
  [fetch layer](../fetch-layer.md) with the project's User-Agent:
  - the **ingestion notification feed**, `/webapi/notification/ingestion`: an Atom feed
    of every work CELLAR created or updated in a time window, 1,000 entries a page;
  - the **SPARQL endpoint**, `/webapi/rdf/sparql`: the metadata of every work;
  - **content negotiation**, `/resource/cellar/<uuid>`: asked with an `Accept` header
    for a format and an `Accept-Language` header for a language, it answers `303` to the
    manifestation (`http://publications.europa.eu/resource/cellar/<uuid>.0006.02/zip`),
    on the same host. On 2026-12-14 every redirect observed (Formex and XHTML, for OJ L,
    OJ C, a sector-3 act and two consolidations) stayed on `publications.europa.eu`, so
    it is the only host with a policy. A redirect to any other host ends as an `error`
    outcome without contacting it.
- **Never eur-lex.europa.eu.** `source.toml` has no policy for `eur-lex.europa.eu`, so
  the fetch layer refuses it by construction, redirects included. A test asserts it
  (`tests/collectors/eu_cellar/test_cellar_hosts.py`). The collector also never
  requests an HTML portal page. EUR-Lex links in the texts are text, never fetched.
- **Licence.** Commission Decision 2011/833/EU allows reuse of the Commission's
  documents, commercial reuse included, free of charge with attribution, and the
  Publications Office applies it to EUR-Lex and CELLAR. EUR-Lex's own legal notice may
  exclude some content from free reuse (national case law, national transposition
  measures). It sits behind the web firewall and has not been read (F11, still open).
  None of the collected classes is such content, but W19's letter asks the Publications
  Office to confirm commercial resale before the public launch. Attribution text:
  "© European Union, https://eur-lex.europa.eu (source: Publications Office of the
  European Union, CELLAR)".
- **Takedown.** CELLAR has no withdrawal signal the collector trusts: the feed carries
  `create` and `update` notifications, and a `delete` notification is skipped and
  counted, never turned into a withdrawal (section 3). A work CELLAR stops serving
  stays published until the owner takes it down (`lawc.pipeline.takedown`).
- **Rate (W55, W61).** The start rate on `publications.europa.eu` is 40 requests a minute: at least
  1.5 seconds between two request starts, redirects included, over all processes together. The owner
  can change it while runs collect, up to a ceiling of 60 (section 2.1).
- **When CELLAR is down (W49).** It answers `503` and says when to come back; on
  2026-12-26 a page of the acts part got `Retry-After: 1800`. A run waits as long as it
  asks, up to an hour at a time and three hours in all, and then asks again, three tries a
  request ([fetch layer §3.3](../fetch-layer.md#33-pauses)). An outage that outlasts
  that fails the run. A WAF challenge or a 403 is never waited out.
- **Volume.** Section 7.

### 2.1 The WAF block of 2026-12-19 and the request rate (W37, W55)

What happened:

- Run 7 (the Official Journal backfill) made 73,538 document fetches over about 41
  hours, from 2026-12-17 15:25 UTC to 2026-12-19 08:48 UTC, and ended without a block.
  Each fetch is two paced HTTP requests: the content-negotiation 303, then the file
  (`lawc.fetch.fetcher`, each redirect hop is paced). That makes about 147,000 HTTP
  requests, running at the cap of one a second. The doubling is read from the fetcher,
  not counted.
- Run 10 started 54 minutes later and met an AWS WAF challenge from
  `publications.europa.eu` after 36 fetches.
- The fetch layer then stopped asking the host (3,067 requests blocked). The run failed
  `blocked` and published nothing.
- The cause is unknown.

The owner's decisions of 2026-12-19:

- **The rate halves for every eu_cellar run:** 0.5 requests a second, burst 1, one
  request at a time. The old policy was 1 a second, burst 2, two at a time.
- **No eu_cellar request of any kind before Monday 2026-12-21 10:45 CET.**
- **Then one small Official Journal run:** one day, about 200 requests, at the new rate.
- **If that run is blocked too, no EU requests** until the Publications Office answers
  a letter the owner sends.

**On 2026-12-28 the owner chose one request every 1.5 seconds (W55).** At 0.5 a second,
backfills had run for days without a block. The cause of the block is still unknown, so the
new rate is a trial:

- `crawl_delay_seconds = 1.5` holds the gap from start to start exactly. `rate_per_second`
  cannot, because 1/1.5 has no exact decimal; at 0.67 it is a backstop that never adds to
  the gap.
- **On any block** the portal closes for every process, and only the owner opens it
  ([operations §2.1](../operations.md#21-a-portals-request-rate)).

**Since W61 the rate changes without a release** (`lawc rates set`):

- **The next steps the owner approved are 48 and 60 a minute.** Each is a trial, and each needs a yes of
  its own. The first waits for a job of more than 24 hours, such as the older acts.
- **60 is the ceiling,** because run 7 ran at up to 60 for 41 hours without a refusal. The bot check
  came 53 minutes after it.
- **The way back to 30 a minute:** `lawc rates set publications.europa.eu 30`. The durations in
  sections 4.1 and 7 and `SECONDS_PER_DOCUMENT` in `collector.py` assume 40.

`test_cellar_hosts.py` pins the values, and the gap between requests under them.

## 3. Finding changes: the feed and a SPARQL sweep

A daily run reads two signals, merged per work:

1. **The ingestion feed** at work level (`wemiClasses=work`), from the day of `since` to
   the end of today (Brussels time), every page until `moreEntries` is false. Each entry
   names one work (`notifEntry:cellarId`), the time of the notification (`updated`),
   its type (`create`, `update`), the CDM classes and the identifiers.
2. **A SPARQL sweep** for works of the three classes whose
   `cmr:lastModificationDate` is on or after `since`. It covers a gap in the feed (an
   outage, a notification lost) and is the fallback route.

**Keyed on `cellarId`, never on the Atom id (F22).** Every feed entry carries unfilled
template text: `<title>$item.title</title>`, `<link href="$item.cellarUri"/>` and
`<id>${item.cellarUri}_2026-12-11T00:00:33.240+01:00</id>`. A generic Atom reader
would key on that id: one id per notification, so one work notified twice is two items,
and two works notified in the same millisecond are one. The collector keys each entry on
`notifEntry:cellarId` and keeps the latest notification per work by `updated`. On
2026-12-11 the first page held 1,000 entries for 804 works.

**Scope.** Most of the feed is out of scope: public procurement notices (TED), case law,
general publications and digital signatures. The collector skips an entry whose classes
include none of `resource_legal`, `act_consolidated` and `official-journal-act`. The
classes in a `create` notification can be incomplete (the OJ C act `C/2026/6591` was
announced as `resource_legal` alone), so the remaining works are classified from their
SPARQL metadata, fetched in batches of 40. The metadata query is `SELECT DISTINCT` and
asks for at most 10,000 rows (`METADATA_ROW_CAP`, the endpoint's own cap): a batch needs a
few thousand (24 titles, the identifiers, dates and formats per work, plus one row per
amending act of a consolidation). An answer that reaches the cap may have been cut short,
so it is never used: discovery asks for the batch again in two halves, and halves again
any half that still reaches the cap, down to a single work. Each halving is logged as a
warning and counted in `lawc_collector_metadata_batch_halvings_total{source="eu_cellar"}`,
so a cap met day after day shows on a dashboard (no alert). A single work whose metadata
alone reaches the cap fails discovery with an error naming it, rather than collecting
incomplete metadata. The works are then classified:

| CELLAR types and sector | Class (`work.type`) |
| --- | --- |
| `act_consolidated` | `act_consolidated` |
| `official-journal-act` | `official-journal-act` (OJ L and C) |
| `resource_legal` of sector 3 | `resource_legal` |
| anything else (case law, preparatory acts outside the OJ, summaries) | skipped |

**Languages.** Each in-scope work becomes one document reference per full-text
language, Dutch, English, German and French, for which CELLAR lists a Formex or XHTML
manifestation. The titles in all 24 EU languages are work metadata (section 5), so no
expression is created without text. A work with none of the four languages is skipped.

**Skipped items** are counted once per discovery in the shared Prometheus counter
`lawc_collector_skipped_items_total{source="eu_cellar", reason, collection}`
(`lawc.collectors.metrics`):

| `reason` | When |
| --- | --- |
| `out_of_scope_class` | the feed's classes or the SPARQL types put the work out of scope |
| `no_celex` | a work of a collected class without a CELEX: CELLAR keeps some consolidations under a consolidation number alone, or its answer lacks the number for a time. The look-back reads it again (section 3.1) |
| `no_base_act` | a consolidation whose metadata names no base act CELEX, or more than one: it cannot be put in a consolidation series (section 5) |
| `no_text_language` | an in-scope work has no Formex or XHTML in nl, en, de or fr |
| `no_start_date` | an act without a publication date and without a date of its own: CELLAR's answer leaves them out for a time. The look-back reads it again (section 3.1). Not for a consolidation, whose file can hold the date |
| `no_metadata` | SPARQL returned nothing for a work in the feed (not indexed yet; the overlap and the look-back read it again) |
| `delete_notification` | the work's latest notification is a `delete` |

A run's row holds the same counts per reason (`stats.skipped`).

**An act without a date is no failure (W78).** Before, the reader refused it, and a run in which more
than 5% of the documents failed was quarantined: on a quiet day one act in four languages was enough
(since W77 a daily run needs three works for that, [health §3](../health.md#3-checks-and-the-order-of-the-rules)). The
log names the acts, at most 50 a line. **More than 10 of them, and more than a quarter of the acts,
end discovery with an error:** CELLAR's search is then not well, or names the date otherwise.

`collection` is a fixed bucket, so the label set stays small: the three classes, then
`procurement`, `case-law`, `preparatory`, `publication`, `signature` and `other`.

**Why a `delete` is never a withdrawal.** The feed's documentation names a `delete`
type, but none appeared in the pages read on 2026-12-14, and a delete notification does
not say whether the work is gone for good or deleted as part of a reingestion that
recreates it. A false `withdrawn` event is the failure this product must avoid (F4), so
the collector logs and counts it and leaves the work published. A withdrawal path needs
a confirmation the collector can check first, such as CELLAR answering `404` for the
work's own URI and SPARQL no longer listing it; that is a follow-up, not built.

A document reference carries:

- `native_id`: the work's native id, the CELLAR UUID, or for a consolidation its series,
  `consolidated:<base CELEX>`; `expression_native_id`: `<uuid>.<language>`, with the
  UUID of the CELLAR work fetched (the consolidation's own, for a consolidation);
- `url`: `https://publications.europa.eu/resource/cellar/<uuid>`, with `accept` the
  Formex ZIP (`application/zip;mtype=fmx4`) or, when the language has no Formex, XHTML;
- `hints`: the CELLAR UUID (`cellar_id`), the work's class, the language's CELLAR code
  (`ENG`), the format asked for and the formats listed, and the SPARQL metadata as
  `{key: [values]}`, so `parse` needs no other request.

### 3.1 The look-back: works that were incomplete (W71)

**CELLAR's answers lose parts of a work for a time.** The text formats, the titles or the CELEX
number are missing, and later they are back **with the same modification date**. The consolidated text
02017A1207(01)-20260609 was complete on 2026-12-28 at 08:35 CET and had no formats at 12:45 CET, both
times with a modification date of 22 December. Of the 44 consolidated texts changed since that day, 10
were incomplete when run 51 read them and complete a day later. The longest gap seen is about 5 days.

**A list lacks works for a time too.** On 2026-12-30 the lists per day named 850 works changed since
16 December; the look-back's one list, an hour later, lacked 204 of them, all of 22 and 23 December. The
list for 22 December gave 173 works at 13:49 CET and 60 at 15:14. Asked together, for 22 to 24 December,
the lists per day named 198 works and the one list 107, 2 of which the lists per day lacked. So the
look-back asks for both.

**What an answer leaves out never replaces what is published (W78).** On that day answers in part took
titles from 5 published laws (24 titles became 8 for 32023D0740). So the reader names the fields that
the answer left out, `unstated`, and publishing keeps the published value
([pipeline §3](../pipeline.md#3-publishing-a-staged-document)):

- the dates, the title, the CELEX, the ELI, the OJ reference and the base act stay when their key is
  missing, and titles are joined per language;
- the amending acts of a consolidation are joined too: 32023D2447 had 2, then 1, 2 and 1 again on one
  day. The price is that a wrong act or title stays when the EU takes it back;
- without a publication date the reader takes the document's date as the start. That is a second
  choice, so a published start stays, unless it was a second choice as well;
- **an older act can have more than one issue date** (778 of 15,597 on 2026-12-30), and one date does
  not say that it is the first. So the earliest one ever given stays, also when the EU corrects it to a
  later day. An OJ act has one `date_publication`, which is taken as it is;
- **an XHTML file never replaces a text read from Formex.** The reader asks for XHTML only when it got
  no Formex. The published text stays, with its file and the time that file was collected, and there is
  no event. The run names the document (`stats.publish.kept_texts`). The law can have changed in the
  meantime, so **the look-back reads such a document again** once CELLAR lists its Formex, within its 14
  days. This holds for a version that is published already. A new version is published from the XHTML
  when there is no Formex, and corrected when it comes;
- an open end is written out by CELLAR as 9999-12-31, so an answer without an end date says nothing;
- a value that a list lost, a later end date and another class are taken, because they can be right.
  They are counted (`lost`), and stay until the law is read again;
- a title that the reader took from the file stays for as long as CELLAR gives none.

**A law whose first answer was in part** has only that part, and is not read again by itself: only a new
change at the EU, or `backfill --works`, completes it.

`tests/pipeline/test_apply_eu_gaps.py` leaves out one key or one value at a time from every recorded
answer, and checks that nothing published gets poorer.

A run skips such a work, and 48 hours after its date neither the feed nor the sweep names it again. So
each daily run, after its normal documents:

1. lists the works of the three classes changed in the last 14 days (`look_back_days`), with the
   sweep's query: one list for all days, then one for each day (UTC), 16 in all. A work counts once.
   When a list fails, the works of the others are read, and `look_back.error` names it, however the
   look-back ends. After three failures in a row, an outage, no more lists are asked for, and none
   after the 90 minutes. A refusal ends the run, as everywhere;
2. reads the metadata of those it did not read a moment ago, 40 at a time, the oldest change first;
3. collects each document that is not stored yet: of a skipped work, a language that came later, or a
   download that failed. And each whose text stayed for want of its Formex, when that is listed now.

What it leaves out, its limits (1,000 documents, 90 minutes, 10 failed downloads in a row) and what
happens when it fails are the same for every source: [collectors §6.5](../collectors.md#65-the-look-back). It cannot find a work that CELLAR leaves
out for longer than 14 days. `lawc compare` can (section 4.4), except in the OJ C series, which is in
neither of its lists.

**The cost** is the 16 lists, one metadata request per 40 works changed in the 14 days, and the downloads
of what it finds. For 524 works, as in run 64, that is 30 requests before the downloads. It is more when a
list has a second page or a request is tried again.

## 4. Routes and backfill

| Route | Signals | Use |
| --- | --- | --- |
| `feed` (primary) | the feed and the SPARQL sweep | every day |
| `sparql` | the SPARQL sweep only | when the feed is down; also the default backfill route |
| `sparql-consolidated-in-force` | one part of the scope, SPARQL only | backfill only (W32, section 4.1) |
| `sparql-acts-in-force` | one part of the scope, SPARQL only | backfill only (W32) |
| `sparql-oj-by-date` | one part of the scope, SPARQL only | backfill only (W32) |

All routes need SPARQL, which gives every work's class and metadata: when SPARQL is
down, discovery fails and the next run's overlap catches up. The three scoped routes
are declared `discover=False`: `lawc run` or `lawc discover` through one is refused as a
usage error before a run row is written or a request sent (`--defer` too, before
anything is queued), the collector's `discover` through one fails at once, saying it is for backfill only, and the healer never takes one as a
fallback route ([collectors §7](../collectors.md#7-scheduling-locking-and-the-job-queue)).

**Backfill: SPARQL only (F12).** The feed keeps about 13 months (2024-12-11 returned no
entries on 2026-12-14). `lawc backfill eu_cellar --from D1 --to D2` queries SPARQL one
day at a time for works of the three classes **last modified** that day, ordered by
URI, 1,000 a page. It pages by key, not by offset: each page asks for the works whose
URI sorts after the last one of the page before (`FILTER(STR(?work) > "<last URI>")`).
An offset counts rows, so a work that leaves or enters the window between two pages
shifts every later row and one is skipped or read twice; a key stays put. Every work
has one last-modified day, so the union of all days holds each work once; a work
modified while the backfill runs moves to a later day, which the daily runs cover. The
daily sweep pages the same way. A day of more than 100 pages is logged as a warning and paged on;
2,000 pages (2 million works) ends the run with an error rather than a silent cut, and
so does a page whose last work does not sort after the key it was asked from (an
endpoint that ignored the key would otherwise return the same page forever).
The feed has a guard of its own: more than 500 pages (500,000 notifications) is an
error, not a truncated discovery.

**Last modified is not the scope.** The `sparql` backfill takes the works CELLAR last
modified in the window. That is neither in force nor recent: CELLAR re-ingested about
9,500 OJ acts on 2 and 3 December 2026 (section 7), 1,396 of them with a document dated
before December 2024 (the oldest 2023-08-28), so a two-year window of last
modifications takes them, and misses every act in force that CELLAR has not touched.

### 4.1 The scoped backfill (W32)

The owner chose the first EU backfill on 2026-12-17: **everything in force, plus the
last two years of the Official Journal**. It is three parts, `sparql.SCOPE`, and each
part is a backfill route of its own, so each is a run of its own: it is judged and
published on its own, a restart repeats that part only, and the OJ part can run in date
windows.

```sh
TODAY=2026-12-17       # the in-force routes ignore the window: give them today
YESTERDAY=2026-12-16   # the OJ route's window ends yesterday (below)
uv run lawc count eu_cellar --from 2024-12-16 --to $YESTERDAY   # the size first, read-only
uv run lawc backfill eu_cellar --route sparql-consolidated-in-force --from $TODAY --to $TODAY
uv run lawc backfill eu_cellar --route sparql-acts-in-force --from $TODAY --to $TODAY
uv run lawc backfill eu_cellar --route sparql-oj-by-date --from 2024-12-16 --to $YESTERDAY
# or queue each for the worker: add --defer (one run of the source at a time)
```

Each part is a SPARQL pattern that binds `?work`:

| Route (part) | Pattern | Window |
| --- | --- | --- |
| `sparql-consolidated-in-force` (`consolidated_in_force`) | `?work a cdm:act_consolidated ; cdm:resource_legal_id_celex ?celex ; cdm:act_consolidated_based_on_resource_legal ?base . ?base cdm:resource_legal_in-force ?in_force . FILTER(STR(?in_force) IN ("1", "true"))` | ignored |
| `sparql-acts-in-force` (`acts_in_force`) | `?work a cdm:resource_legal ; cdm:resource_legal_id_sector "3"^^xsd:string ; cdm:resource_legal_in-force ?in_force . FILTER(STR(?in_force) IN ("1", "true"))`, and `FILTER NOT EXISTS` a consolidation the first part collects: `?consolidation a cdm:act_consolidated ; cdm:resource_legal_id_celex ?consolidation_celex ; cdm:act_consolidated_based_on_resource_legal ?work . ?work cdm:resource_legal_id_celex ?base_celex .`, no other base act of it with another CELEX (a nested `FILTER NOT EXISTS`), and an expression in NLD, ENG, DEU or FRA with an `fmx4` or `xhtml` manifestation | ignored |
| `sparql-oj-by-date` (`oj_by_date`) | `?work a cdm:official-journal-act ; cdm:work_date_document ?date . FILTER(?date >= "<from>"^^xsd:date && ?date <= "<to>"^^xsd:date)` | `--from` to `--to`, both included |

- A consolidation has no in-force flag of its own (none of the 33,401 with a CELEX had
  one on 2026-12-17), so the first part asks its base act. The endpoint answers the
  flag as `1` or `0` (typed `xsd:boolean`), hence the string match.
- The second part is the first part's complement among sector-3 acts in force: an act
  is left out only when a consolidation that `classify` would collect covers it, so it
  comes through that consolidation series. That consolidation needs what `classify`
  asks of one (section 3): a CELEX (else `no_celex`), exactly one base act with a
  CELEX (else `no_base_act`; the nested `FILTER NOT EXISTS` mirrors it), and Formex or
  XHTML in Dutch, English, German or French (else `no_text_language`; the clause is
  built from `FULL_TEXT_LANGUAGES` and `TEXT_FORMATS`, the metadata query's own
  terms). On 2026-12-17, 1,572 acts in force had consolidations with a CELEX but none
  with text in the four languages: the first pattern, which asked only for a CELEX,
  left them out of both parts. An example is Regulation (EU) 2015/830, whose one such
  consolidation (`02015R0830-20150529`) is in Danish, Hungarian, Polish, Portuguese and
  Swedish only. No act in force has only consolidations without a CELEX (42,909 of them
  name 10,593 base acts, and every one in force also has one with a CELEX).
- The third part goes by the date of the document (every OJ act's is an `xsd:date`),
  never by the last modification, so a re-ingested old act stays out.
- **Two parts overlap.** An OJ L act is a sector-3 act too, so an OJ act in force that
  no consolidation covers is in the second part, and also in the third when its
  document falls in the window: 3,956 works on 2026-12-17 (`lawc count`'s overlap).
  Whichever route runs second fetches them again and publishes them as `unchanged`
  (about 15,400 documents, 0.6 days, section 4.1). The parts are kept
  independent so that each route means what its name says.
- Repealed acts and their consolidations are outside the scope. A further part is one
  more `ScopePart` in `SCOPE`, which gives it a route (`sparql-<name>`), with its tests.

**The window.** The OJ route reads its window, and the window should end **yesterday**.
The OJ of the last day is still being published while the run pages: an act that
appears after the pager has passed its place in the URI order (keys are random UUIDs)
is missed, and the end count cannot be relied on to see it (0.5% of a two-year part is
about 100 works, more than a day's OJ). Yesterday's OJ is complete; the daily runs take
today's. A window that ends today or later (in Brussels) is logged as a warning
(`route sparql-oj-by-date reads up to ..., today or later ...`) and the run goes on.
The in-force routes read what is in force when they run, whatever the window says:
give them one day, today. A wider window is
logged as a warning (`route ... ignores the window ...`) and the run goes on; it is not
refused, because the collector sees the window only after the run row exists, and a
refusal there would be a failed, quarantined run rather than a usage error. The run's
`stats.window` records what was passed.

**Paging.** Each part is read as the sweep is: `SELECT DISTINCT ?work ?modified`, the
part's pattern, `OPTIONAL { ?work cmr:lastModificationDate ?modified }` (information
only, as in the sweep), ordered by URI, 1,000 a page, each page after the last work of
the page before (`FILTER(STR(?work) > "<last URI>")`). The sweep and the parts share one
query builder and one pager (`_pages`), so the stops are the same: a page whose last
work does not sort after its key ends the run with an error naming the part, and so do
more than 2,000 pages. Each page's works become references before the next page is
asked for, so the run fetches while it pages; the key does not shift meanwhile.

**Page time.** A page's time is the endpoint's, not the page size's: on 2026-12-17 a
1,000-row page of the acts part took 8 s from the start, 4 s from the middle of the URI
order (after `80000000-...`) and 1 s near its end (after `f9000000-...`), and the first
two `LIMIT 3` pages recorded for the tests took 44 s and 38 s (no `X-SQL-State` on any).
The endpoint does not say its own execution limit in its headers; its query form offers
a client timeout of up to 600,000 ms (Virtuoso 08.03). Ours is the fetch layer's read
timeout for the host, 120 s (`source.toml`): a page that reaches it is a failed request,
retried. A page stays well clear of it, so the page size stays 1,000; a smaller page
would not be faster.

**A cut answer is never read as the end.** Two guards, so that a part never ends early
in silence, and neither lets one bad answer end a run of days:

- **The answer's header, asked again.** When a query reaches Virtuoso's execution limit,
  the endpoint answers HTTP 200 with what it found so far (an "anytime" answer) and says
  so only in `X-SQL-State` (such as `S1TAT`) and `X-SQL-Message`. A page shorter than
  1,000 rows would otherwise end the part. Every SPARQL request the collector makes (the
  sweep's pages, each part's, the metadata, the counts) names `x-sql-state` to the fetch
  layer as a mark of a cut answer (`incomplete_if`), which then retries it as it retries
  a `5xx`: the host's retry policy, three tries with full-jitter backoff of up to 5 s,
  then up to 10 s, or as long as a `Retry-After` asks (`source.toml`). A whole answer on a later try is read and the run
  goes on; the run's fetch outcomes count that request once, as `ok` (one fetch, one
  outcome, as for a `503` then `200`). Cut on all three tries, it is one `error` fetch,
  and the collector raises `FetchFailedError` naming the attempts, the state and the
  message, so the run fails and triage sees a failed fetch, not a parse failure.
- **The counts.** Each scoped route counts its part with one COUNT of the same pattern
  before its first page and again after its last. A first count that fails (after its
  retries) fails the run before any page is read. A last count that fails is replaced
  by the first, with a warning: days of paging are not lost to one request. The log
  gives both and which was compared (`scoped backfill part ...: found N works; counted
  M before the first page and K after the last; compared with the last count`). Found
  more than 0.5% short of it, the run fails: the pages missed works. 0.5% is above the
  endpoint's drift (±0.2%, below) and the works that enter a part while a run of days
  pages through it; finding more than the count is no error.

**References.** The same as the `sparql` backfill's, but for `route`: the metadata in
batches of 40 (halved at the row cap), `classify` (a consolidation needs a CELEX and one
base act), one reference per work and language with text, the same skip reasons and
counters, native ids and hints. A test compares each route's references with the
`sparql` backfill's field by field, so fetch, parse, staging and dedupe behave the
same.

**Size.** `lawc count eu_cellar --from 2024-12-17 --to 2026-12-17` on 2026-12-17 at
14:54 UTC (official endpoint, one read-only COUNT a route of the patterns above and one
of their union, through the fetch layer; it collects nothing):

| Route | Works | Documents (3.9 a work) | At 3.1 s a document |
| --- | --- | --- | --- |
| `sparql-consolidated-in-force` | 15,220 (of 5,779 base acts, so about 5,800 series) | 59,358 | 2.1 days |
| `sparql-acts-in-force` | 40,456 | 157,778 | 5.7 days |
| `sparql-oj-by-date`, 2024-12-17 to 2026-12-17 | 20,072 | 78,281 | 2.8 days |
| the three runs | 75,748 | 295,417 | 10.6 days |
| of which in two parts (the overlap) | 3,956 | 15,428 | 0.6 days |
| distinct | 71,792 | 279,989 | 10.0 days |

The last column uses 3.1 s a document: fetch at one request every 1.5 seconds (W55), parse
and stage. **It is an estimate until a run measures it:** the 4.1 s of run 15 at 0.5 requests a
second (2026-12-21, 517 s for 125 documents), less half a second for each of a document's two
requests. `lawc count`'s day estimate uses the same figure (`SECONDS_PER_DOCUMENT`).

The acts part is 38,884 with the first pattern plus the 1,572 it missed. This count's OJ
window ends on the day it ran; the backfill's ends the day before (above), one day of
the OJ less. The endpoint's
counts drift by a few dozen between two requests a minute apart (the same OJ count
answered 20,045 and 20,072), so read them as ±0.2%. Works without a text language are
skipped, so the documents come out a little lower.

**Stopping and starting again.** Each route's backfill is one run: the collector pages,
each document is fetched, parsed and staged as it comes, and the run is judged and
published once, after the last page. What happens when it stops (checked in
`lawc.runs`, `lawc.pipeline` and `lawc.fetch` on 2026-12-17; the same on every backfill
route, which `test_a_restarted_backfill_starts_over_and_fetches_everything_again`
shows):

- **Nothing resumes.** A worker stopped by a deploy closes the run `cancelled` and queues
  the same backfill again as a new job; a killed worker's job is retried once by the
  stalled-job recovery; a failed run (SPARQL down) is quarantined, and the triage never
  reruns a backfill. Every rerun starts at its part's first page.
- **Every document is fetched again**, unless the backfill is run by hand with
  `--reuse-run` (next point). eu_cellar never sends a conditional request (one
  URL serves all four languages, section 5), so `fetch_state` saves nothing; a source
  that does send them would still make one request for a `304`.
- **Staged items are never published, and reused only on request.** `lawc backfill ...
  --reuse-run N` takes the files of unmodified documents from a run that died or failed and parses
  them again ([collectors §6.3](../collectors.md#63-running-a-dead-backfill-again-with-its-files---reuse-run)).
  No other run reads the stopped run's `staged_item` rows; the retention job deletes them
  after 3 days, except those of a failed run with verdict `quarantined`.
  Only a run whose collection finished and whose publish died is published again from
  its staged rows (pipeline §8).
- **What is not duplicated:** the bytes (the blob key is their SHA-256, so the blob
  store writes them once and the `raw_snapshot` row once), and, at publish, documents
  already published (`unchanged`).

So a restart costs that part's time again, up to about 5.7 days for the acts in force; the OJ
part can be cut into windows (a quarter at a time) to bound it. A deploy
restarts the worker and with it the running backfill. Merging is safe while `AUTO_DEPLOY` is
`false`: deploy between backfills
([operations §2](../operations.md#2-deploying-and-upgrading)). Making a backfill resume is a follow-up of its own.

### 4.2 Re-parsing failures from storage (W38)

A parser fix leaves the documents a backfill failed to parse unpublished, and rerunning
the backfill would request every document of its window again (about 147,000 requests for
the two-year OJ window). `lawc reparse eu_cellar --run N` re-parses them from the stored
raw files instead, with no request to CELLAR ([collectors §6.1](../collectors.md#61-re-parsing-a-runs-failures-lawc-reparse)):
it replays run N's discovery against the stored SPARQL answers, keeps run N's parse
failures, and pairs each with its stored file.

A run keeps the raw hash of up to 10,000 parse failures (`stats.failed_snapshots`), and a
re-parse pairs by that hash first. A run from before W38 kept 50 (run 7 of 2026-12-16
failed on 415). For the rest, the collector pairs a stored Formex ZIP with a reference
by the Official Journal key both carry:

- **The file** (`stored_snapshot_key`): the member names of a Formex ZIP of an OJ act
  since 2023 start with series, year, number and language, such as
  `L_202601695NL.002601.fmx.tif`, which gives `L/2026/1695|NL`. The number loses its
  leading zeros. A ZIP whose names give no key (the pre-2023 issue naming
  `L_2006367NL...`, a consolidation's `CL...`) or more than one has no key.
- **The reference** (`ref_snapshot_key`): its `oj_reference` from SPARQL, such as
  `L/2026/1695`, and its language upper-cased. An `oj_reference` without the series, such
  as `2026/1566`, takes it from its `oj_collection` (`.../OJ-L`, `.../OJ-C`). The
  references are compared after that, with leading zeros dropped, so `2026/1695` in
  OJ-L and `L/2026/1695` are one. A reference whose metadata still names more than one
  distinct `oj_reference`, or more than one `oj_collection`, has no key: the lists are sorted, so taking the first would pick the
  smallest, not the right one. The re-parse counts it `snapshot_ambiguous`, with the
  reason (`ref_snapshot_ambiguity`: "several OJ references: ..."). Every staged run 7
  reference has exactly one `oj_reference`.

Only stored files of type `application/zip`, stored no later than run N's finish, that
no published expression and no staged item of a publishable, running or publish-pending
run refers to, are read for a key. No such file is a
`snapshot_missing` failure, two an ambiguous one. On run 7's data the key matched 300 of
300 sampled parsed documents, and the 415 failures are expected to pair as 4 by recorded
hash and 411 by key (the W38 survey's read-only count, 2026-12-21). The re-parse sets the reference's format
from the file (`stored_snapshot_ref`: a ZIP is `fmx4`, anything else `xhtml`), as a fetch
would.

**Run 7's window is done.** Run 43 (2026-12-27) read its failures again and published 341
documents, 298 of them paired by key. The other 16, which had no stored
file to pair with, came in with runs 59 and 61.

### 4.3 Collecting named works (W51)

For a few works that a backfill missed, name them in place of a window:

```bash
lawc backfill eu_cellar --route sparql --works <CELLAR id> [<CELLAR id> ...]
```

- **The list:** 1 to 100 CELLAR work ids (lower-case UUIDs). A duplicate counts once. A
  malformed id or a longer list is refused before anything is written. The run's
  `run started` log line and its `stats.works` hold the list.
- **What it reads:** the works' metadata, then every document in the four languages, about
  four a work. Nothing else is discovered, and nothing is withdrawn.
- **A work that gives no document** fails the run before the first download. The error
  names each one with its reason (section 3): `no_metadata` is a work CELLAR does not know,
  `no_text_language` one without a text in the four languages. Take them off and run again.
- **The verdict** follows the ordinary rules ([health §3](../health.md#3-checks-and-the-order-of-the-rules)).
  A backfill's volume is not compared, and the failure limits are shares of the run itself:
  more than 5% parse failures or 20% fetch failures quarantine it. So in a run of a few
  works one parse failure publishes nothing, while one failed fetch in eight documents
  publishes the other seven. `stats.failed_documents` names the first 50 failures.
- **Check the result per language.** A language that CELLAR's metadata does not list for a
  work is not discovered, and nothing reports it.
- **The daily run** starts where it would have without this run.
- **Afterwards:** a dead publish is recovered as for any run
  ([pipeline §8](../pipeline.md#8-held-and-quarantined-runs)). `lawc reparse` refuses a
  run of named works, since it has no window to replay: collect the works again.

### 4.4 Comparing a list with what is published (W64)

A list keeps moving while a backfill of days reads it, and a document that failed is in the list
and not in the database. This command shows the difference:

```bash
lawc compare eu_cellar --route sparql-consolidated-in-force   # or sparql-acts-in-force
```

It compares **per document**, a work in one language. After a summary it prints one line per
finding, with tabs between state, CELLAR id, language, CELEX and note:

| State | Meaning |
| --- | --- |
| `missing` | listed, not published. The note names the last failed download, if a run recorded one |
| `refused` | listed, and the last run that tried it could not take the file: a parse failure, or a file over the download limit. Collecting it again changes nothing until the code does |
| `no document` | a listed work that gives none, mostly `no_text_language` (section 3) |
| `gone` | published, last collected through this route, and not listed any more |
| `not listed` | published, last collected through another route (the feed, the OJ route), and not in this list. It may never have been in it |
| `not read` | listed, but the requests ended first |

- **`gone` and `not listed` carry a reason, or `unexplained`.** The reasons: the list has the same
  version under another id, CELLAR does not know the work, it gives no document, it (or the base
  act) is not in force, a consolidated version covers it, the EU does not offer that language.
  **Nothing is withdrawn:** leaving the list says nothing about the law.
- **The last lines are commands** (`lawc backfill ... --works`, section 4.3) with the `missing`
  works, at most 100 each. They collect all languages of a work, also the published ones.
- **An incomplete result says so** on its first line, with the cause, and exits `1`. Any failed
  request, a bot check included, ends the requests. What was read by then is still reported. If the
  list itself broke off, nothing is called gone. The works found must also lie between the counts
  before and after the list.
- **It writes no document, run or staged row and no raw file.** It holds the source's run lock, so it
  refuses to start during a run (exit `3`), and a run cannot start during it.
- **The cost:** one request per 1,000 listed works, one per 40 works, and two per 40 works that are
  gone or not listed. Measured on 2026-12-29: **29 minutes** for the consolidated texts (about 400
  requests) and **75 minutes** for the acts in force (about 1,150). That is about 4 seconds a request:
  CELLAR's answers take longer than the pace.
- **`gone` can be the EU's own gap.** That day the list of acts in force lacked eight acts, the Data Act
  (32023R2854) among them, that it had held three days before. They were `unexplained`.
- **What it cannot see:** a run that is held or quarantined counts as not published. A run names its
  first 50 failures, all parse failures and, since W71, all files over the download limit. Another failed
  download can be `missing` without a note.

**`--record` writes down what is missing (W75)**, so the API says that a newer version exists
([data model §6](../data-model.md#6-change-withdrawal-and-quarantine)). First with `--dry-run`, which
prints the same and writes nothing:

```bash
lawc compare eu_cellar --route sparql-consolidated-in-force --record --dry-run
```

- **It writes** a row for each `missing` or `refused` document that CELLAR dates, with its reason. Not
  for one that we withdrew, and not for a consolidated text whose consolidation date CELLAR leaves out: the
  document's own date can be another day. Those are counted (`without a date, not written`).
- **It names what CELLAR seems to have dropped** (`dropped`): a document with a row that CELLAR does
  not offer any more. It asks for every work that has a row, also those not in the list, 40 a
  request. A version that only left the list still exists, and is still missing.
- **It removes a row only by name:** `--remove-dropped DOCUMENT ...`, and only when this comparison
  finds the document dropped too. CELLAR describes some works without their texts for a few hours
  (section 3.1), and a row removed too early does not come back. When CELLAR says nothing at all about
  the work, the row stays: that can be a fault of the moment.
- **It writes nothing when the result is incomplete**, which includes a listed work that comes back
  without a description, or when the run lock was lost on the way. **One exception:** when only the
  counts disagree with a list that was read to its end, it adds rows and removes none, and says so.
  CELLAR's counts move by the minute: 15,260 before a list of 15,243 and 15,247 after it (2026-12-30).
  Each row is a document that CELLAR listed and described, so a short list only leaves rows out. The
  exit code stays `1`.

When to run it: [operations §2.2](../operations.md#22-the-versions-we-do-not-have).

### 4.5 Correcting published documents (W59)

`lawc reparse eu_cellar --expressions FILE` reads published documents again from their stored
files after a fix of the reader, with no request to CELLAR
([collectors §6.4](../collectors.md#64-correcting-published-documents-lawc-reparse---expressions)). A document's id
is `<CELLAR work id>.<language>`.

- **The metadata** needed to read a file comes from the stored answers of the metadata query, each about up to 40 works.
  Its URL holds the whole query, so the works it describes are read from there. An answer is used
  only while today's query for the same works is the same text: after a change of
  `metadata_query`, older documents cannot be corrected this way and are refused by name.
- **All versions of a law go in one correction,** those that read the same too: they get the list of
  what is deleted (`deleted`, §5), and without the list of the version before, the API cannot
  say since when an article is deleted.
- **The format** is the one of the stored file, as for a re-parse (§4.2): a document that fell back
  to XHTML stays XHTML.

### 4.6 The backfill and the switch-on (W74)

**The backfill** is the scope of section 4.1, one run per part:

| Part | Run | Ended | Documents | Works after |
| --- | --- | --- | --- | --- |
| Official Journal, 2024-12-16 to 2026-12-16 | 7 | 2026-12-19 | 72,597 | 18,653 |
| acts in force | 40 | 2026-12-27 | 107,647 | 42,431 |
| failures of run 7, read again | 43 | 2026-12-27 | 341 | 42,508 |
| consolidated texts in force | 51 | 2026-12-29 | 46,846 | 46,632 |

Run 55 (2026-12-30) then corrected 27,700 published documents after the reader's fixes
(section 4.5). A recount that day read 158,036 Formex files from before run 51 again with the
corrected reader: the texts that it gives are equal, provision by provision. When a corrected reader
refuses a file that an older one read, the published text stays until a run can read the file again.

**The catch-up.** The parts end on different days, so these runs read what changed since:

- **Runs 58 and 59** (2026-12-30): the 88 works that failed in run 40 or that `lawc compare` listed as
  missing. They published 324 documents, 271 of them missing before.
- **Run 61**: 2026/2673 and 2026/2563, the last 8 documents of run 7's window. CELLAR's
  answers had held no date for the start of their validity before.
- **Run 62** (2026-12-30): the works changed from 2026-12-15 to 2026-12-20, through the `sparql` route.
  1,362 documents, none failed: 66 new, 54 with new metadata, the rest unchanged. Run 60 tried the
  route first on one day, 2026-12-25: 8 documents, all unchanged.
- **Run 63** (2026-12-30): the same from 2026-12-21 to 2026-12-29. 1,396 documents: 768 of
  203 new laws, 24 new versions, 3 corrected texts, 97 with new metadata, 504 unchanged. 28 more
  failed, of 7 acts whose dates were missing in CELLAR's answer. 5 of the 7 were published already,
  with their dates.
- **Run 64** (`lawc run eu_cellar --since 2026-12-29T00:00:00+00:00`): the same route as the daily
  run, with the first look-back (section 3.1). 307 documents, none failed: 48 of 12 new laws, 5 new
  versions, 19 with new metadata, 235 unchanged. The look-back read 524 works and found nothing new.
- **Run 65** (2026-12-30): 5 new laws of 22 December by name, 20 documents. 2 of them are of run 63's
  7 acts; run 63's lists had lacked the other 3.
- **Runs 66 and 68** (2026-12-30): the daily route twice more, on the code that keeps what an answer
  leaves out (section 3.1). 314 and 351 documents, none failed. Their look-backs found 11 documents of
  3 laws and 52 of 13 new acts, which the lists or descriptions of before had lacked. Run 68 read the
  same laws as run 66 and gave no event but `added` for the 52.
- **Run 67** (2026-12-30): 6 laws by name, 24 documents. 5 of them have all 24 titles again.

No request was blocked in any of them.

**What is missing, and why.** 425 documents on 2026-12-30, all in the lists of what is in force
(section 4.4):

| Documents | Which | Reason |
| --- | --- | --- |
| 352 | versions of 32005R0396 (pesticide limits, 260), 32016R2070 (32), 22012A1215(01) and 22012A1221(01) (20 each), 22008A1030(01) and 22012A0424(01) (8 each), 32008R0149 (4) | too large to read (section 5) |
| 37 | 32008D0805, 32012D0196, 32018R0688, 32019R0439, 32021R1971, 32021R2017, 32022R0951, 32023R0313, 32024R0348 (4 each), 32011D0265 (1) | too large to read |
| 4 | 02024R1679-20240628 | over the download limit |
| 15 | 32003D0508 (02003D0508-20050519 and 02003D0508-20091130, 4 each); 01999A0318(01)-20130726 `de` and `nl`; 02014L0034-20140329 `nl`; 01995R1683-20170817 `nl`; 02014R0361-20140430 `de`; 02014R1352-20160930 `fr`; 02015R2403-20180628 `fr` | CELLAR answers HTTP 500, on 2026-12-28 or 29 and again on 2026-12-30 |
| 15 | 32015D1181, 32015D1182, 32015D1410, 32015D1411 (`nl`, `de`, `fr`), 32021O0827 (`nl`, `en`, `fr`) | CELLAR gives a file in another language |
| 2 | 32016M8264 `en`; 02004R0794-20160317 `fr` | the ZIP gives no order for its XHTML files; the ZIP holds no Formex document |

**An old version then stands as the newest one.** For 32005R0396 the newest published text is the
version of 2008-04-10, in all four languages; for 32015R2403 in French it is that of 2017-07-26. In the
other series with a missing version, a newer one is published, or none at all.

Nothing asks for them again until CELLAR changes the work, or until someone runs
`lawc backfill --works` (section 4.3). The large ones need a change of the reader first.

**The switch-on.** `enabled = true` from 2026-12-30: the worker runs `feed` at 07:15 Amsterdam time
every day. The first scheduled run, on 2026-12-31, reads from run 68's start less 48 hours:
2026-12-28 16:55 CET. A backfill does not move that start; run 4 of 2026-12-17 was the last publishable run
that was none.

**A later re-parse stays possible.** This collector never withdraws, so its daily runs never close
the way to `lawc reparse` (section 4.2), as they do for nl_bwb and nl_op.

**The stale alert** counts from the end of the latest publishable run, run 68's:
`law-collector: source stale` would fire 36 hours later, after the first scheduled run.

## 5. From a Formex or XHTML file to a document

**Fetch.** `fetch` asks `/resource/cellar/<uuid>` for the reference's format and
language (`Accept-Language: eng`). When the Formex request answers `404` or `406` and
the language has XHTML, it asks for XHTML instead. The request is never conditional:
the URL is the same for all four languages, so a stored ETag of one language must not
answer for another. The raw snapshot is the ZIP or the XHTML, byte for byte; its
`source_url` is the manifestation the redirect reached.

**A second reading (W88).** [`second_reading.py`](../../src/lawc/collectors/eu_cellar/second_reading.py)
compares each Formex text with its file and shares no code with the reader
([health §9](../health.md#9-does-our-text-say-the-same-as-the-file)). It has the lists of the kinds of
change and the elements that stored files had by 2026-12-31. Some files contradict themselves: an
article's title and its `IDENTIFIER` disagree. We show the number of the `IDENTIFIER`; the comparison
names the article and raises no alarm (`contradicts`). Nor does an annex or recital whose title has another
number than the reader gives it (`other_number`). In one act of 1987, of 179,082 files compared, the ZIP's
list and the files' own numbers put the annexes in a different order. That one does raise an alarm (`order`);
a person can settle it with `--right`.

**XHTML in several files (W50).** For some acts CELLAR stores a language's XHTML as
several files: in the one read in full, a Council decision and the agreement it signs. It answers the XHTML
request with `300` and a page that lists the files. `fetch` then asks once more, for the
same URL and language with `Accept: application/zip;mtype=xhtml`, and gets one ZIP of all
the files and their images. This is the "content stream collection" of the
[CELLAR end-user manual](https://op.europa.eu/documents/d/cellar/cellar-end-user-manual_eec84490f0b94079960fcf6919271c37-280824-1601-502).
Any other answer to that request, a second `300` included, is a failed fetch.

- The reference keeps `Accept: application/xhtml+xml` and format `xhtml`, as discovery set
  them, so a rerun finds the stored ZIP
  ([collectors §6.3](../collectors.md#63-running-a-dead-backfill-again-with-its-files---reuse-run)).
- CELLAR builds the ZIP for each request, so its bytes differ every time (the members'
  timestamps) while the files in it do not. A document fetched again has a new raw file
  and the same text.
- The run of 2026-12-26 had 113 such documents, of 38 acts in force. 36 of them are
  decisions numbered 2010 or 2013 whose English text is one file and was collected; their
  Dutch, German and French texts have no Formex and several XHTML files.

**Work.** An OJ act or a sector-3 act is one work per CELLAR work. Consolidations are
grouped into series (below).

| Field | From |
| --- | --- |
| `native_id` | the CELLAR UUID, bare; for a consolidation `consolidated:<base CELEX>` (`consolidated:32016R0679`) |
| `type` | CELLAR's class: `act_consolidated`, `official-journal-act` or `resource_legal`. The [class](../collectors.md#23-classes-extents-and-kinds-of-provisions) for clients is `legislation`, and `publication` for an OJ act outside sector 3, such as a notice |
| aliases | `cellar:<uuid>`; `celex:<CELEX>`; `eli:<ELI URI>`; `oj:<OJ id>` (`oj:C_202606591`, `oj:JOL_2016_119_R_0001`) and `oj:<OJ reference>` (`oj:C/2026/6591`); for a consolidation the same schemes name the consolidation, plus `consolidation:<number>` (`consolidation:2016R0679/20160504`) |
| `metadata` | `class`, `cdm_types`, `sector` (when CELLAR leaves it out, the first character of the CELEX number), `titles` (every language, keyed by CELLAR's language code, `ENG`), `languages`; for an OJ or sector-3 act also `celex`, `date_document`, `dates_entry_into_force`, `oj_collection` (`OJ-L`, `OJ-C`); for a consolidation series `base_act` (the act's CELLAR UUID, CELEX and ELI) and `legal_value`: "none: documentation tool" |

**Expression.**

| Field | From |
| --- | --- |
| `native_id` | `<uuid>.<language>`, the UUID of the CELLAR work fetched, so a re-ingest updates the same row |
| `language` | the reference's language; the language the file states (Formex `LG.DOC`; in XHTML the OJ header's language line, the first code when it names several, or a consolidation's reference line) must agree, or `parse` refuses it |
| `title` | the expression's title in SPARQL, else the file's title |
| `valid_from` | consolidation: its date (`act_consolidated_date`, else the Formex `START.DATE`; `source_declared` true); OJ act: its publication date; sector-3 act: its OJ issue's publication date, else the date of the document (`source_declared` false) |
| `valid_to` | the end of validity SPARQL declares, plus one day; none when it is `9999-12-31` or absent, and none for a consolidation (below) |
| `published_on`, `gazette_ref` | the OJ publication date and reference (`C/2026/6591`, or the OJ id of an older act); none for a consolidation |
| `authoritative` | **true** for an OJ act and a sector-3 act: the Official Journal is the publication with legal force, and since 1 July 2013 its electronic edition is the authentic one (Regulation (EU) No 216/2013 on the electronic publication of the Official Journal). **False** for a consolidation, which has no legal value (F17). True or not, the text served is the Formex or XHTML rendering; the authentic edition is the OJ's signed PDF, which `authentic_url` names |
| `authentic_url` | the OJ PDF through ELI, `<ELI of the act as published>/<language>/pdf` (for a consolidation, its base act's); a link, never requested |
| `source_format`, `schema_version` | `formex` and `formex-01` to `formex-06` (the family of the schema file the main XML declares), or `xhtml` and `xhtml` |
| `metadata` | `schema_file` (the full Formex schema name); for a consolidation also `deleted` (what a later act deleted, below) and which one it is: `cellar`, `celex` (`02016R0679-20160504`), `eli`, `consolidation_number`, `consolidation_date`, `date_document`, `dates_entry_into_force`, `amending_acts` (the CELEX of every act it merges, besides the base act) and the `consolidation_period` Formex states |

**Consolidation series.** CELLAR makes every consolidated version a work of its own,
with its own UUID. law-collector groups them by base act: all consolidations of
Regulation 2016/679 are expressions of one work, `consolidated:32016R0679`, one per
consolidation and language, `<consolidation UUID>.<language>`, valid from the
consolidation's date. A new consolidation is then a new version of a work already
published, and the pipeline diffs it provision by provision against the version before
it ([pipeline](../pipeline.md)): `modified`, `added` and `removed` provisions, not an
`added` work.

- **The base act** comes from the SPARQL metadata in the reference's hints: `based_on_celex`,
  the CELEX of the work `act_consolidated_based_on_resource_legal` names. Discovery and
  `parse` derive the same key from it, so `parse` stays pure. A consolidation that names
  no base CELEX, or several, is skipped as `no_base_act` (section 3).
- **The act as published stays its own work**, keyed by its UUID (`gdpr_en`), so an OJ
  text, with its recitals, is never diffed against a consolidation, which has none.
- **`valid_to` stays open.** CELLAR does not close an old consolidation: its Formex
  `END.DATE` stays `99999999` (both golden consolidations), and `parse` sees one
  consolidation at a time. Successive versions therefore overlap, open-ended, and the
  as-of read resolves the overlap as it does for the Netherlands before BWB closes a
  version: the latest start wins ([data model §4](../data-model.md#4-reading-a-version-as-of-a-date)).
  A future-dated consolidation is stored the day it is seen and served from its date. A
  consolidation found after a newer one (a backfill) is stored as history, without an
  event.
- **Aliases.** Each consolidation's own identifiers (`cellar`, `celex`, `eli`,
  `consolidation`) name only that version, and so only this work: they are added to the
  series as its versions arrive, so `resolve` finds the series from any of them, and the
  expression's metadata says which version each one is. The base act's CELEX and ELI are
  not aliases of the series: they name the act as published, and an alias names one work.
  `base_act` in the work's metadata links the two.

**Provisions.** Paths follow the ELI subdivision ids CELLAR's XHTML uses, so articles,
recitals and most annexes have the same path in Formex and XHTML. The other documents of
a file do not: Formex numbers every further file of the ZIP as an annex, a protocol
included, and XHTML gives such a document a `doc_<n>`.

- **Articles** (`ARTICLE` in Formex, `div id="art_N"` in XHTML): `art_<n>`, the number
  from the Formex `IDENTIFIER` without leading zeros (`001` gives `1`, `004a` gives
  `4a`); the heading is the article's subtitle (`STI.ART`), after what the label says besides
  the number (`(renumbered as Article 10)`, W60). Articles quoted inside an
  amendment (`QUOT.S`) are text of the article that quotes them, not provisions. An XHTML
  article line that says anything but the number in the path (`Article 5 (SAA Article 8)`,
  `Article IV`) stays in the text.
- **Recitals** (`CONSID`, `rct_N`): `rct_<n>`, the number from `(1)`.
- **Annexes** (each annex file of the ZIP, or `CONS.ANNEX`, or `anx_N`): `anx_<n>`, the
  numeral at the end of the annex title (`ANNEX II` gives `anx_II`), else its position.
  An OJ page in XHTML can hold several documents, each in an `eli-container`: the act,
  then its annexes, protocols and agreements. The first is the act. Each later one is one
  provision, its articles lines of its text: `anx_<n>` for an annex.
- **Other documents of an XHTML page** (a protocol, an agreement, an appendix, an annex
  that states no number): `doc_<n>`, by its place among the later documents of the page.
  The place is in the path only; the provision's `number` is null, as its text shows none.
  It would move if a page gained an earlier document, but an OJ page is not edited after
  publication.
  An annex is a document whose title starts with the annex word in one of the four
  languages and then a number or letter (`ANNEX II(a)` gives `anx_IIa`,
  `ANNEX III B` `anx_IIIB`, `ANNEX 7-A-1` `anx_7-A-1`), or whose
  container id says so (`agr_1.anx_1`). A protocol so never takes an annex's number.
- **The files of an XHTML ZIP** are read as one page: the first file is the act, and each
  later file is one provision by the rules above, counted on across the files. Pages of
  before about 2013 mark no articles or recitals, so such an act is one `txt`, and its
  agreement is `doc_1` where the English Formex of the same act numbers it `anx_1`.
- **Everything else** (the preamble's citations, chapter and section titles, the final
  formula and signatures, the whole text of a short notice) becomes one provision `txt`,
  in document order.

Text is one line per paragraph, list item, table row and title line. Inline markup
continues the line; numbers of paragraphs and points stay in front, also when a point of
its own or a dash comes first (`2. (a) ...`). A number has a line of its own before a table,
and when its point or paragraph ends without text (a picture) before the next number (W57);
table cells are joined with ` | `, each at the place of its column, so an empty cell stays empty
(`a | | b`) and only those behind the last text go; quotation marks are restored from `QUOT.START`/`QUOT.END`. A mark whose
`CODE` names no character XML allows becomes `"`: the French Directive 2005/36/EC has one
closing mark with code `00` (seen 2026-12-27). The data that a file holds about
itself (`BIB.INSTANCE`, `FAM.COMP`, `INFO.CONSLEG` and their like) is never text. Footnotes
are taken out of the running text and follow the provision's text as `note <n>: <text>`:
first those of its heading, then those of its text, its table cells and its notes (W57).
In XHTML the consolidation markers (`►B`, `►M1`, `◄`) and the page furniture (the OJ
header, the disclaimer) are left out. The heading of a table's column (`hd-column`) is text, though its
class begins as those of the header do (W94). A file with no text is refused (`ParseError`).

**Formulas (W60).** Formex gives a formula as a tree (`FORMULA`), with its signs as codes.
The reader writes it as one line that keeps the order of calculation:

| In Formex | In the text |
| --- | --- |
| a sign: `OP.CMP`, `OP.MATH` | `=` `≠` `<` `>` `≤` `≥` `≈`, `+` `−` `±` `×` `·` `/` |
| brackets: `EXPR` with a `TYPE` | `( )`, `[ ]`, `{ }`, and vertical bars |
| a fraction: `FRACTION`, or an empty `OVER` | `a / (b + c)`; `(a / b) x` when something stands right beside it, also in the sentence around the formula; plain numbers `1 1/2` |
| an index or exponent: `IND`, `EXPONENT` | `x_i`, `x^2`; `10^(n + 1)` when it has more than one term, `x_(1,2)` when it is a decimal or a list |
| `SUM`, `PRODUCT`, `INTEGRAL` with limits | `∑_(i = 1)^n x_i`, `∏`, `∫` |
| a root, a bar above | `√(x)`, `√[3](x)`, `overline(x)` |
| a function sign, alone or with empty limits: `FUNCTION` | `f` |

A formula in a sentence stays in its line; one that is a block has a line of its own. A
displayed formula (`TYPE="OUTLINE"`) in a sentence has a space on both sides, and no formula
is glued to a word beside it, unless the publisher ended the formula in the middle of that
word. Behind a slash or `÷` a fraction gets brackets, also when a space stands between them. `_`
and `^` get this meaning inside formulas only.

What the reader does not know keeps its text and shows its name in square brackets (`[IE]`),
with a line in the log. So does a fraction of another form, and a root or bar whose reach is
not clear: 79 places in some 35,000 formulas of the stored files.

**What a later act deleted (W86).** A consolidated Formex file keeps a deleted passage with its
text, between two processing instructions that name the act:
`<?CLG.MDFO ID="O028001M006000" ACTION="DELETED" ACTIVE.DOC="32025D1096" ...?>` and
`<?CLG.MDFC IDREF="O028001M006000"?>` (`changes.py`).

| What is deleted | What the text has |
| --- | --- |
| an article, recital or annex | its number, and one line in the text's language: "Deleted by Council Decision (CFSP) 2025/1096", "Geschrapt bij ...", "Gestrichen durch ...", "Supprimé par ...". Its title only when that is still in force |
| one whose number is in use again | only the new one, on the path of the old one |
| a paragraph, point, row, value or word | nothing: the numbers around it show the gap |
| a note | nothing, unless text in force refers to it |

- **The act's name** is the start of its title in the same file, up to its number. The act's own
  number can also stand in brackets at the end: "Decision of the EEA Joint Committee No 225/2025
  ... [2026/41]". Where the title has the act's own number in neither place (a decision without
  one, most corrigenda and agreements), the line has the CELEX number.
- **As data:** the expression's metadata has `deleted`, the CELEX number of the act by the
  provision's path. It is empty when nothing is deleted. A file that says nothing of changes
  (XHTML, and every text that is no consolidation) has no such key.
- **A deletion that begins in one element and ends in another** takes only what is between the marks.
- **A change inside a deletion** is in force only when a later act filled the place: its mark
  stands in the same element as the deletion, and it is later. The mark's id begins with the step of
  the consolidation (`028`); within a step the file's list of acts decides. A deeper mark
  changed a word of what is gone.
- **A corrigendum counts from the act that it corrects,** by the first step of that act, also one
  that deletes. Only when
  that is later than the deletion can it fill the place. When the file does not say where the act
  stands, the text stays deleted. Each corrigendum in a deletion is a remark of the document: the run
  counts them (`stats.remarks`) and the log names the place, for a person to look at. Those of an
  unknown act, and of an act with several steps, are counted apart.
- **The act of a unit deleted in pieces** is that of the last piece to go. A piece deleted twice
  went with its first deletion.
- **Paths.** Articles of one number that followed each other in time share one path, so deleting
  one, or using its number again, moves no other. Two that were in force together keep two paths
  (`art_5`, `art_5@2`). A unit came with the mark around it, or later with the mark that gave it its
  number: Annex 6 that became Annex 5 follows the deleted Annex 5.
- **Refused, because nobody can tell:** a deletion that never ends, a mark of an unknown kind or
  without a step where the order matters, a later act that changed all of a deleted passage
  from inside, and an act that fills a place in the step of a deletion whose act the file's list
  does not name, and a mark of more than 500 characters. Several later acts that together changed
  all of a passage are a remark. So is a change in a deletion by an act that the list does not
  name, in the step of an act that it does: the text stays deleted.
- The other marks (`REPLACED`, `INSERTED`, `RENUMBERED`, `REPEALED`) hold the text in force, and
  change nothing.

**Schema versions.** `source.toml` lists `formex-01` to `formex-06` and `xhtml`. The Formex schema file changes with each minor release
(`formex-05.55-20141201`, `formex-06.02.3-20250123`, `formex-06.02.4-20260721` were all
served on 2026-12-14); those are compatible, so the family is the declared version and
the full name is metadata. A family not listed is schema drift (W10 quarantines the run)
and `parse` refuses it.

`formex-02` (`formex-02.00-20050101`) and `formex-03` (`formex-03.00-20051001`) came up
in run 2 on the home server (2026-12-16), in Directive 2005/28/EC and Regulation (EC)
No 1950/2006, and were added on 2026-12-17 (W27). Their files use the elements the
parser reads in `formex-05` and `formex-06` (`TITLE`, `LG.DOC`, `CONSID` with `NO.P`,
`ARTICLE` with `IDENTIFIER` and `TI.ART`, `DIVISION`, `FINAL`, `NOTE`, `QUOT.START`,
tables, annex files listed in the descriptor), so they give the same provisions: in all
four languages, the directive gives 12 recitals and 33 articles, the regulation
11 recitals, 6 articles and its annex. Their only elements not in the `formex-05` and `formex-06`
fixtures are `ANNEX` (an annex file's root), `BLK`, `TI.BLK` and `GR.SEQ`, which
render as lines like any block. Neither act has article subtitles (`STI.ART`), so their
articles have no heading.

`formex-01` (`formex-01.01-20040501`, `formex-01.02-20040901`; the OJ of 2004 and 2005)
and `formex-04` (`formex-04.00-20061031`; 2007 to 2009) were added on 2026-12-26 (W47),
after the backfill that began on 2026-12-21 refused 6,582 files of them. All were read
offline first: no error, a title in each, the same paths across the languages of 1,626 of
1,643 acts, and the cells of all but 4 of 268,130 table rows without footnotes intact.

**One header, several languages.** A page whose annexes are in other languages names
those after its own: `DE EN EN EN` stands next to "Amtsblatt der Europäischen Union". The
first code is the edition's, and it must match the reference.

**Element bound (W47).** A parsed tree costs about 1 KB an element, whatever the file's
size, so an XML or XHTML file of more than 450,000 elements is a `ParseError` before a
tree is built. In a Formex ZIP the bound is on all the files read together, because the
act's tree is still held while its annexes are read. The count comes from the tags alone. Measured on 2026-12-26, parser only:

| File | Elements | Peak memory |
| --- | --- | --- |
| the largest Formex ZIP read | 174,000 | not measured |
| an XHTML act of 35 MB, accepted | 423,000 | 466 MB |
| an XHTML act of 72 MB, refused | 856,000 | 909 MB |
| an XHTML act of 130 MB, refused | 1,550,000 | about 1,560 MB; it had the backfill killed at 1 GiB |

**The mark of an EU document (W80).** An XHTML page is read only when it has one of these marks:

| Mark | Stored pages it is the first mark of |
| --- | --- |
| the OJ header's language line (class `oj-hd-lg`, or `hd-lg` before about 2013) | 4,682 |
| the comment of the Publications Office's converter (`<!-- CONVEX # converter_version:`) | 572 |
| a consolidation's reference line (class `reference`, with its dashes) | 67 |
| the reference line as the page's title: `Consolidated TEXT: 32004D0003(02) — EN — 03.11.2004` | 8 |
| a document's container (class `eli-container`) | 0: these pages have the header too |

The counts are of all 5,329 pages stored by 2026-12-31; none is without a mark. A page without one
is a `WebPageError` that gives its title: a web page in place of a document, or a format the
EU has not used before. It is not published, `stats.failures` counts it at the stage `web_page`, and
an alert names the source ([health §6](../health.md#6-triage)). Common class names
(`normal`) and an act's number alone are no marks. The files of an XHTML ZIP need none: their names
must be the EU's own, all of one OJ issue ("Order of the files", below).

**XHTML byte bound (W47).** An XHTML file over 40 MiB is a `ParseError` too: a page of few
elements and much text passes the element bound. The largest page accepted is 34.7 MB. A
synthetic 40 MiB page of one text node peaks at 452 MB, or 654 MB when it holds a
character outside Latin-1, which is the usual case.

Over the whole path (fetch, store, parse, stage, publish) in a 1 GiB container, a run of
428 documents with the largest files peaked at 493 MB on the accepted 35 MB pages and at
608 MB on a 112 MB ZIP, starting from 116 MB. The refused 72 MB pages added 26 MB.

**Order of the files in an XHTML ZIP (W50).** It comes from the file names alone:
`L_2010283NL.01001201.doc.html` is OJ L 283 of 2010 in Dutch, volume 01, page 0012, first
document on that page. In the three `300` answers read on 2026-12-27 that order was
CELLAR's own; the order inside the ZIP was not reliable. Whatever leaves the order or a
file's text in doubt is a `ParseError`, never a guess: a name of another shape, two files
of one name, files of two OJ issues or in two languages, a file without text (an act that is
only an image would leave its agreement standing alone), and a member that is neither HTML nor
an image (the message names its type). The ZIP stays stored, so `lawc reparse` can read
it after a fix.

**Formex ZIPs whose names are on the wrong files (W56).** A Formex ZIP holds a description
sheet (`*.doc.xml`, root `DOC`), the act and its annexes, and pictures. In some ZIPs these
carry each other's names. The sheet was then read as the act, which gives a title and some
numbers in place of the law, or a picture was read as XML and refused. So the reader first
compares the start of every `.xml` member with its name:

- **Names and contents agree:** the sheet's list of file names gives the order, as before.
- **They do not:** every member is judged by its contents: a TIFF picture, the sheet
  (`DOC`), a table of contents (`PUBLICATION`) or a text. One text is read as it is. Several
  are put in the order of their numbers: each file of an OJ act states its own
  (`BIB.INSTANCE/NO.SEQ`, `0018.0002` for annex 2 of act 18), and the sheet lists the same.
- **The sheet lists an `ANNEX` file as the act:** the names are wrong as well, though each
  file looks right by itself. The same rules apply.
- **Two annexes under each other's names** are not noticed: the names decide.
- **An annex includes other files:** the name it gives says nothing here, so the numbers decide.
  The files that annex `0001.0001` includes state `0001.0001.0001`, `0001.0001.0002` and so on,
  in the order of its includes. All of them must be there, and each must be read. A name that is on
  no file of the ZIP is of a file that is not there, and then the next number can be that of another
  text, such as an appendix that the sheet lists: refused. What an act
  itself includes is not known this way, as its next numbers are its annexes: refused.

With wrong names any doubt is a `ParseError`, never a guess: more or fewer than one sheet,
a listed number that no text has, a text that is neither listed nor included, a member
that is neither UTF-8 XML nor a TIFF picture, two members of one name, or a sheet and an act
that state a different number, language or CELEX number. A sheet or a table of contents is
never read as text, whatever its name. Consolidations state no number of their own; all 54
opened on 2026-12-28 hold one text.

**Every text of a Formex ZIP is read, once (W57).** A Formex file can include another:
`<INCL.ELEMENT FILEREF="...xml"/>` stands where that file's text belongs. An amending act
does this with the new annex it quotes. Until 2026-12-28 the reader skipped includes, so
such an annex held two quotation marks and nothing else. The rules:

- **An included file** is read where it is included, without its metadata, as part of that
  provision. Its title is text there, never the name of the annex that quotes it. Files can
  include each other, to a depth of 20. All count towards the element and size bounds.
- **An include outside any article, recital or annex** is part of `txt` when it has loose text
  beside it (words, a quotation mark, a number, a dash). When it stands alone between the
  blocks, its annexes and articles are provisions, as if they stood in the file itself: 31
  files, notices and corrigenda that give a whole act or annex, and one exchange of letters.
- **The act's own provisions get their paths first.** An included annex 1 is `anx_1@2` when
  the act has an annex 1, also when it comes before that one (42026X1130).
- **An include in the label of an article** is a `ParseError`: the label becomes the number.
- **An included annex does not count** when the act's own annexes without a number are counted.
- **An appendix** can be listed inside its annex. It follows that annex and is read once.
- **A file both listed and included** is read where it is included.
- **A file that would be read twice** any other way is a `ParseError`.
- **A text that nothing lists or includes** is a `ParseError`. Two kinds are left out: the
  texts of another act, in a ZIP with several description sheets (7 of the 161,774 files read
  for W57), and the packing list (root `REQUEST`) in the ZIPs of one 2015 consolidation.
- **A file that is named but not in the ZIP** gives a warning in the log with its name, and
  the rest is read (8 files, two acts). When it is the act itself, the files are chosen by
  what they hold, as for mixed-up names, so an annex is never read as the act.
- **A name** is looked for as given, then in the folder of the file that gives it, then in all
  folders, where it must be the only one: 16 files have a folder for each of their files. In
  a ZIP with several description sheets it is not looked for in other folders: the file there
  can be another act's.
- **Two XML files with one name** are a `ParseError`.

Checked on 2026-12-28 on 179,142 stored Formex files, all of that day but the 152 the reader
refuses and the 28 largest: every letter, digit, sign and quotation mark of their texts
is in the document, except what the known limits below name.

**ZIP bounds.** A Formex ZIP is opened within bounds, so a hostile or broken archive is a
`ParseError` naming the member before it can exhaust a worker's memory. The largest
archives seen are two consolidations of run 2 (Regulation (EU) No 36/2012 and Decision
2013/255/CFSP): 389 members (the act's XML, its descriptor and 387 TIFF images of
formulas and characters), 2.4 MB unpacked, the largest member 0.9 MB, the XML deflated
4 to 7 times.

| Bound | Value | Why |
| --- | --- | --- |
| members | 2,000 | five times the 389 of the largest act seen; a ZIP of thousands of tiny members is not an act |
| one XML member, unpacked | 32 MiB | six times the most XML in an accepted ZIP (5.2 MB); text of this size peaks at 465 MB, and 64 MiB at 1,026 MB (W47) |
| all XML members, unpacked | 64 MiB | twelve times the most seen |
| expansion of one XML member over 1 MiB | 100 times | Formex XML deflates under 10 times; a zip bomb expands a thousand times or more. Images are not checked (below) |

**Only the XML members are bounded in size and expansion (W36, W47).** The parser reads the descriptor
and the act's XML files and nothing else, so only `.xml` members are ever decompressed.
An image can deflate far more than 100 times: a mostly blank TIFF over 1 MiB reached 101
to 202 times. The OJ backfill of 2026-12-19 (run 7) had 415 parse failures (0.56%), and
the 50 its stats keep were all this guard on such an image, before this rule. W36 kept images inside the size bounds; W47 took them out, because the
sizes images declare had refused 47 files of 12 acts whose XML was at most 2 MB (one ZIP
declares 4.7 GB of images). `FormexZip.read` refuses a member that is not XML, so an
unchecked member is never inflated, apart from the first 4 KiB that tell what it is (W56).
When the names are wrong, the bounds hold for the files that are read, whatever their
names, and a picture under an `.xml` name is left out of them. The member count and the compression method are
checked for every member, and the fetch layer bounds the archive itself.

**Entities and encodings.** A file that declares an `ENTITY`, or a `DOCTYPE` where none
belongs, is refused before it is parsed. That check reads bytes, so a file with a NUL byte
is refused first (W50): in UTF-16, which the parser recognises by itself, a declaration
would have passed unseen and its entities would have been expanded.

**An XHTML ZIP has the same bounds**, for its `.html` members, and one more: all its HTML
together has the 40 MiB of a single page. The element bound is on all its files together
too. At 40 MiB of text in two files the reader peaks at 388 MB, against 374 MB for one page
of that size (macOS, reader only, 2026-12-27).

The sizes a ZIP declares are checked first, before anything is unpacked, as a cheap
filter. A header can lie, though: a member that declares 1,000 bytes can inflate to far
more, and Python's `zipfile` `read()` inflates up to 1 GiB at a time before it truncates
to the declared size and fails the CRC. So the declared sizes alone do not bound what is
read. The collector therefore:

- accepts only stored and deflated members, the methods CELLAR uses; any other method
  is a `ParseError` naming the member;
- reads each member through `zipfile`'s stream in 64 KiB chunks, counting the bytes:
  more than the member declares, or than 32 MiB, or than 64 MiB across the members read,
  is a `ParseError`. `zipfile` itself stops a deflated member at its declared size and
  then fails the CRC, so a member that lies is refused having inflated no more than a
  chunk at a time.

A member that declares 1,000 bytes and inflates to 32 MiB is refused with a peak of
about 0.25 MB of memory (tracemalloc; 81 MB when read whole). `declared_schema_version`
reads the same way. A member that cannot be read (a bad CRC, a broken deflate stream,
an encrypted member) is a `ParseError` too. Until W27 the bound was 300 members, which
refused both consolidations.

**Known limits.**

- A language that moves from XHTML to Formex (CELLAR adds the Formex later) is
  re-parsed from the new format; the two renderings differ in small ways (footnote
  placement), which the pipeline records as a correction of that expression.
- A consolidation that changes its base act (CELLAR corrects `based_on`) moves to
  another series; the expression under the old series stays until the owner takes it
  down.
- Two acts of the 2026-12-21 backfill are over the element bound (5 files): Council
  Decision 2012/196/EC and one more with tariff tables of up to 130 MB. They count as
  parse failures and are not collected in those languages.
- The languages of an act usually give the same paths, not always: of 408 acts with
  several documents on an XHTML page, 389 do. The others are worded differently (German
  `ANLAGE I` where the rest say annex I).
- The two or more files of an XHTML ZIP are one document to the API: `source_url` names the
  ZIP, not the file a provision came from.
- The languages of Regulation (EU) 2017/1486 hold about 490,000 elements with their included
  files, over the element bound, so that act is refused (W57). Before, it was read without them.
- In a ZIP with several description sheets, a text numbered as another act's is left out with
  a line in the log, also when no sheet lists it: the ZIP of 32012D0826 holds five annexes of
  the act before it. An XML text under a picture's name (`.tif`) is not looked at, unless the
  names are mixed up.
- A quotation mark in front of an article's own label (`‘Article 5a`) is not shown, as the
  label is kept as its number (21 of the stored files on 2026-12-28). The same goes for the word
  in a label that is not `Article`: `Section 245`, `Rule 3`, `Chapitre 18`.
- In a formula, a bar above two letters is shown as `AB^—`, as its reach is not clear. A document
  with more than about 140 roots inside each other is refused; the deepest stored formula has 13
  levels.
- An article whose label was changed can keep the old and the new number in one label; the first
  one counts.
- The cells of a table row are shown in the order of the file, also where their column numbers go
  back.
- Documents published before W60 keep their text until they are read again: signs of formulas
  and quotation marks in front of a point's number are missing there.
- Images are not text. A formula, a character the OJ typesets as an image (the
  consolidation of Regulation (EU) No 36/2012 has 696 such inline references) or a
  figure is an `INCL.ELEMENT` pointing at a TIFF in the ZIP; the text has nothing in its
  place.

## 6. Golden fixtures

`src/lawc/collectors/eu_cellar/fixtures/` holds these cases, recorded on 2026-12-14
through content negotiation (raw files byte-identical; the SPARQL metadata in the
reference's `hints`, as discovery builds it):

| Case | What it covers |
| --- | --- |
| `gdpr_en` | Regulation (EU) 2016/679 (GDPR), `32016R0679`, English Formex (`formex-05`): 173 recitals, 99 articles in chapters, the `resource_legal` class, OJ L 119 of 2016, `authoritative` true |
| `gdpr_consolidated_en` | `02016R0679-20160504`, the GDPR's consolidation with the 2018 corrigendum: series `consolidated:32016R0679`, no recitals, `authoritative` false, base act and amending acts |
| `future_consolidation_en` | `02022D1954-20270813`, a consolidation valid from 2027-08-13 (`formex-06`), series `consolidated:32022D1954` |
| `oj_c_notice_en` | `C/2026/6591`, an OJ C notice (`official-journal-act`, CELEX `52026M12631(01)`), one `txt` provision with a footnote, `authoritative` true |
| `oj_c_notice_nl` | the same notice in Dutch |
| `oj_c_notice_xhtml` | the same notice in English XHTML, the fallback format |
| `wrong_language` | the Dutch notice under a reference for English: refused |
| `feed_page` | a feed page passed to the parser: refused |
| `formex02_directive_en` | Directive 2005/28/EC, `32005L0028`, English Formex `formex-02`: 12 recitals, 33 articles in chapters and sections, no article subtitles |
| `formex03_regulation_en` | Regulation (EC) No 1950/2006, `32006R1950`, English Formex `formex-03`: 11 recitals, 6 articles and an annex file holding one long table with block titles (`TI.BLK`) |
| `formex01_regulation_en` | Regulation (EC) No 2059/2004, `32004R2059`, English Formex `formex-01`: 7 recitals with footnotes, 1 article and an annex table |
| `formex04_decision_en` | Decision 2008/331/EC, `32008D0331`, English Formex `formex-04`: 5 recitals, 2 articles and an annex table |
| `xhtml_decision_with_agreement_en` | Decision 2006/914/EC, `32006D0914`, English XHTML of three documents: the decision, the agreement with Norway (`doc_1`) and its annex (`anx_1`) |
| `xhtml_zip_decision_with_agreement_nl` | Decision 2010/652/EU, `32010D0652`, Dutch XHTML in a ZIP of two files: the decision (`txt`) and the agreement with Norway (`doc_1`) |
| `swapped_names_consolidation_en` | `02009R0403-20150730`, a consolidation (`formex-05`) in a ZIP whose description sheet and act carry each other's names: 6 recitals, 2 articles and an annex |
| `deleted_annex_consolidation_en` | `02003R1216-20070305`, a consolidation (`formex-04`) in which a later act deleted Annex III, and a table with empty cells in its first column |

`deleted_annex_consolidation_en` was added on 2026-12-31 (W86) from a copy of the stored file without its
pictures. Its reference is rebuilt from the published document.

`swapped_names_consolidation_en` was added on 2026-12-28 (W56) from the file and the
reference that the consolidated backfill stored that night. Two more real ZIPs with wrong
names are in `tests/collectors/eu_cellar/recorded/`: Directive 2014/47/EU, its XML names on
pictures, and Decision 2013/410/EU, an act and seven annexes with every name moved one place.

`xhtml_zip_decision_with_agreement_nl` was added on 2026-12-27 (W50) from the ZIP CELLAR served that day, with 2 of
its 29 images; the HTML files are byte-identical. Its reference is the one the run of
2026-12-26 built for the English version, with the language and format of the Dutch one.

`formex01_regulation_en`, `formex04_decision_en` and `xhtml_decision_with_agreement_en` were added on 2026-12-26 (W47) from the files the backfill of
2026-12-21 stored, with the references that run built from its SPARQL answers.

The `formex-02` and `formex-03` cases were added on 2026-12-17 (W27) from run 2 on the home server
(2026-12-16): the raw files are the bytes that run stored, byte-identical (sha256
checked). No SPARQL answer was recorded with them and no live request was made, so their
hints hold only what the Formex files state (the CELEX from `NO.DOC` and `LEGAL.VALUE`,
the document date, the OJ L issue and its date, the class `resource_legal` the run gave
them) and the four Formex languages the run fetched; titles in 24 languages and the ELI
are absent, so the title comes from the file and `authentic_url` is empty. Each
reference's `note` says so. The 389-member consolidations are not fixtures: each ZIP is
1.3 MB, and a committed fixture stays under about 1 MB (the repository is public and its
history keeps every fixture), so `test_a_consolidation_with_389_files_parses` builds an
archive of that shape in the test.

The discovery tests replay recorded feed pages and SPARQL answers through a mock
transport (`tests/collectors/eu_cellar/recorded/`): a feed page of 2026-12-11 trimmed to
a few dozen entries (each kept entry byte-identical), with works notified twice and the
template text in `<id>`. The scoped backfill's tests replay answers recorded on
2026-12-17 (`sparql-scope-2026-12-17-*`, each with the exact query sent): each part's
answer for nine candidates (an in-force and a repealed consolidation, OJ acts inside
and before the window, an old OJ act re-ingested on 2026-12-03, an act in force never
consolidated, an act no longer in force, a consolidated act in force, and an act in
force whose one consolidation with a CELEX has no text in the four languages, all with
metadata and text), each part's first two pages of three works, and the candidates'
metadata; and the four COUNT answers `lawc count` got (`sparql-count-2026-12-17-*`). A
test checks that the recorded queries are the ones the collector builds, so a changed
pattern needs a new recording.

**Two consolidations of one act.** The fixtures hold one consolidation of each act, so
the series case is derived, not recorded, and nothing is fetched to build it:
`tests/collectors/eu_cellar/test_cellar_series_pipeline.py` copies
`gdpr_consolidated_en` into a second consolidation of 2016/679 dated 2026-12-01, with an
invented CELLAR UUID (`d0d0d0d0-0000-4000-8000-000000000679`), its identifiers renamed
to match, the Formex `START.DATE` moved and the text of Article 5(1)(a) edited. The test
runs the real collector and the pipeline on the recorded consolidation, then on the
derived one: the second run changes `art_5` (`modified`) of the work
`consolidated:32016R0679` and adds no work.

## 7. Health baselines

Works of the three classes by the day of their last modification in CELLAR (SPARQL,
2026-12-14; a work modified on several days counts on the last). `resource_legal` here
excludes OJ acts, which are also sector-3 `resource_legal` works:

| Day | `official-journal-act` | `act_consolidated` | `resource_legal` | Total |
| --- | --- | --- | --- | --- |
| Tue 2026-12-01 | 45 | 40 | 0 | 85 |
| Wed 2026-12-02 | 4,422 | 0 | 17 | 4,439 |
| Thu 2026-12-03 | 5,096 | 10 | 33 | 5,139 |
| Fri 2026-12-04 | 14 | 10 | 17 | 41 |
| Mon 2026-12-07 | 19 | 0 | 16 | 35 |
| Tue 2026-12-08 | 147 | 0 | 5 | 152 |
| Wed 2026-12-09 | 79 | 26 | 9 | 114 |
| Thu 2026-12-10 | 46 | 112 | 2 | 160 |
| Fri 2026-12-11 | 34 | 22 | 3 | 59 |
| Mon 2026-12-14 (to 22:00) | 148 | 10 | 7 | 165 |

No work was modified on the weekends. 2 and 3 December were a **mass re-ingestion**:
CELLAR rewrote about 9,500 OJ acts, a quarter of the 35,417 it holds. The same day the
collection held 76,266 consolidations and 232,787 sector-3 works (OJ L acts included),
about 300,000 works in the three classes.

| Setting | Value | Why |
| --- | --- | --- |
| `volume_min`, `volume_max` | 0, 5,000 | see below |
| `required_fields` | `work.type`, `expression.title`, `provisions`, `provisions.text` | every expression has a class, a title (SPARQL gives one in every language) and text; `provisions.text` makes a parser that blanks the text quarantine |
| `change_threshold` | 0.02 | see below |

**The volume band.** `volume_min` always applies; a volume above `volume_max` is noted until the
source has three publishable runs on the same weekday. Volume is the run's discovered references, one per work and language: 3.9 per
work on average (most works have all four languages). A daily run reads about three days
(48 hours of overlap): the busiest three weekdays above, 8 to 10 December, hold 426 works,
about 1,700 references. The live discovery from Friday 2026-12-11 to Monday evening found
773 references for 198 works. Weekends and the OJ's holiday break bring nothing, so
`volume_min` is 0. 5,000 leaves room for a busy week; a mass re-ingestion such as 2 and
3 December (about 37,000 references) is above it, which the run notes. Such a run takes
about 3.1 seconds a document (section 4.1, an estimate since W55), so 37,000 × 3.1 s is about
32 hours. Measured before: 4.1 s at 0.5 requests a second (run 15), 2.3 s at one a second
(run 2, 2026-12-16).

**The change threshold.** W6 holds a run when the works it changes or withdraws are more
than the threshold's share of the works published before it. The collector never
withdraws (section 3). A run's three-day window touches at most about 430 works, many of
them new (an `added` work never counts; a new consolidation of an act already collected
counts, as a change of its series); if every one changed, that is under 0.2% of the
works a backfill brings in: the 232,787 sector-3 works alone, before the OJ C acts and
one series per consolidated act (the 76,266 consolidations collapse into fewer series).
0.02 therefore holds no normal run, and holds for review a source-side rewrite that
changes about 5,000 works or more, such as a re-ingestion like December's if it changed
the text or the metadata the collector keeps. **The framework default of 0.20 would not
hold normal runs either**, once the backfill has run, but it would let a rewrite of
about 50,000 works through. Before the backfill any
threshold could hold: the first days' few hundred works made one day's changes a large
share. That is why the schedule was switched on after it (section 4.6).

**After the scoped backfill (W32)** the collection is smaller than the full one this
reasoning assumed: 46,648 works on 2026-12-30, so 0.02 holds a run that changes more than
about 930 of them. A normal three-day window
touches up to about 430 works, most of them new (`added`, never a change), so it still
holds no normal run.

## 8. Verification

Verified on 2026-12-14:

- `uv run lawc replay eu_cellar`: every golden fixture matches (8/8), re-verified on
  2026-12-15 after the `authoritative` rule and the consolidation series, and on
  2026-12-17 (10/10) after the `formex-02` and `formex-03` cases (W27).
- The 16 files run 2 on the home server failed to parse on 2026-12-16 (8 for
  `formex-02`/`formex-03`, 8 for the 300-member bound) all parse on 2026-12-17, with the
  parser and `source.toml` as shipped: the directive 46 provisions, the regulation 19,
  the consolidation of Decision 2013/255/CFSP 43 and that of Regulation (EU) No 36/2012
  79, in each of the four languages.
- `test_cellar_series_pipeline.py` (Postgres): two consolidations of the GDPR give one
  work, two expressions and a provision-level `modified` (section 6).
- The tests in `tests/collectors/eu_cellar/` replay the recorded feed page and SPARQL
  answers: the 43 entries of the trimmed page key on `cellarId` to 14 works (one of them
  notified 17 times), never on the Atom id; with the sweep, discovery gives 21 references
  for 6 works and counts every skip. `test_cellar_hosts.py` asserts that no host policy
  names EUR-Lex and that a fetch to `eur-lex.europa.eu`, directly or through a redirect,
  is refused without a request.
- **The scoped backfill (W32, 2026-12-17).** `test_cellar_scoped_backfill.py` replays
  the endpoint's own answers for nine candidates. `sparql-consolidated-in-force`: the
  consolidation of the GDPR (in force) in, that of Directive 95/46/EC (repealed) out.
  `sparql-acts-in-force`: Regulation (EU) 2019/23 (in force, never consolidated) in,
  Regulation (EU) 2019/35 (no longer in force) out, the GDPR out (it comes through its
  consolidations), Directive (EU) 2023/2413 (an OJ act in force) in, Regulation (EU)
  2015/830 (in force, its one consolidation with a CELEX without text in the four
  languages) in. `sparql-oj-by-date`:
  `C/2026/6591` (document of 2026-12-08) in, Directive (EU) 2023/2413 (2023-10-18) out,
  and `52023AE3043` (document of 2023-09-20, re-ingested 2026-12-03, which the `sparql`
  route's day slice takes) out. Each route pages by key across recorded pages, and a
  restarted backfill yields the same references and downloads every document again, on
  every backfill route. A partial answer (`X-SQL-State: S1TAT`) cut once is asked again
  and the run carries on (a count, a page or the sweep); cut on every try it is a failed
  fetch. A part that finds more than 0.5% fewer works than its count fails; a first
  count that fails stops the part before any page, a last one that fails gives way to
  the first; the OJ route warns when its window ends today. `test_cellar_count.py` runs `lawc count` on the recorded COUNT
  answers; run live on 2026-12-17, it printed the table in section 4.1.
- **The comparison (W64, 2026-12-28).** `test_cellar_compare.py` runs `lawc compare` on made-up
  lists and published documents: each state and reason of section 4.4, a failed page, a bot check,
  counts that do not agree, and no write. The query behind the reasons (`standing_query`) was run
  offline on a small graph with rdflib; CELLAR itself has not answered it yet. `--record` (W75): what
  it writes, names and leaves alone, that an incomplete comparison writes nothing, and that counts
  which disagree add rows and remove none.
- **ZIP bounds (W36, 2026-12-19).** `test_cellar_parse.py`: an image over the expansion
  ratio no longer refuses its act; an XML member over it still does (seen red with the
  check switched off); an image still counted against the size bounds (until W47);
  a non-XML member is never read. `lawc replay eu_cellar`: 10/10, unchanged.
- **Live discovery against SPARQL.** `uv run lawc discover eu_cellar --date 2026-12-11`
  (run on 2026-12-14 at 22:14 CET, so the window ran to Monday evening) found 773
  references for 198 works with 72 requests, all `ok`. An independent SPARQL query of
  the OJ acts published on 2026-12-11 lists 17 in OJ L and 19 in OJ C, 36 in all.
  Discovery found 33 of them: 15 of OJ L and 18 of OJ C. The three it left out are
  corrigenda published in one language only (Latvian `32000L0043R(07)`, Italian
  `32020R0741R(02)`, Polish `52022XC0630(01)R(02)`), skipped as `no_text_language` by
  design. Monday's OJ acts showed the same: 115 of 119 found, the four others
  single-language corrigenda (Swedish, Bulgarian, Slovenian). Every OJ act found that
  was published on those days is on SPARQL's lists (148); the other 50 works found are
  works of the three classes that CELLAR modified in the window.
