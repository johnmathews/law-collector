# Data model

**Status:** active. **Last updated:** 2026-12-14. **Last verified:** not yet — the schema is designed and not built (W3). **Covers:** `src/lawc/db/**`, `migrations/**`. **Supersedes:** none.

> Purpose
>
> How law-collector represents a law, its versions, its articles and their dates, and
> what provenance travels with each version. Read it before touching the schema or
> writing a collector's `parse`.
>
> This document describes the M1 schema as designed on 2026-12-14. W3 builds it and
> updates this document to match the migrations. Why the model looks like this:
> [ADR-0006](adr/0006-document-model-four-date-kinds.md) and
> [ADR-0007](adr/0007-change-detection-content-hash.md).

## 1. Concepts

The model borrows its concepts from Akoma Ntoso, the OASIS standard for legislative
documents.

| Concept | What it is | Example |
| --- | --- | --- |
| **Work** | The act itself, independent of version and language | The GDPR, Regulation (EU) 2016/679 |
| **Expression** | One version of a work in one language, with its dates | The Dutch text of the GDPR as consolidated on a given date |
| **Provision** | A unit inside a work, with a stable path | Article 5, paragraph 1 |
| **Provision version** | The text of one provision in one expression, deduplicated by content hash and linked to its predecessor | The wording of article 5(1) from a given date |

A gazette publication, such as one Staatscourant item, is a work with one expression.

## 2. Identifiers

Each work has one native key from its source, plus aliases for every other
identifier that names it.

| Source | Native key | Aliases |
| --- | --- | --- |
| NL consolidated legislation | BWB id, such as `BWBR0001886` | Juriconnect references |
| NL gazettes and parliamentary papers | the publication id, such as `stcrt-2026-29643` | |
| EU (CELLAR) | the CELLAR UUID | CELEX, ELI, OJ id |

Identifiers are stored as text, without fixed-shape validation, because real EU
identifiers vary. CELEX values seen on 2026-12-11 include `C/2026/06423`,
`52026AS122461` and `32026D06441`, and a fixed CELEX regex rejects some of them.
`GET /v1/resolve?id=` accepts any alias.

## 3. The four kinds of date

Each expression carries four kinds of date, because sources need each of them. EU
consolidations can be dated years ahead (a consolidation valid from 2030-07-01 was
modified on 2026-12-11), and the Netherlands sets end dates on old versions after
the fact.

| Kind | Fields | Meaning |
| --- | --- | --- |
| Validity | `valid_from`, `valid_to` | When this text is the law. `valid_to` is empty while it still is. |
| Efficacy | `efficacy_from`, `efficacy_to` | When it applies, where the source declares that separately from validity. |
| Publication | `published_on`, `gazette_ref` | When and where the official gazette published it. |
| Observed | `observed_at` | When law-collector first saw this expression. |

- `source_declared` says whether the source stated the dates or law-collector
  inferred them. A source with no version history gets `observed` dates only.
- `as_of` reads select by validity: the expression whose validity interval contains
  the requested date. A consolidation valid from 2030 is stored when observed and
  served only for dates from 2030.
- A source that later closes a version's `valid_to` updates that expression in
  place. It does not create a new expression.

## 4. Provenance

Publishers disclaim accuracy, and EU consolidated texts have no legal value, so every
API response says where its data came from. Each expression stores:

- the source URL and `retrieved_at`
- `raw_sha256`, the SHA-256 of the original bytes in the raw snapshot store
- the licence and the attribution text from the source's `source.toml`
- `authoritative`: `false` for consolidations, which are for information only
- a link to the authentic version, such as the Official Journal PDF, where one exists
- `source_format` and `schema_version`, the format and schema the source declared

## 5. Change, withdrawal and quarantine

- **Change.** A provision has changed when the hash of its normalised text differs
  from its previous version's hash. Source timestamps never decide it.
- **Diff kinds.** Per provision: `added`, `removed`, `modified` or `renumbered`.
  Provisions are aligned by path, with a fuzzy fallback that reports a renumbered
  article as `renumbered`.
- **Change events** are append-only, with a cursor that clients page through. They
  are written only for runs whose verdict is `publishable`.
- **Tombstones.** A work or expression the source withdraws gets a tombstone. It
  disappears from every read path (API, search, exports) and emits one `withdrawn`
  event. On 2026-12-11 the Dutch gazettes withdrew 1,835 items in one day.
- **Unapplied effects.** Amendments a source knows about but has not yet applied to
  its consolidated text. The table exists from M1 and stays empty until UK sources
  arrive in M2. Every API response carries an `unapplied_effects` field, an empty
  list in M1.

## 6. Tables

The planned M1 tables, built by W3:

| Table | Holds |
| --- | --- |
| `source` | One row per configured source |
| `run` | One row per collection run: status, counts, health verdict |
| `work` | Jurisdiction and native key |
| `identifier_alias` | ELI, CELEX, BWB, OJ id and CELLAR UUID per work |
| `expression` | Language, the four kinds of date, provenance |
| `provision` | Stable path, number, heading, order, and a `text_search` column with a text-search configuration per row |
| `provision_version` | Content hash, text and the link to its predecessor |
| `unapplied_effect` | Empty in M1 |
| `tombstone` | Withdrawn works and expressions |
| `change_event` | Append-only change feed with a cursor |
| `raw_snapshot` | SHA-256 and blob key in Garage |

The text-search configuration is stored per row because Postgres stemmers differ by
language. M1's four full-text languages (nl, en, de, fr) all have one.
