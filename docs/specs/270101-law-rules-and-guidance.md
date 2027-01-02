# Law, rules and guidance: what an API client sees

**Status:** active, accepted by the owner on 2027-01-01. The data and publishing are built, and the API follows. **Last updated:** 2027-01-02. **Last verified:** 2027-01-01 ([publishing](../../src/lawc/pipeline/apply.py) and [the API's objects](../../src/lawc/api/schemas/common.py), read at 6ceb572). **Supersedes:** none.

> Purpose
>
> How an API client sees whether a text is law, a regulator's rule or guidance, where it applies, and which
> dates it has. Section 5 lists what the owner decided. W10 builds it.

Every document gets a class, and every provision of a regulator gets a kind. All fields, filters and the one
new event are additions, so today's fields and filters keep working.

## 1. Six questions, six answers

**1. Class: one of four for each document.**

| Class | What it holds | Types of today's sources |
| --- | --- | --- |
| `legislation` | acts, decrees, ministerial regulations, treaties | Dutch laws: all types not named below. Gazettes: Staatsblad, Tractatenblad. EU: `resource_legal`, `act_consolidated` |
| `regulator_rules` | binding rules that a regulator or public body makes | `zbo`, `pbo` |
| `guidance` | how an authority reads or applies the law | `beleidsregel` and `circulaire`, also their `-BES` types |
| `publication` | other official documents | parliamentary papers, debates, and questions with or without answers |

- `source.toml` gives each type its class.
- **Two types mix law and notices,** so there the source's own label decides per document.
  `official-journal-act` is `legislation` in CELEX sector 3, and `staatscourant` when its label says
  "algemeen verbindend voorschrift". The rest is `publication`. One class for the whole type would hide new
  EU regulations from `class=legislation`, or put merger notices in it.
- **A type without a class** fails the tests. If a source adds a type later, its documents have
  `class: null` and no class filter returns them. The dashboard counts them under "other".

**2. Kind: `rule`, `guidance`, `evidential_provision` or `other`,** with the provision's own date. One
chapter mixes them, so the class cannot say it. A section of an act has `kind: null`, because its class
already says that it is law.

**3. Extent: a list of codes.** Each source has its own list in `source.toml`, with ISO codes where they
exist (`GB-SCT`). `GET /v1/sources` gives their names. Null on a version means that the source does not say.
Null on a provision means that the version's extent applies.

**4. A source that publishes only its current text.**

- `valid_from` is the day Constanto first read the version, and it never moves. The older version ends on
  that day.
- `source_changed_on` is the source's own date of last change.
- The version id is that date plus a short code made from the source's content. An edit without a new date
  then still becomes a new version, and the old text stays.
- The client reads: "This source publishes its current text. `valid_from` is the day Constanto first read
  this version. `source_changed_on` is the day the source last changed it."

**5. "No longer current" is a state, and the text stays.**

| What the source does | What the client gets |
| --- | --- |
| marks a text as no longer current (GOV.UK's "withdrawn") | the text, with `state: "no_longer_current"` and the date, and a `state_changed` event |
| deletes a chapter from a rulebook that goes on | the same: the chapter's rules still count for past years |
| removes a document | `410`, and a `withdrawn` event, as today |

A provision uses the same field: `not_in_force` for a section that is in the file but not in force that day.

**6. A change of a version's state sends an event, `state_changed`.** It is a sixth kind, beside `added`,
`modified`, `removed`, `renumbered` and `withdrawn`. The text stays, so a client keeps its copy and marks it.

- It goes to the change feed and to every watch whose filters match, once per change. A mark that the source
  takes back sends one too, with `state: null`.
- A document that has the mark when Constanto first reads it sends only `added`, which carries the state.
- Today's three sources set no state, so their documents never send it. The guides describe it before the
  first source that does is released.
- A change in only the class, kind, extent or source date sends no event. Neither does a provision's
  `not_in_force`: W12 looks at real files first.

An example, shortened as in section 3: the source marks a page of guidance on 11 January, and Constanto reads
it that day.

```json
{"kind": "state_changed", "scope": "expression",
 "work": {"id": 70912, "class": "guidance", "title": "(the page's title)", "...": "..."},
 "version": {"native_id": "2026-03-02.5c1f77ab", "state": "no_longer_current", "state_since": "2027-01-11",
   "page_url": "https://www.gov.uk/guidance/example-page", "...": "..."},
 "state_change": {"before": null, "after": "no_longer_current"}, "...": "..."}
```

## 2. The fields

| Field | Where | Values | Null means | Filter |
| --- | --- | --- | --- | --- |
| `class` | `work`, also in events | the four classes | no class yet | `class` in works, search, changes, publications and a watch |
| `kind` | `provision`, also in search hits and events | the four kinds | the class applies | `kind` in works and search |
| `extent` | `version`, `provision` | list of codes | see answer 3 | `extent` in works and search |
| `source_changed_on` | `version`, `provision` | date | the source gives none | none |
| `state` | `version`, `provision` | `no_longer_current` on a version, `not_in_force` on a provision | no mark at the source | `state` in works |
| `state_since` | `version` | date | no mark, or a mark without a date | none |
| `page_url` | `version` | address of the official page | no page known | none |

In an event, `provision.kind` is the new field. The event's own `kind` says what happened (`modified`,
`state_changed`).

**How the two new filters count:**

- `kind=rule` in search returns provisions of that kind. In works it returns the works whose current version
  has at least one.
- `extent=GB-SCT` returns what applies in Scotland, also when it applies elsewhere too. A provision's own
  extent goes before its version's.
- Null never matches. So a source that does not say where its texts apply is not in the results, and the
  guides say which sources do.

## 3. Three answers, shortened

`...` stands for fields that exist today. Ids, version ids, dates, types and the FCA's page address are made
up as examples, and so is the choice of SYSC 4.1.2 as guidance.

**An act: Data Protection Act 2018**

```json
{"work": {"id": 50123, "class": "legislation", "type": "ukpga", "native_id": "ukpga/2018/12", "...": "..."},
 "version": {"native_id": "ukpga/2018/12/2026-08-20", "title": "Data Protection Act 2018",
   "valid_from": "2026-08-20", "valid_to": null, "source_declared": true, "source_changed_on": "2026-08-21",
   "extent": ["GB-ENG", "GB-WLS", "GB-SCT", "GB-NIR"], "state": null, "state_since": null,
   "page_url": "https://www.legislation.gov.uk/ukpga/2018/12", "...": "..."},
 "provisions": [
   {"path": "/section/1", "number": "1", "heading": "Overview", "text": "(the section's text)",
    "kind": null, "extent": null, "source_changed_on": null, "state": null, "...": "..."}]}
```

**An FCA chapter, with a rule and guidance side by side**

```json
{"work": {"id": 61200, "class": "regulator_rules", "type": "chapter", "native_id": "SYSC 4", "...": "..."},
 "version": {"native_id": "2026-11-30.3f9a1c2e", "title": "SYSC 4 (the chapter's title)",
   "valid_from": "2027-01-04", "valid_to": null, "source_declared": false, "source_changed_on": "2026-11-30",
   "extent": null, "state": null, "state_since": null,
   "page_url": "https://handbook.fca.org.uk/handbook/sysc4", "...": "..."},
 "provisions": [
   {"path": "/SYSC_4_1_1", "number": "SYSC 4.1.1", "text": "(the rule's text)",
    "kind": "rule", "extent": null, "source_changed_on": "2018-01-03", "state": null, "...": "..."},
   {"path": "/SYSC_4_1_2", "number": "SYSC 4.1.2", "text": "(the guidance's text)",
    "kind": "guidance", "extent": null, "source_changed_on": "2026-11-30", "state": null, "...": "..."}]}
```

**An HMRC manual section: VATREG02200**

```json
{"work": {"id": 70455, "class": "guidance", "type": "hmrc_manual_section", "native_id": "VATREG02200", "...": "..."},
 "version": {"native_id": "2016-05-20.91be07d4", "title": "VATREG02200 (the page's title)",
   "valid_from": "2027-01-04", "valid_to": null, "source_declared": false, "source_changed_on": "2016-05-20",
   "extent": null, "state": null, "state_since": null,
   "page_url": "https://www.gov.uk/hmrc-internal-manuals/vat-registration-manual/vatreg02200", "...": "..."},
 "provisions": [
   {"path": "/text", "number": null, "text": "(the section's text)",
    "kind": null, "extent": null, "source_changed_on": null, "state": null, "...": "..."}]}
```

## 4. Denmark and Croatia fit

| | Denmark: consolidated act LBK 1308 of 2014 | Croatia: Copyright Act, NN 111/2021 |
| --- | --- | --- |
| `class` | `legislation` | `legislation` |
| `kind`, `extent` | null: no field for them seen in the source | null, as in Denmark |
| `state` | `no_longer_current`, since 2015-11-17 (the source says "Historic") | null |
| `valid_from` | the start date in the file, else as in Croatia | the day of publication, with `source_declared: false` |
| Removed document | `410` (the source says `RemovedDocument`) | `410` |

- Danish amendments that are not in the text yet go in `unapplied_effects`, which exists (W11 fills it).
- Finland and Sweden put the coming wording of a section beside the old one. So a provision has `state` too.
- **One case does not fit: Croatian versions that Constanto would build itself.** No field says who
  consolidated a text. Such versions become a source of their own, whose attribution says it.

## 5. What the owner decided on 1 January 2027

1. **Dutch policy rules and circulars are `guidance`, and rules of public bodies (`zbo`, `pbo`) are
   `regulator_rules`.** Some `zbo` texts are policy rules by their title, and the source has no label for that.
2. **A page that becomes "no longer current" sends an event** (answer 6). The proposal was to send none. The
   owner wants one where it is a change that Constanto is there to report, and it is: a client who relies on
   the page has to know.
3. **A chapter that a regulator deletes from its rulebook stays readable, as no longer current.**
4. **Filters on extent and kind come now.** The proposal was to wait until a client asks.
5. **The three sentences for clients in answer 4 are accepted.**
