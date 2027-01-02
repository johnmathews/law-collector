# NL national gazettes and parliamentary papers (officiële publicaties)

**Status:** active. **Last updated:** 2027-01-02. **Last verified:** 2027-01-02 ([the fallback](../../tests/runs/test_run_jobs.py), [discovery](../../tests/collectors/nl_op/test_op_discover.py), [the Staatscourant formats](../../tests/collectors/nl_op/test_op_staatscourant_formats.py), [W43's shapes](../../tests/collectors/nl_op/test_op_w43_shapes.py), [withdrawals](../../tests/collectors/nl_op/test_op_withdrawal_confirmed.py), [marks and tables](../../tests/collectors/nl_op/test_op_w87_marks.py)). **Covers:** `src/lawc/collectors/nl_op/**`. **Supersedes:** none.

> Purpose
>
> How law-collector collects the Dutch national gazettes and parliamentary papers from
> the government's publication repository: what the collections are, which official
> interfaces the `nl_op` collector uses, how it finds new and withdrawn publications,
> how it turns one publication into a document with provisions, and what a normal day
> looks like. It follows the [onboarding checklist](README.md). The framework it plugs
> into is [the collector framework](../collectors.md); what happens to the documents
> afterwards is [the pipeline](../pipeline.md).

## 1. The official publications in plain terms

Every Dutch government body publishes its official announcements on
officielebekendmakingen.nl. KOOP (part of Logius) runs it. Behind the website is a
repository that serves every publication as files: XML, HTML, ODT, PDF and two metadata
files. Each publication belongs to a **collection**, named by a short code that starts
its identifier.

| Code | Collection | What it holds | Example |
| --- | --- | --- | --- |
| `stb` | **Staatsblad** | Acts of parliament, orders in council and royal decrees, including the decrees that set when an act enters into force. Publication here is what makes them law. | `stb-2026-454` |
| `stcrt` | **Staatscourant** | The government gazette: ministerial regulations, decisions of agencies, notices and policy rules, and the *oproepingen* (official notices about people and firms, section 2). The largest national collection. | `stcrt-2026-24909-n1` |
| `trb` | **Tractatenblad** | Treaties: their text, signature, approval and entry into force for the Kingdom. | `trb-2026-134` |
| `kst` | **Kamerstukken** | Parliamentary papers: bills, explanatory memoranda, letters from ministers, motions and amendments, grouped in numbered dossiers (one dossier per bill or subject). | `kst-21501-02-3517` (dossier 21501-02, paper 3517) |
| `h-tk` | **Handelingen** | The verbatim record of the House of Representatives (Tweede Kamer), one publication per agenda item of a sitting. | `h-tk-20262027-13-1` |
| `ah-tk` | **Aanhangsel van de Handelingen** | Written questions from members of the House together with the government's answers. | `ah-tk-20262027-621` |
| `kv-tk` | **Kamervragen zonder antwoord** | Written questions as submitted, before the answer arrives. | `kv-tk-2026Z27218` |

These seven are the national scope decided for M1. Municipal, provincial and water-board
gazettes (`gmb`, `prb`, `wsb`) and joint-arrangement gazettes (`bgr`) are about three
quarters of the repository's daily volume (F18) and are out of scope; so are the other
national collections (`blg` attachments, `ag-tk` agendas, the older `ah`, `kv` and `nds`
series, and the Eerste Kamer's `-ek` collections). The allowlist is
`src/lawc/collectors/nl_op/collections.py`, not `source.toml`, because `source.toml`
accepts only the framework's keys.

| Term | Meaning |
| --- | --- |
| **Publication** | One numbered item in a collection: one identifier, one text. law-collector stores it as one work with one expression. |
| **Manifestation** | One file format of a publication: `xml`, `html`, `odt`, `pdf`, `metadata` (`metadata.xml`) and `metadataowms`. The collector reads `xml` and `metadata`. |
| **Item path** | Where a manifestation lives: `<collection>/<group>/<identifier>/<version>/<manifestation>`. The group is the year (`stb/2026`), the dossier number (`kst/21501-02`), the session year (`h-tk/20262027`) or `onopgemaakt`. |
| **Onopgemaakt** | "Unformatted": a provisional paper published as a PDF only, replaced by the formatted publication later. It has no XML, so the collector skips it. |
| **Event file** | One XML file per day listing every manifestation added (`Toegevoegd`) or removed (`Verwijderd`) in the repository that day. |

## 2. Access and rights

- **Interfaces.** Two official hosts, both through the [fetch layer](../fetch-layer.md)
  with the project's User-Agent:
  - `repository.officiele-overheidspublicaties.nl`: the daily event files and each
    publication's `xml` and `metadata` manifestations, under `/officielepublicaties/`.
  - `repository.overheid.nl`: the repository's SRU 2.0 search service (`/sru`), one
    record per publication with its metadata and the list of its manifestations.
    `zoekservice.overheid.nl`, which serves BWB's SRU, has no connection for these
    collections (it answers "Unsupported parameter value" for `x-connection=oep` and
    `officielepublicaties`), and `repository.officiele-overheidspublicaties.nl/sru`
    answers 404. Its host policy is stricter than the repository's: one request a second,
    one at a time, `Accept: application/xml`.
- **No HTML.** The collector never requests zoek.officielebekendmakingen.nl or any other
  web page. That host appears in the data only as the publication's public link.
- **robots.txt** says `Disallow: /` on `repository.officiele-overheidspublicaties.nl`
  (F10, as for [nl_bwb](nl-bwb.md)) and on `repository.overheid.nl` (`User-agent: *`,
  `Disallow: /`, read once on 2026-12-14), while the government's reuse handbook invites
  reuse. W19 asks Logius to confirm daily commercial harvesting in
  writing before the public launch; the build does not wait for it.
- **Licence.** Official publications carry no copyright (Auteurswet article 11) and are
  open data under CC0. Attribution text: "Bron: officielebekendmakingen.nl".
- **Takedown.** The publisher removes publications after the fact, mostly the
  machine-readable text of Staatscourant notices that name people, while the metadata
  and the PDF stay (F6). An event file reports it as the `xml` manifestation
  `Verwijderd`. Once the XML answers 404 or 410, the collector turns that into a
  withdrawal of the work, and the pipeline into a tombstone and one `withdrawn` event ([pipeline §7](../pipeline.md#7-withdrawals-and-tombstones)).
  If the publisher adds the text back, the work is collected and restored (section 3).
- **Personal data: the oproepingen.** *Oproepingen* are notices that the law requires to
  be published about named people and firms. In hand run 3 (2026-12-17) they were 153 of
  the 324 Staatscourant publications, and the courts' insolvency lists 21 more. The run
  met bailiffs' public notices to people with no
  known address, guardianship (curatele) and administration orders, calls to the
  creditors of an estate, divorce notices, courts' summonses of interested parties, and
  the courts' weekly lists of bankruptcies and debt-restructuring cases. Their text
  names private people, often with a date and place of birth or a last address. The
  owner decided on 2026-12-17 that they are collected and served like any other
  Staatscourant notice. Takedowns are honoured as for any notice: when the publisher
  removes such a notice's XML (F6), the next run tombstones the work (above). A
  follow-up on the GDPR position before the paid launch is logged by the coordinator.
  The repository's golden fixtures hold no real person's data (section 6).
- **`OVERHEIDop.persoonsgegevens`: stored, not served.** The metadata record of many
  oproepingen carries this entry: initials, prefix, surname and date of birth. It is
  stored three times: in the metadata manifestation's blob in Garage, in the staged
  item's document, and in `expression.source_metadata["record"]`. The API does not serve
  it: nothing in `src/lawc/api` reads `source_metadata` (checked 2026-12-17). The owner
  decided to keep it stored.

## 3. Finding changes: event files and SRU

A change shows up in up to two places, so the primary route reads both:

1. **Event files** (`officielepublicaties/_events/<YYYY-MM-DD>.xml`), for every day from
   the day of `since` to today (Amsterdam time), at most 31 days back. They name every
   manifestation added or removed, withdrawals included, with the time of each event.
2. **SRU day slices** on `repository.overheid.nl/sru`: one query per day,
   `c.product-area==officielepublicaties AND dt.modified==<day> AND (w.publicatienaam==...)`
   over the seven collections' publication names, 1,000 records a page. A record lists
   the publication's manifestations, so SRU says whether an XML exists. It also names
   publications whose metadata alone changed, which an event file shows only as a
   `metadata` event. SRU reports no deletions.

**Per publication**, the collector orders the events of all the days read by time and
keeps each manifestation's last action. Then:

| The `xml` manifestation... | Becomes |
| --- | --- |
| was last `Verwijderd` | a **withdrawal** of the work once a request for its XML, through the fetch layer, finds it absent: a 404 or 410 from the repository's host, or a redirect to that host's root that answers an empty 204 (see the quirk below). The event file wins over SRU, which is older. If the XML still answers 200 or 304 (a replacement caught between its `Verwijderd` and its `Toegevoegd`), the item is skipped as `withdrawal_unconfirmed`; any other answer skips it as `withdrawal_check_failed`. A skipped withdrawal is found again by the next run's overlap |
| was last `Toegevoegd` (a new publication, or one removed and added again) | a **document** reference. If a run inside a replacement's gap withdrew the work (its XML answered 404 between the `Verwijderd` and the `Toegevoegd`), the pipeline restores it when it publishes this document: the tombstone is lifted, the text is applied as usual, and one `added` event of scope `work` follows the `withdrawn` one ([pipeline §7](../pipeline.md#7-withdrawals-and-tombstones)). A publication the owner took down stays down |
| has no event, and SRU lists the publication with an XML | a **document** reference (a metadata-only change) |
| has no event, and SRU lists none, or lists one without an XML | skipped as `no_xml` (an onopgemaakt paper, or a publication whose text was withdrawn earlier) |

Publications of other collections are skipped before any of that. Every skipped
publication is counted once per discovery in the Prometheus counter
`lawc_collector_skipped_items_total{source="nl_op", reason, collection}`:

- `reason="decentralised_collection"` for `gmb`, `prb`, `wsb` and `bgr`;
- `reason="out_of_scope_collection"` for the other national collections;
- `reason="no_xml"` for an in-scope publication without an XML;
- `reason="withdrawal_unconfirmed"` for a `Verwijderd` whose XML is still served;
- `reason="withdrawal_check_failed"` for a `Verwijderd` whose XML check found it
  neither absent nor served: a server error, a rate limit, a redirect to a page other
  than the host root, a network error or timeout after the fetch layer's retries, or a
  403. A 403 is `blocked`, so the fetch layer asks
  the host nothing more in that run and the withdrawals checked after it are counted
  here too.

`collection` is the collection's code for the codes listed in `collections.py`, and
`other` for any code it does not know, so the label set stays small and fixed.

A document reference carries the XML's URL on the repository host, the identifier as
both the work's and the expression's native id, and in `hints` the collection, the
group and the version. Withdrawals name the work alone.

**Quirks.**

- **Two files per publication.** The XML holds the text but only a pointer to its
  metadata. So `fetch` downloads the `metadata` manifestation as well, reads its
  `<metadata name scheme content>` entries, and passes them to `parse` in the reference's
  `hints["metadata"]`. The raw snapshot is the XML, byte for byte; the metadata file is
  stored by the fetch layer like any other download.
- **A day without an event file** is treated as nl_bwb does: a `404`, or a redirect to
  the repository root (which answers `204`), means no events that day.
- **A missing file answers with a redirect, never a 404.** A removed publication's XML
  answers `301` to the host root, which answers `204`; an identifier that never existed
  answers the same, and a live XML answers `200` directly (2026-12-24, W45). So a
  withdrawal is confirmed by the same test as a missing event file. A redirect to any
  other page or host, or a root that answers anything but its empty `204` (an error,
  a refusal, a page), leaves the question open, and for an event file breaks the route. A removal takes the text manifestations (`xml`, `html`,
  `odt`) and keeps the `pdf` and the metadata, which is removed and added again: SRU
  still lists the publication, without an XML.
- **Events in a file are not in time order**, and a publication can be removed and added
  again within minutes (on 2026-12-11, 100 national publications: mostly written
  questions and answers whose formatted version replaced the provisional one). The
  last action by time decides.

## 4. Routes and backfill

`lawc run nl_op --route <name>` picks one; self-healing switches to the next when one
breaks.

| Route | Signals | Use |
| --- | --- | --- |
| `events` (primary) | event files and SRU day slices | every day |
| `sru` | SRU day slices only | when the event files are missing or broken. It finds new and changed publications but **no withdrawals**: they wait until the `events` route works again. Also the backfill route |
| `event-files` | event files only | when SRU is down. It misses a change to the metadata alone, and reads at most 31 days back |

**When a host is down** ([health §6](../health.md#6-triage)):

- **SRU** (`repository.overheid.nl`): after one failed retry, the source runs on
  `event-files`. `sru` is skipped, since it needs the same host. The start of the next
  `events` run does not move, so it reads the SRU days the fallback missed.
- **The file host** (`repository.officiele-overheidspublicaties.nl`): no fallback. Every
  route downloads its documents there, so `events` is retried until its retries are spent.
- **An SRU outage of about a month:** once the last `events` run is more than 29 days old,
  its window with the overlap passes the 31 days of `event-files`, which is then skipped.
  `events` is only retried until SRU is back. It then reads every missed day from SRU, but
  withdrawals only from the last 31 days of event files.

**Day slices, never deep offsets.** Each SRU query covers one day. A weekday's national
slice holds about 700 records (728 on 2026-12-11), so it fits in one page of 1,000. A
slice of up to 5,000 records is read page by page. When a day holds more than 5,000, the
collector queries it once per collection instead of paging deeper; a single collection
above 5,000 on one day, which has not been seen, is paged and logged as a warning.

**Backfill.** `lawc backfill nl_op --from D1 --to D2` runs the `sru` slices for every day
in the window. It selects publications by the day they were **last modified**, not by
their publication date, so the union of all days from the first publication to today
holds every publication exactly once (one modified while the backfill runs moves to a
later day, which the daily runs cover). Each day costs one SRU request per 1,000
records, then two downloads per publication (about 430 on a weekday): a year is roughly 110,000
publications and 30 hours at the repository's two requests a second.

**Old publications in a recent window.** Because the slices filter on `dt.modified`, a
backfill window also returns old publications whose record changed in it. The query is
`signals.day_query` (`c.product-area==officielepublicaties AND dt.modified==<day> AND
(...)`, `src/lawc/collectors/nl_op/signals.py`), which `NlOpCollector.backfill` runs for
every day of the window (`collector.py`). Run 20, a backfill of 2026-06-16 to 2026-12-21,
returned `kv-tk-2011Z11755` (a written question published 2011-06-06, per its metadata
record), `stcrt-2019-66458` and its rectification `stcrt-2019-66458-n1` (published
2021-08-12, per its record), `stcrt-2022-34971` and `stcrt-2025-9836`. Each was modified in the window, not
published in it. Such a file can be in an older format: here the SDU transitie schema and
a DTD (§5). Each one is a normal document of its collection, published under its own
`DCTERMS.available` date.

Run a backfill of at least the last two parliamentary years **before** enabling the
daily schedule (section 4.1 records the one that ran). The pipeline's hold rule measures a run's
changed and withdrawn works against the works already published
([pipeline §2](../pipeline.md#2-verdicts)). With a small collection, one day's
replacements and withdrawals of works already collected are a large share of it, and the
run is held.

`lawc discover nl_op --date D [--route R]` runs discovery alone through the real fetch
layer: it reads the event files and SRU slices, prints every reference and the counts,
and downloads no publication.

### 4.1 The backfill and the switch-on

**The backfill** ran in four windows of `dt.modified` days, newest first, after a probe of
one day (run 19, 2026-12-17: 315 publications, published). Each window was quarantined
at first by formats the parser did not read yet. W40 and W43 taught them, and
`lawc reparse` read each window again from its stored raw files, with no request to the
repository. Each re-read was publishable and published itself:

| Window | Backfill run | Re-read | Documents | New works | Refused | Works after |
| --- | --- | --- | --- | --- | --- | --- |
| 2026-06-16 to 2026-12-21 | 20 | 26 | 23,869 | 23,554 (6 corrections of run 19's) | 14 | 23,869 |
| 2025-12-16 to 2026-06-15 | 21 | 27 | 16,829 | 16,829 | 33 | 40,698 |
| 2025-06-16 to 2025-12-15 | 22 | 28 | 18,258 | 18,258 | 39 | 58,956 |
| 2024-09-17 to 2025-06-15 | 25 | 29 | 27,972 | 27,972 | 8 | 86,928 |

The refused files show removed words in place, which the reader has read since 2 January 2027
(W87), except for one editing-tool export (section 5). None of the re-reads changed a version already published or met an
undeclared schema. The windows hold no withdrawals: the backfill reads SRU only. Five
publications whose download failed (2 in window 3, 3 in window 4) are not collected; a
daily run picks one up when its record changes again.

**The catch-up run.** The schedule takes its first `since` from the last publishable run
that is not a backfill, less `overlap_hours`; with none it reads only
`initial_lookback_days` (2). Every publishable run so far was a backfill or a re-read
(kind `backfill`), so a first scheduled run would have missed what changed from
2026-12-22 to two days before it, withdrawals included. So a hand run read from the
backfill's last day, `lawc run nl_op --since 2026-12-21T00:00:00+01:00`:

- Run 31 (route `events`, 2026-12-24 09:39 CET) failed in discovery: the repository's SRU
  answered `504` to the 2026-12-23 slice after the fetch layer's retries. It staged
  nothing.
- Run 32 (route `event-files`, 10:45 to 11:11 CET), with SRU still answering `500`, read
  the event files from 2026-12-21: 1,250 documents, 1,249 parsed and 1 refused (a
  `wijzigactie="verwijder"`), no undeclared schema. It published 811 new works, 394
  unchanged and 44 metadata updates, with no change to a published version: 87,739 works.
- **Blind spot.** The `event-files` route misses a change to the metadata alone (section
  4). The first scheduled run reads SRU from 2026-12-22 10:45 CET, so such a change
  between 2026-12-21 00:00 and then is not collected until the record changes again.
- **Withdrawals not applied.** The event files listed 298 Staatscourant publications as
  last `Verwijderd`, 274 of them in the collection. Each one's XML redirected to the host
  root, which answered `204`. The withdrawal check then confirmed only a 404 or 410, so
  none was withdrawn. W45 confirms that answer (section 3). A hand run from 2026-12-21
  after its release applies them, within the event files' 31 days.

**The switch-on.** `enabled = true` from 2026-12-24, so the worker runs `events` at 06:45
Amsterdam time every day. The first scheduled run, on 2026-12-25, reads from run 32's
start less 48 hours: 2026-12-22 10:45 CET.

**The stale alert.** The last-good gauge is restored at worker start, for enabled
sources only, from the finish of the latest publishable run of any kind: run 32's,
2026-12-24 11:11 CET. `law-collector: source stale` fires 36 hours later, at 23:11 CET on
2026-12-25, after the first scheduled run at 06:45 CET.

### 4.2 Collecting named publications

For a few publications that are missing, name them in place of a window:

```bash
lawc backfill nl_op --route sru --works stcrt-2026-46054 [<identifier> ...]
```

- **The list:** 1 to 100 identifiers. A malformed one or a longer list is refused before anything is written. The run's
  `run started` log line and its `stats.works` hold the list.
- **What it asks:** SRU once per publication, by `dt.identifier` (recorded on 2027-01-02), then its XML and its metadata.
  Nothing else is discovered, and nothing is withdrawn.
- **A publication that cannot be collected** fails the run before the first download. The error names each one with its
  reason: `unknown` (SRU has no record of it), `no_xml`, or a collection that is out of scope.
- **The verdict** follows the ordinary rules ([health §3](../health.md#3-checks-and-the-order-of-the-rules)). New
  publications count as no change, so such a run is published at once when the health checks pass. In a run of a few
  publications one that cannot be read quarantines the run.
- **The daily run** starts where it would have without this run, and `lawc reparse` refuses a run of named publications, as
  for [eu_cellar](eu-cellar.md#43-collecting-named-works-w51).

### 4.3 Correcting published documents

`lawc reparse nl_op --expressions FILE` reads published publications again from their stored files, with no request to
the publisher, as a run that is always held ([collectors §6.4](../collectors.md#64-correcting-published-documents-lawc-reparse---expressions)).
FILE holds one identifier a line.

- **The reference comes from the stored metadata record** (`metadata.xml`). Its URL names the collection, the group and the
  version, which the identifier alone does not.
- **Only the text changes,** with `marked_changes`. The title and every other field keep their published value.
- **A publication whose metadata record was replaced after the run that published it** is refused by name before anything is
  written. Take it off the list, and collect it again by name (section 4.2).

## 5. From a publication to a document

The parser (`publication.py`) reads the XML with the standard library's parser (no
DOCTYPE or ENTITY, as for BWB). The one exception is a single DOCTYPE, removed before
parsing (see "One DTD" below). The root must be `<officiele-publicatie>`; its first
child that is not `metadata` or the masthead `kop` is the body (`<staatsblad>`,
`<staatscourant>`, `<kamerstuk>`, `<handelingen>`, `<kamervragen>`, `<tractatenblad>`).
Two other roots are read: a STOP delivery (below) and the pre-2009 SDU markup, `<stcart>`
and `<staatsbl>` (below). One more is named and refused: an editing-tool export,
`<tan:document>` (below).

**Work.**

| Field | From |
| --- | --- |
| `native_id` | the identifier (`DC.identifier`, which must match the reference) |
| `type` | the collection: `staatsblad`, `staatscourant`, `tractatenblad`, `kamerstuk`, `handelingen`, `aanhangsel` or `kamervragen` |
| aliases | `op:<identifier>`; for a Kamerstuk also `kamerstuk:<dossier>-<number>` (`kamerstuk:21501-02-3517`) |
| `metadata` | `collection`, `publication_name`, `document_types` (each `DC.type` by scheme, such as `OVERHEIDop.KamerstukTypen: Motie`), and where present `dossier`, `dossier_title`, `vraagnummer`, `vergaderjaar`, `verdragnummer`, `requires` |

A dossier number, a question number (`2026Z22540` is on the question and on its answer)
and a treaty number are shared by several publications, and an alias names one work
([data model](../data-model.md)), so they are work metadata, not aliases.

**Expression.**

| Field | From |
| --- | --- |
| `native_id` | the identifier, so a republication updates the same row |
| `language` | `DCTERMS.language` (`nl`) |
| `title` | `DC.title` |
| `published_on`, `valid_from` | `DCTERMS.available`, the day the publication appeared, else `DCTERMS.issued` |
| `valid_to` | none: a publication is never superseded, only withdrawn |
| `gazette_ref` | the identifier |
| `source_declared` | false: the source states a publication date, not a validity period |
| `authoritative` | true for the three gazettes, the Staatsblad, the Staatscourant and the Tractatenblad, when published on or after 1 July 2009, and false before it; false for the parliamentary papers, the Kamerstukken, Handelingen, Aanhangsel and Kamervragen (below) |
| `authentic_url` | `https://zoek.officielebekendmakingen.nl/<identifier>.html` (a link, never requested) |
| `schema_version` | the name of what the file declares, one of the versions below; for a file that declares none, the name of its kind (`op-undeclared/stcrt-insolventies` for an insolvency list, `op-sdu/staatsbl/axml_1.8` for a pre-2009 Staatsblad file) |
| `metadata` | `issued`, `available`, `group`, `version`, `document_status` (`Onopgemaakt`, `Opgemaakt na onopgemaakt`), and `record`: every metadata entry as `[name, scheme, content]` |
| `source_format` | `op-xml`, or `stop-xml` for a STOP delivery |

**Which publications are authoritative.** The API's `authoritative` says whether the
source states that the text has legal force ([API §6](../api.md#6-provenance)), so it
follows what the publication is, not where it appears:

- **The gazettes: true from 1 July 2009.** Under the Constitution an act and an order in council bind
  only once promulgated (Grondwet art. 88 and 89), and the Bekendmakingswet names the
  Staatsblad and the Staatscourant as where that happens. Since 1 July 2009, when the
  Wet elektronische bekendmaking amended the Bekendmakingswet, both are issued
  electronically, and the electronic edition on officielebekendmakingen.nl is the
  authentic, legally binding one; paper is no longer the official edition. The
  Tractatenblad, where treaties are published under the Rijkswet goedkeuring en
  bekendmaking verdragen, went electronic on the same terms on the same date. A gazette
  publication from before that date is false: its paper edition was the authentic one,
  and the repository's XML of it is a later rendering (the owner's decision, John,
  2026-12-24). The publication date decides (`published_on`, from `DCTERMS.available` or
  `DCTERMS.issued`), not when the file was fetched: `ELECTRONIC_AUTHENTIC_FROM` in
  `publication.py`.
- **The parliamentary papers: false.** Kamerstukken, Handelingen, the Aanhangsel and
  Kamervragen are the States General's own record of their work: bills as introduced,
  explanatory memoranda, motions, the verbatim debates and written questions. They are
  published on the same site, but the Bekendmakingswet does not make them a means of
  promulgation, and they promulgate nothing: a bill in a Kamerstuk becomes law only when
  the act is published in the Staatsblad. The record is official, but it has no legal
  force of its own.

These sources were cited from the statutes' names and their 2009 amendment, not
re-read for this change; check the article numbers on wetten.overheid.nl (the
Bekendmakingswet is `BWBR0004287`) before quoting them to a customer. The rule is
`AUTHORITATIVE_COLLECTIONS` in `publication.py`. Either way, the API's copy is the XML
rendering; `authentic_url` names the publication on officielebekendmakingen.nl.

**Provisions.** Gazette publications have no articles in the BWB sense, so the parser
uses the structure each one has:

- **Units.** Each outermost `artikel` (an article of an act or regulation), `divisie` (a
  numbered section, as in a treaty publication), `vraag` and `antwoord` (a question and
  its answer) and `spreekbeurt` (one speaker's turn in the Handelingen) is one provision.
  `number` comes from its `kop/nr` or `nr` (`1`, `A`, `Vraag 3` gives `3`), `heading` from
  `kop/titel` (with the label, for "Enig artikel"). The path is `<tag>-<number>`, or
  `<tag>@<position>` when the number is missing or repeats.
- **Text around the units** (the preamble and closing of an act, the heading of a
  question set, the whole text of a letter or notice) becomes numbered blocks, `tekst-1`,
  `tekst-2` and so on, in document order. A publication without units, such as a motion,
  a Staatscourant notice or a short Handelingen item, is one provision, `tekst-1`.

Text is one line per paragraph, list item, table row, heading or name line. Inline
markup (emphasis, references, names, dates) continues the line; a list item or note
keeps its number in front; table cells are joined with ` | `, each at the place of its
column, so an empty cell stays empty (W87, below). Rows without text are left out.
Footnotes are taken out of the running text and follow the provision's text as
`noot <n>: <text>`. A unit with a heading but no text (an article marked "Vervallen")
keeps the heading as its text, and a unit with neither is left out, so no provision has
blank text. A publication with no text at all is refused (`ParseError`) rather than
published as an empty work. In the seven recorded publications no unit or block was
empty; how often a whole publication has no text is not yet measured, and the backfill's
parse failures will show it (a rate above 5% quarantines a run).

**Long provisions are kept whole.** Only the outermost `divisie` is a unit, so a budget
memorandum (memorie van toelichting) gives a few very long provisions. Its part B, the
explanation of every budget article, holds about 160 nested sections and 160 tables, and
becomes one provision of up to 954,211 characters (kst-37020-XII-2). In backfill run 20,
23 files have a provision over 100,000 characters and 5 have one over 500,000. They are
accepted as real text (W40). Postgres' `tsvector` holds them: the largest is about
218 KB, under the 1 MB limit. Word positions above 16,383 are clamped, though, so phrase
search weakens deep inside such a provision. Splitting a large outermost `divisie` into its
child divisies would change the provision model across nl_op, with its own review of
every expected file. That is a possible follow-up, not done.

**Schema versions.** `declared_schema_version` reads what a file declares from its first
bytes: the `noNamespaceSchemaLocation` of an `officiele-publicatie` file (either quote
style, spaces around `=` allowed), or for a STOP
delivery its two versions (below). It never returns null: a file that declares nothing is
named too (below), so every file is counted. A name `source.toml` does not list is
counted as schema drift, which quarantines the run (W10), and `parse` refuses the file.
`source.toml` lists nineteen, named by `schema_from_location`, `stop.py` and the rules for
files that declare nothing, grouped there by kind (XSD, STOP, SDU, none), so a new one is
one line in its group. It also lists one name under `refused_schema_versions`: a shape
nl_op names only to refuse it, so its file is a parse failure, not drift
([collectors §2](../collectors.md#2-a-source-package)):

| Version | Declared as | What uses it | In run 3 |
| --- | --- | --- | --- |
| `op-consolidated/op-consolidated_2014-05-15` | `.../op-consolidated/op-consolidated_2014-05-15/xsd/...` | most publications of every collection | 431 |
| `OP/2020-10-12` | `.../OP/2020-10-12/xsd/OP.xsd` | Handelingen (recorded 2026-12-14) | 0 |
| `OP/2012-04-13` | `.../OP/2012-04-13/xsd/op-xsd-2012-04-13.xsd` | the budget papers: the Miljoenennota, each chapter's bill and memorandum (37020, Prinsjesdag 2027), and the Najaarsnota with each chapter's supplementary budget (37060) | 0 (backfill run 20: 104) |
| `oproepingen_schema_hoofdstroom/2014-04-22` | the bare file name `oproepingen_schema_2014-04-22_hoofdstroom.xsd` | oproepingen: bailiffs' notices | 85 |
| `oproepingen_schema_hoofdstroom/2014-04-28` | the bare file name `oproepingen_schema_2014-04-28_hoofdstroom.xsd` (48), or its repository URL `.../oproepingen_schema_hoofdstroom/2014-04-28/xsd/oproepingen_schema_2014-04-28_hoofdstroom.xsd` (20) | oproepingen: courts, estates, the tax authorities' notices | 68 |
| `op-xsd/2012-1` | `http://technische-documentatie.oep.overheid.nl/schema/op-xsd-2012-1` | older Handelingen items (sittings of 2019 to 2024) | 0 (run 21: 58) |
| `op-xsd/2012-2` | `http://technische-documentatie.oep.overheid.nl/schema/op-xsd-2012-2` | royal honours | 2 |
| `op-xsd/2012-3` | `.../schema/op-xsd-2012-3` | agencies' and ministries' notices of permit applications, permits and reports under the Omgevingswet | 37 |
| `op-xsd-transitie/2014-05-15` | `http://schema.sdu.nl/schemas/koop/xsd/op-xsd-transitie/extern/2014-05-15/op-xsd-2014-05-15.xsd`, or the same path on `schema.acceptatie.sdu.nl` | older Staatscourant `circulaire` and `regeling` files (2019 to 2026) | 0 (run 20: 7; run 21: 4) |
| `stop-uitlevering/1.2.0/Kennisgeving-1.3.0` | STOP delivery 1.2.0 around a `<Kennisgeving schemaversie="1.3.0">` | LVBB notices of environmental decisions (here three nature-protection decisions) | 3 |
| `stop-uitlevering/1.2.0/Kennisgeving` | STOP delivery 1.2.0 around a `<Kennisgeving>` without a version | the same notices (a ministry's draft project decision open for comment) | 0 (run 20: 8) |
| `stop-uitlevering/1.2.0/BesluitKlassiek` | STOP delivery 1.2.0 around a `<BesluitKlassiek>`, which carries no version | LVBB ministerial regulations | 1 |
| `stop-uitlevering/1.2.0/BesluitCompact` | STOP delivery 1.2.0 around a `<BesluitCompact>`, which carries no version | LVBB decisions such as a ministry's draft project decision under the Omgevingswet | 0 (the backfill probe of 2026-12-17: 1) |
| `stop-uitlevering/1.2.0/BesluitCompact-1.3.0` | STOP delivery 1.2.0 around a `<BesluitCompact schemaversie="1.3.0">` | Natura 2000 designation decisions (aanwijzingsbesluiten) | 0 (run 20: 13) |
| `op-dtd/offpublicatie-1.0` | no XSD: the DOCTYPE with public id `-//Overheid//Officiele publicaties 1.0//NL` and system id `http://standaarden.overheid.nl/op/dtd/offpublicatie.dtd` (below) | a 2011 written question | 0 (run 20: 1) |
| `op-sdu/stcart/1.5` | nothing: the root `<stcart>` and `frontm/versie/@dtd` 1.5 (below) | a pre-2009 Staatscourant article | 0 (run 21: 1) |
| `op-sdu/staatsbl/axml_1.8` | nothing: the root `<staatsbl>` and `frontm/versie/@dtd` axml_1.8 (below) | a pre-2009 Staatsblad issue | 0 (run 25: 1) |
| `op-undeclared/stcrt-insolventies` | nothing: recognised by its metadata (below) | the courts' insolvency lists | 21 |
| `op-undeclared/officiele-publicatie` | nothing: any other `<officiele-publicatie>` (below) | a 2025 municipal notice in the op-consolidated vocabulary | 0 (run 22: 1) |
| `op-refused/tangelo-document` (refused) | nothing: the root `document` in the `http://www.tangelo.nl` namespace (below) | a budget paper exported from a ministry's editing tool | 0 (run 25: 1) |

The bare file names are how the repository names the same XSD files, so they and the URL
give one version. The oproepingen and 2012 schemas use the elements of the 2014 schema
(`zakelijke-mededeling`, `circulaire`, `al`, `lijst`, `table`, `illustratie`), so the
parser needed no change for them; only the list in `source.toml` did. The same holds for
run 20's `OP/2012-04-13` and transitie files, with two small changes: `inf` (a subscript,
as in `CO<inf>2</inf>`) now continues its line, and `schema_from_location` knows SDU's
`<name>/extern/<date>/<file>.xsd` shape, so that URL is named `op-xsd-transitie/2014-05-15`
rather than kept whole. One file of run 21 declares the same path on
`schema.acceptatie.sdu.nl`, an SDU test-host URL found in a published file; the same rule
names it `op-xsd-transitie/2014-05-15`. Run 21's `op-xsd/2012-1` Handelingen items use
the `handelingen` elements of `OP/2020-10-12`, so for them only the list changed.

**One DTD.** `kv-tk-2011Z11755`, a written question of 2011 in the op-consolidated
vocabulary, declares a DTD instead of an XSD:
`<!DOCTYPE officiele-publicatie PUBLIC "-//Overheid//Officiele publicaties 1.0//NL"
"http://standaarden.overheid.nl/op/dtd/offpublicatie.dtd"[]>`. nl_op accepts exactly
that declaration and names the file `op-dtd/offpublicatie-1.0`, after the DTD's file
and the version in its public id. The shared reader's hardening is unchanged:

- `publication.without_dtd` removes the declaration only when it matches `DTD_DOCTYPE`
  byte for byte (that public id and that system id). It must close at once (`>`) or
  after an empty internal subset (`[]>`), and sit in the prolog: after an optional BOM,
  XML declaration and whitespace, before anything else.
- The rest of the file goes to `nl_bwb/_xml.read_xml` unchanged, and that reader is not
  modified. It still refuses any other DOCTYPE and any ENTITY anywhere in a file in an
  ASCII-compatible encoding. (Its byte search misses a UTF-16 body, a gap of the shared
  reader that predates W40; the follow-up "Refuse DOCTYPE and ENTITY in the shared XML
  reader at the parser" is filed to close it.) So these are all refused: that DOCTYPE with a non-empty internal subset or an entity in
  it, a second declaration after it, any other public or system id, a DOCTYPE after a
  comment, an external entity (XXE) and a billion-laughs payload
  (`test_op_run20_formats.py`).
- The DTD is never read, resolved or requested.
- A file with the accepted declaration followed by another one is still named
  `op-dtd/offpublicatie-1.0` when its schema is sniffed, and is then refused when parsed.
  It counts as a parse failure, not as drift, so it never publishes.

Older files resurface whenever their record is modified (§4), so later windows may bring
more of them. Any other DTD shape is drift and needs its own decision.

**No declared schema.** The courts' weekly insolvency lists ("Faillissementen,
surseances en schuldsaneringen", one per court, 21 in run 3) are `officiele-publicatie`
files with no `noNamespaceSchemaLocation`. A file is named
`op-undeclared/stcrt-insolventies` (listed in `source.toml`), and parsed, when all of
these hold:

- its root is `<officiele-publicatie>`, read from the first 4096 bytes: after a BOM, only
  whitespace, processing instructions and comments may precede it, so a root name in a
  comment, a CDATA section or text is never taken for the real one;
- its collection is `stcrt`;
- it has at least one `DC.type` of scheme `OVERHEIDop.Rubriek`, and every one of them is
  "faillissement, surseance van betaling of schuldsanering". The rule is not the first
  or the last entry: a list that also carries another rubriek is a new shape;
- it has an `OVERHEIDop.configuratie` under the master configuration
  `MC-OEP-StcrtOprofJurKenFail-Web`;
- its root start tag closes within the first 4096 bytes and carries no schema location in
  any form (W43; `parse` checks the same).

These hold for exactly those 21 of run 3's 648 files. Each top-level `divisie` of an
insolvency list (a kind of decision: bankruptcies declared, ended, debt
restructurings...) is a provision, `divisie@<n>`, headed by its title.

Run 22 brought another `officiele-publicatie` with no declaration: `stcrt-2025-33221`, a
municipality's 2025 notice in the op-consolidated vocabulary (a comment in it reads
`modified: 2013-03-15`). Since W43 such a file is named
`op-undeclared/officiele-publicatie` (listed) and parsed by the same reader, when its
first element is `<officiele-publicatie>`, its collection is `stcrt`, its start tag
closes within the first 4096 bytes and carries no schema location in any form, it has a
metadata record, and it is no part of an insolvency list. The insolvency rule comes first. The rest
stays narrow; these are named `<none>`:

- a file of the same shape in any other collection (a Kamerstuk, a Staatsblad file...):
  only the Staatscourant has brought one; `parse` refuses it ("only a Staatscourant
  publication may");

- a file that is partly an insolvency list: an insolvency rubriek or the insolvency
  configuration, but not the whole rule above (a list the repository changed or broke);
  `parse` refuses it ("partly a Staatscourant insolvency list");
- a body whose first element is something else, and a body that is not XML (an HTML
  error page, other XML, the body without its root, another root); `parse` refuses it
  ("not an officiele-publicatie" or "not well-formed");
- a file with a DOCTYPE other than the accepted one, or an ENTITY: it does not declare
  "nothing", and `read_xml` refuses it.

The run counts `<none>` as drift and quarantines, so a list the repository breaks cannot
fail every run below the 5% failure limit unnoticed, and a format change that drops the
declaration from another root is never accepted silently. (The run service ignores a
null name, which is why the collector never returns one.)

**The pre-2009 SDU markup.** Before the officiële-publicaties XML of 2009, SDU marked up
the gazettes in its own vocabulary, and files of that time resurface when their record is
modified (§4). Two roots came back: a 2008 Staatscourant article with root `<stcart>`
(run 21), and `stb-2006-390` (run 25), a Staatsblad issue with root `<staatsbl>`. They
declare no schema, but name their DTD version in `frontm/versie/@dtd`; the root and that
version name them `op-sdu/stcart/1.5` and `op-sdu/staatsbl/axml_1.8` (listed), with
rule C's gates (an un-namespaced root whose start tag closes within the first 4096 bytes
and carries no schema location in any form), else `<none>`:

- `op-sdu/stcart/1.5` only in the `stcrt` collection, with `dtd="1.5"`;
- `op-sdu/staatsbl/axml_1.8` only in the `stb` collection, with `dtd="axml_1.8"`;
- the `versie` is the first one, within the first 4096 bytes, with no comment, processing
  instruction, CDATA section or namespace declaration before it. Another version, or none,
  is `<none>`: it may name its elements otherwise (an article not called `art` would
  become a text block).

`parse` checks the same and refuses the rest. The names are the old short names of the
vocabulary the parser reads, so `sdu.py` renames the few that differ and the same builder
makes the provisions:

- `art`, and `wart` (an article that amends other acts), become `artikel` units:
  `artikel-<n>` from `kop/nr`, with their `lid` members numbered by `nr` (`1. ...`);
- the front matter (`intitule`, `aanhef`; for an article the ministry `mincodes` and the
  `titel`) and the back matter (closing formula, signature, issue line, annexes,
  explanatory note) become `tekst` blocks before and after the articles;
- `tuskop` is a heading line, `al` a paragraph, and `witreg` (a blank line) gives no
  line; `soort` (in the intitule) and `grslag` (a legal basis cited in the preamble)
  continue their line; CALS tables read as before;
- the masthead `kop`, the DTD version `versie`, the issue data (`stcgeg`, `stb`,
  `ordernr`, `artcode`) and the issue line's date parts (`uitdag`, `uitmaand`, `uitjaar`,
  which repeat the line) are left out.

Both were published before 1 July 2009, so they are not authoritative (above).

**An editing-tool export is refused.** Run 25 also brought `kst-36625-1`, the Najaarsnota
2024, as exported from a ministry's editing tool: root `document` in the
`http://www.tangelo.nl` namespace, HTML-like content (`section`, `h1`, `p`) and 70 tables
of `tr`/`td`, not CALS. The owner chose to name it and not read it: teaching it would
take a second table reader for one file. A file whose root is `document` in that
namespace (by prefix or as the default namespace, bound in the root's own start tag) is named `op-refused/tangelo-document`,
listed under `refused_schema_versions`, and `parse` refuses it ("an editing-tool export,
not the publication markup: not read"). It counts as a parse failure, so a run judges it
against the 5% parse-failure limit (run 25: 9 of about 27,980 files), not as drift.

**STOP.** A Staatscourant publication made through the LVBB, the national facility for
Omgevingswet decisions and ministerial regulations, is delivered in STOP (Standaard
Officiële Publicaties), not as an `officiele-publicatie` file. Its root
`<OfficielePublicatie schemaversie="1.2.0">` holds IMOP metadata and a text
(`<tekst:OfficielePublicatie>`: the masthead `Bladaanduiding` and a `Kennisgeving`,
`BesluitKlassiek`, `BesluitCompact` or the like). `stop.py` renames the text elements to
their `officiele-publicatie` counterparts (`Artikel` and `WijzigArtikel` to `artikel`,
`Kop`, `Nummer`, `Opschrift`, `Lid`, `Al`, `Lijst`, `Li`, `Noot`, `ExtRef`...) and leaves
out the masthead; the same builder makes the provisions. Inline elements (`i`, `b`,
`strong`, the references) continue their line. So a regulation's articles are units
(`artikel-I`, `artikel-II`) between the preamble and the closing with its explanatory
note, and a notice is one block. The work and expression come from the metadata record
as for any publication; `source_format` is `stop-xml`.

A `BesluitKlassiek` wraps the decision in a `RegelingKlassiek`; a `BesluitCompact` holds
its parts directly: `RegelingOpschrift`, `Aanhef`, `Lichaam`, `Sluiting`, then the annex
(`WijzigBijlage`) and the motivation (`Motivering`). The renaming does not depend on the
text model, so both read the same way, and the decision's articles are units
(`artikel-1`, `artikel-2`). What follows the closing depends on the annex:

- **A free-text annex** (`RegelingVrijetekst`, as in `stcrt-2026-45465`, where it holds
  the project decision itself): the closing, the annex and the motivation form one block
  after the articles, as the explanatory note of a `BesluitKlassiek` does. A STOP
  `Divisie` is not a unit, so their sections stay lines in that block.
- **An annex that carries a regulation with articles** (an amendment decision): each of
  its `Artikel` elements is a unit, so the block ends at the annex's first article and
  the motivation starts a new one. An article whose number repeats one already taken
  (the decision's own `Artikel 1`) is keyed by its position: `tekst-1`, `artikel-1`,
  `artikel-2`, `tekst-2` (the closing and the annex heading), `artikel@3`, `artikel@4`,
  `artikel-3`, `tekst-3` (the motivation). An invented file pins this. Backfill run 20
  brought nine real ones (`BesluitCompact-1.3.0` Natura 2000 decisions). Their
  numbers do not collide: `tekst-1`, `artikel-I` to `artikel-III`, `tekst-2`, the annex's
  `artikel-1` to `artikel-n`, `tekst-3` (the `stcrt_stop_compact_1_3` fixture).

A STOP file has two layers, and both are in its name,
`stop-uitlevering/<delivery>/<text model>`: the delivery's `schemaversie`, then the text
model, which is the gazette's first element after the masthead, with its own
`schemaversie` when it has one. Run 3's notices are `Kennisgeving` 1.3.0, and its
regulation's `BesluitKlassiek` carries no version. `BesluitCompact` came next: one file
of it quarantined the backfill probe of 2026-12-17, and since W39 it is listed. Backfill
run 20 brought `BesluitCompact` 1.3.0 and a `Kennisgeving` with no version, both listed
since W40. A missing layer is `<none>`. So a new delivery version, a new version of a text model and a new
text model (a `Rectificatie`, say) are each drift. The sniff reads a STOP file whole,
because the text model comes after metadata of any length.

**A change shown in place keeps both texts (W87).** A STOP publication can change a law by
showing it with the old words crossed out and the new ones underlined (renvooi). The act
itself then says only "wordt op de aangegeven wijze gewijzigd", so the marks are the change.
The text keeps the old and the new words, between signs: `Richtlijn [-79-]{+2009+}` (the
owner's choice, 2 January 2027; the [mockup](../../brand/design-system/mockups/270102-removed-text-in-amendments/README.md)
has the other options). `marks.py` writes them and `lawc/marked_text.py` defines them.

| In the file | In our text |
| --- | --- |
| `VerwijderdeTekst`, or an element with `wijzigactie="verwijder"` | `[-removed-]` |
| `NieuweTekst`, or an element with `wijzigactie="voegtoe"` | `{+new+}` |
| a section in `<Verwijder>`, which has no marks inside | `[-removed-]`, but for its letter and instruction (`Nummer`, `Wat`) |
| a section in `<VoegToe>`, which has no marks inside | `{+new+}`, but for its letter and instruction |
| `wijzigactie="nieuweContainer"` or `"verwijderContainer"` | no sign: only the frame around the text is new or removed |
| any other `wijzigactie`, or new words inside a removed element | refused |

- **The innermost mark counts,** so pairs never nest: a new list can hold words that were removed.
- **One pair goes around all words of one kind that follow each other,** also over lines and over the cells of a row
  (`[-A050 | Smient-]`). No sign stands beside a space, a line end or a separator on its inner side.
- **Numbers and headings have signs too.** An article whose number changes has `number` `[-1-]{+2+}` and the path of its
  new number. A removed article gets its path from its position (`artikel@2`), so its number stays free.
- **The version says so:** `marked_changes: true` in the expression's metadata and in the API ([API §7.2](../api.md)). Only
  there do the signs mean anything. Another text can have such characters by itself, and keeps them.
- **A marked publication with a sign of its own is refused,** with the words around it. None of the 94 has one. The finished
  text is asked, after the invisible characters are gone that publishing drops, and its signs must read back as they were meant.
- **A change of only a space or a `|` has no sign.**
- **Search** finds such a text by its old words and by its new ones, also by a phrase that runs over a mark
  ([API §7.8](../api.md#78-search-get-v1searchq)).

**Every table value stays in its column (W87).** `tables.py` keeps an empty place for every column of a row without a value: a
cell that is empty, that the file leaves out, or that a wide or high cell covers. Empty cells behind a row's last text go,
as in `eu_cellar`.

**What W87 was checked against:** the 94 publications that were refused for their marks, and the STOP fixtures. A walk over
the publisher's XML that uses none of the reader's code finds the same 9.4 million letters in the same order, each removed,
new or plain as the file says, and every value of 45,428 table rows in its column. That `<Verwijder>` and `<VoegToe>` count
comes from the official print of stcrt-2025-21885, which crosses out the one (item H) and underlines the other (item K).

## 6. Golden fixtures

`src/lawc/collectors/nl_op/fixtures/` holds one case per collection, recorded on
2026-12-14 from the repository (the XML byte-identical; the metadata entries in the
reference's `hints`, as `fetch` builds them), one case per Staatscourant format of hand
run 3 (2026-12-17), the `BesluitCompact` file of the backfill probe of 2026-12-17, one
case per new format of backfill runs 20 and 21 (W40) and of runs 21, 22 and 25 (W43),
plus cases that must fail:

| Case | What it covers |
| --- | --- |
| `stb_decree` | `stb-2026-454`, a royal decree setting an entry-into-force date: preamble, the single article ("Enig artikel"), closing formula with signatures, explanatory note, `authoritative` true (as the Staatscourant and Tractatenblad cases; the four parliamentary cases are false) |
| `stcrt_rectification` | `stcrt-2026-24909-n1`, a rectification (`-n1`) of an earlier notice: one block, a table with an empty cell, lists with symbols as numbers |
| `trb_treaty` | `trb-2026-134`, a treaty notice in lettered sections (`divisie` A and G) |
| `kst_motion` | `kst-21501-02-3517`, a motion in dossier 21501-02: one block, the `kamerstuk` alias |
| `h_tk_opening` | `h-tk-20262027-13-1`, the opening of a sitting (schema `OP/2020-10-12`): speaker turns |
| `ah_tk_answers` | `ah-tk-20262027-621`, seven questions with their answers, footnotes |
| `kv_tk_questions` | `kv-tk-2026Z27218`, fourteen questions awaiting an answer |
| `stcrt_omgevingsmelding` | `stcrt-2026-44850`, Rijkswaterstaat's notice of a dredging report (`op-xsd/2012-3`): one block with a list item and a logo |
| `stcrt_stop_kennisgeving` | `stcrt-2026-45148`, the ministry's notice of a Natura 2000 designation, in STOP (`stop-uitlevering/1.2.0/Kennisgeving-1.3.0`): one block, no masthead, `source_format` `stop-xml` |
| `stcrt_stop_regeling` | `stcrt-2026-45311`, a ministerial regulation amending the Omgevingsregeling, in STOP (`stop-uitlevering/1.2.0/BesluitKlassiek`), trimmed from 480 KB to 12 KB: preamble, `artikel-I` (the amending article), `artikel-II`, and the closing with the first section of the explanatory note |
| `stcrt_stop_compact` | `stcrt-2026-45465`, a ministry's draft project decision, in STOP (`stop-uitlevering/1.2.0/BesluitCompact`), trimmed from 184 KB to 12 KB: preamble, `artikel-1` (the amending article), `artikel-2`, and one block with the closing, two sections of the annex and two of the motivation; `strong` continues its line |
| `kst_budget_bill` | `kst-37020-M-1`, the Klimaat- en Energiefonds budget bill for 2027 (`OP/2012-04-13`): preamble, `artikel-1` to `artikel-3`, and one block with the closing and the begrotingsstaat rows (a cell with `inf`) |
| `stcrt_stop_marked` | `stcrt-2025-23558`, a ministerial regulation that shows its changes in place (`stop-uitlevering/1.2.0/BesluitKlassiek`), trimmed from 30 KB: a version number as removed and new words, two paragraphs each as a removed and a new element |
| `stcrt_stop_compact_1_3` | `stcrt-2026-33728`, a Natura 2000 designation amendment (`stop-uitlevering/1.2.0/BesluitCompact-1.3.0`), trimmed from 91 KB to 12 KB: `artikel-I` to `artikel-III`, then the annex regulation's own `artikel-1`, `-2` and `-4` with `Lid` numbers, and the explanatory note |
| `stcrt_stop_kennisgeving_unversioned` | `stcrt-2026-31060`, the Defence ministry's notice of a draft project decision (`stop-uitlevering/1.2.0/Kennisgeving`, no text-model version): one block, `br` ends a line |
| `stcrt_circulaire_transitie` | `stcrt-2019-66458-n1`, a 2021 rectification of a 2019 notice (`op-xsd-transitie/2014-05-15`): one block |
| `kv_tk_questions_dtd` | `kv-tk-2011Z11755`, four written questions of 2011 that declare the DTD (`op-dtd/offpublicatie-1.0`) |
| `h_tk_handelingen_2012_1` | `h-tk-20192020-28-6`, a 2019 plenary item holding over three motions (`op-xsd/2012-1`): the item title and three speaker turns |
| `stcrt_sdu_article` | invented (`stcrt-2008-99-p1-SC00001`): an article in the pre-2009 Staatscourant markup (`op-sdu/stcart/1.5`): two blocks around `artikel-1` and `artikel-2` (with `lid`), a `tuskop` heading line, `witreg` giving no line, `authoritative` false |
| `stb_sdu_besluit` | `stb-2006-390`, the Besluit landbouw milieubeheer (`op-sdu/staatsbl/axml_1.8`), trimmed by whole elements from 493 KB to 11 KB: the preamble, `artikel-2` (`art` with two `lid`), `artikel-12`, `-14` and `-15` (`wart`, with `wond` and `arttkst`), `artikel-19`, and one block with the closing, the signature, the issue line and the annex's Tabel I |
| `stcrt_undeclared_aanwijzing` | `stcrt-2025-33221`, a municipality's designation of special investigating officers that declares no schema (`op-undeclared/officiele-publicatie`): one block; the signer's name replaced |
| `stcrt_oproeping_exploot` | invented (`stcrt-2026-90001`): a bailiff's public notice (`oproepingen_schema_hoofdstroom/2014-04-22`, the bare file name) |
| `stcrt_oproeping_curatele` | invented (`stcrt-2026-90002`): a court's guardianship notice (`oproepingen_schema_hoofdstroom/2014-04-28`, the repository URL) |
| `stcrt_onderscheidingen` | invented (`stcrt-2026-90003`): royal honours (`op-xsd/2012-2`): an `artikel` with a table |
| `stcrt_insolventies` | invented (`stcrt-2026-90004`): a court's insolvency list with no declared schema (`op-undeclared/stcrt-insolventies`), shortened to three sections |
| `unknown_schema` | the Staatsblad file declaring an XSD of 2099 (edited): refused |
| `event_file` | an event file passed to the parser: refused |
| `without_metadata` | the Staatsblad file with no metadata in its reference: refused |
| `kst_tangelo_export` | invented: a minimal editing-tool export (`op-refused/tangelo-document`): refused |

**Invented values.** The repository is public, and the oproepingen, the honours and the
insolvency lists name private people. Those four cases are therefore written for the
repository: their identifier (`stcrt-2026-9000x`, a number the Staatscourant has not
reached in 2026), every name, address, date of birth, case number and dossier number in
the XML and in the metadata record is made up, and the rest follows the structure and
metadata of a notice of run 3. Their XML is not byte-identical to any publication, and
each reference's `note` says so. The four recorded cases name no private person. The
dredging report and the Natura 2000 notice are byte-identical. The regulation keeps only
the source's bytes, in order, with the rest cut out (its `note` says which parts); it
names only the signing minister. The draft project decision is trimmed the same way, and
the signing official's name in its closing is replaced by a placeholder ("Mevrouw mr. X.
Voorbeeld"). Its file came without the repository's metadata record, so that record was
recorded on 2026-12-22 with one request through the fetch layer, the same
`metadata/metadata.xml` that `fetch` reads; its `note` says so.

Run 20's five cases name no private person. The bill names only the minister as
submitter, and the questions name two members of parliament. For the rectification, the
underlying list of entry bans (`stcrt-2026-22795` is another one) names the people
banned, so the 1.6 KB rectification, which names nobody, was chosen instead. Four are
byte-identical. The Natura 2000 amendment is trimmed by whole elements, and the
signing official's name is replaced by "drs. X. Voorbeeld" in both closings. Their
metadata records are the ones run 20 fetched and stored, read from the blob store, not
requested again. Run 21's Handelingen case is byte-identical and names only the chair and
one member of parliament, both speaking in office in a plenary sitting whose record the
Tweede Kamer publishes itself, so no private person appears. Its metadata record is the
one run 21 stored.

W43's cases and `stcrt_stop_marked` have no stored metadata record, so each reference carries
a minimal one, and its `note` says so. The Staatscourant article case is an invented article in the
pre-2009 Staatscourant markup. The Staatsblad case keeps only the source's bytes, in order, cut by whole
elements; it names the Queen and the ministers who signed. The 2025 notice is
byte-identical except for its signer's name, replaced by "drs. X. Voorbeeld", so the
fixture names no person. The editing-tool case is invented and minimal, a `tan:document`
root with a few HTML-like children: the real file's root carries an official's user name
as an attribute, so no part of that file is kept.

The discovery tests replay recorded event files of 2026-12-11 and 2026-12-14, trimmed to
the events of a few dozen publications (every kept line is byte-identical), and the
recorded SRU day slices of 2026-12-11 and 2026-12-13, through a mock transport
(`tests/collectors/nl_op/recorded/`).

## 7. Health baselines

Counted from the full event files of 2026-12-10 to 2026-12-14 (national collections, one
count per publication):

| Day | Documents | Withdrawals | No XML | Out of scope | Of which decentralised |
| --- | --- | --- | --- | --- | --- |
| Thu 2026-12-10 | 460 | 100 | 129 | 3,407 | 3,214 |
| Fri 2026-12-11 | 427 | 87 | 131 | 2,656 | 2,423 |
| Sat 2026-12-12 | 10 | 104 | 10 | 98 | 84 |
| Sun 2026-12-13 | 0 | 162 | 0 | 30 | 30 |
| Mon 2026-12-14 (to 17:03) | 391 | 0 | 117 | 2,646 | 2,416 |

| Setting | Value | Why |
| --- | --- | --- |
| `volume_min`, `volume_max` | 0, 5,000 | see below |
| `required_fields` | `work.type`, `expression.title`, `provisions`, `provisions.text` | every publication has a collection, a title and text; `provisions.text` makes a parser that blanks the text quarantine (more than 20% blank) |
| `change_threshold` | 0.05 | see below |

**The volume band.** `volume_min` always applies; a volume above `volume_max` is noted until the
source has three publishable runs on the same weekday. Volume is the run's discovered references (documents plus withdrawals). A daily
run reads four days of event files: from the day of `since`, 48 hours before the last
run started, through today. That makes about 800 references on a Monday and up to about
1,700 midweek; the live discovery below, from Friday to Monday afternoon, found 1,183.
A weekend day brings no new publications (Sunday 2026-12-13 had none), and a holiday
weekend can bring nothing at all, so `volume_min` is 0. 5,000 leaves room for the busy
days around the budget in September and the end of the year; a volume above it is only
noted.

**The change threshold.** W6 holds a run when the works it changes or withdraws are more
than the threshold's share of the works published before it. A normal day withdraws up
to about 160 national publications, and replaces up to about 130 (written questions and
answers whose formatted text replaces the provisional one); if every replacement changed
its text, that is under 300 works a day. After a backfill of two years (about 200,000
publications) that is 0.15%. 0.05 therefore holds no normal day, and still holds a
source-side mass withdrawal or rewrite of a twentieth of the collection (10,000
publications) for review. The framework default of 0.20 would not hold normal runs
either, once the backfill has run. Before it, any threshold can: the first days' few
hundred works make one day's replacements a large share.

## 8. Verification

Verified on 2026-12-14, the parser and replay again on 2026-12-15, the Staatscourant
formats on 2026-12-17, `BesluitCompact` on 2026-12-22, run 20's formats on 2026-12-22, and
the last shapes of runs 21, 22 and 25 on 2026-12-24, the switch-on on 2026-12-24, and the missing-file answer on 2026-12-24:

- Hand run 3 on the home server (2026-12-17, 08:06 to 08:21 CET, a two-day lookback)
  fetched 648 publications, parsed 431 and failed 217 (33%), all Staatscourant, and was
  quarantined. Its raw files, copied off the server (sha256 checked), were parsed again
  with this parser: all 648 parse, none with a blank provision, and the sniffed version
  agrees with the parsed one for every file. Of the 217: oproepingen 2014-04-22 85,
  2014-04-28 68 (48 bare file name, 20 URL), `op-xsd/2012-3` 37, `op-xsd/2012-2` 2, no
  schema 21, STOP 4. The 431 that parsed before give the same 2,885 provisions, text for
  text, as the run staged. No document is skipped. With the sniff of attempt 2, none of
  the 648 names a schema outside `source.toml`: the 21 insolvency lists are
  `op-undeclared/stcrt-insolventies`, and the STOP files are 3 `Kennisgeving-1.3.0` and 1
  `BesluitKlassiek`.
- `BesluitCompact` (W39, 2026-12-22): the backfill probe of 2026-12-17 discovered 315
  publications, parsed 314, and was quarantined by the one `BesluitCompact` file,
  `stcrt-2026-45465`. Its raw file (sha256 checked) parses with this parser into four
  provisions, none blank (`tekst-1`, `artikel-1`, `artikel-2`, and a `tekst-2` of 115,000
  characters), and the sniff names it `stop-uitlevering/1.2.0/BesluitCompact`.
- Run 20's formats (W40, 2026-12-22): the 143 raw files run 20 failed to parse (sha256
  checked) were parsed again with this parser and a minimal metadata record. 129 parse,
  none with a blank provision. 14 are refused (renvooi or `wijzigactie="verwijder"`) and
  none is drift: every sniffed name is in `source.toml`. The largest provision has
  954,211 characters. The 18 fixtures that existed before W40 replay unchanged with
  the change in place, before `--update`.
- Run 21's formats (W40, 2026-12-22): the 110 raw files backfill run 21 (window 2) failed
  to parse (sha256 checked) were parsed again the same way. 76 parse: 58 `op-xsd/2012-1`
  Handelingen items, 12 `BesluitCompact-1.3.0`, 4 transitie and 2 `Kennisgeving`. 33 are
  refused (renvooi or a `wijzigactie` other than `voegtoe`). One is still drift: a 2008
  Staatscourant article in the pre-2009 markup (root `<stcart>`, no declared schema),
  which W43 taught (below).
- Runs 22 and 25 (windows 3 and 4, W40, 2026-12-23): the 48 and 49 raw files they failed
  to parse (sha256 checked) were parsed again the same way, and need no new name. Run 22:
  8 parse (7 transitie, 1 `op-xsd/2012-1`), 39 are refused, and one is drift:
  `stcrt-2025-33221`, a root `<officiele-publicatie>` in the `op-consolidated` vocabulary
  with no declaration. Run 25: 40 parse (31 `BesluitCompact-1.3.0`, 6 transitie, 3
  `Kennisgeving`), 7 are refused, and two are drift: `stb-2006-390`, in the pre-2009
  Staatsblad markup (root `<staatsbl>`), and `kst-36625-1`, a budget paper exported from a
  ministry's editing tool (root `<tan:document>`). W43 reads the first and refuses the
  second (below).
- The last shapes (W43, 2026-12-24): the four files above were parsed again with this
  parser and a minimal metadata record. The two SDU files and `stcrt-2025-33221` parse,
  none with a blank provision: 1 provision for the article, 21 for the Staatsblad issue
  (`tekst-1`, `artikel-1` to `artikel-19`, `tekst-2`), 1 for the notice. `kst-36625-1` is
  refused (`ParseError`, "an editing-tool export"). Each sniffs to a name in
  `schema_versions` or `refused_schema_versions`, so none is drift. A `lawc reparse --all`
  of runs 21, 22 and 25 should then find no undeclared schema.
- The switch-on (W44, 2026-12-24): `test_op_source_config.py` pins `enabled = true` and
  the schedule, and `test_bwb_source_config.py` pins nl_bwb and nl_op as the enabled
  sources. The section 4.1 table was read from the production database's runs
  (read-only) after run 32.
- `uv run lawc replay nl_op`: 29/29 fixtures match (2027-01-02). W87 changed four of the 28 before it: three in rows with
  an empty cell, one in a new row that has signs now.
- `uv run pytest tests/collectors/nl_op`: event-file and SRU readers, discovery on every
  route, the skipped-items counter, `fetch` with its metadata, the parser, the backfill,
  and the stack-backed test that a recorded `Verwijderd` withdraws a published
  publication with exactly one tombstone and one `withdrawn` event
  (`test_op_withdrawal_tombstone.py`, with the XML answering 404 or redirecting to the
  host root); its second run ends `publishable`: "1 of 30
  published works changed or withdrawn (3%), within the change threshold of 5%".
- The repository's answer for a missing file (W45, 2026-12-24, 31 requests through the
  fetch layer from the home server, nothing stored). 10 of the 298 removed XMLs of
  section 4.1 answer `301` to the host root, then `204`. An identifier that never
  existed answers the same, and a live Staatscourant XML answers `200` directly. SRU
  lists a removed publication with only `metadata`, `metadataowms` and `pdf`, and the
  event files show, for 297 of the 298, `xml`, `html` and `odt` removed and the metadata
  removed and added again in the nightly batch, with no later `Toegevoegd`. The 274 in
  the collection are notices, most of them about private persons, in the rubrieken
  overige overheidsinformatie (156), deurwaardersexploot (73), insolvency (17),
  guardianship (15), court summonses (8), the healthcare professionals register (3) and
  divorce (2).
- The withdrawal check (`test_op_withdrawal_confirmed.py`, 2026-12-15, and W45 on
  2026-12-24): 404 and 410 withdraw, and so does a redirect to the host root (seen red
  before W45); a redirect elsewhere, to SRU's host, or to a root that answers 503,
  403, 200 or not at all counts `withdrawal_check_failed`; 200 and 304 count `withdrawal_unconfirmed`; 500, 503, 429, a refused
  connection, a timeout and a 403 count `withdrawal_check_failed` and withdraw nothing,
  and after a 403 the next withdrawal is counted without a request.
- The replacement gap (`tests/e2e/test_restore_withdrawn.py`, 2026-12-16), end to end
  with the health evaluator: the victim's recorded `Verwijderd` lines of 2026-12-11
  with its XML answering 404 withdraw it ("1 of 30"); the same day's file with its
  `Toegevoegd` lines added collects it again, restores it with one `added` event
  (`publishable`, no change to the share), and `Repository` serves it with its feed
  `added`, `withdrawn`, `added`. After a takedown, the next run's document is skipped
  and writes no event.
- `lawc discover nl_op --date 2026-12-11` against the live source, on Monday 2026-12-14
  at 17:26 CET. It read four event files (2026-12-11 to 2026-12-14) and four SRU day
  slices, eight requests, each of them one page, and found:

  | | stb | stcrt | trb | kst | h-tk | ah-tk | kv-tk |
  | --- | --- | --- | --- | --- | --- | --- | --- |
  | documents | 8 | 454 | 4 | 128 | 40 | 86 | 110 |
  | withdrawals | 0 | 353 | 0 | 0 | 0 | 0 | 0 |

  It skipped 5,700 publications: 4,953 decentralised (`gmb` 4,485, `wsb` 264, `prb`
  199, `bgr` 5), 484 of other national collections (`blg` 308, `ah` 105, `kv` 37, `nds`
  19, `nds-tk` 12, `ag`, `ag-tk` and `kv-ek` 1 each) and 263 Kamerstukken without an
  XML (`no_xml`).
