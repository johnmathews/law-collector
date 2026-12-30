# Versions and `as_of`

A law changes over time, and law-collector keeps every version of it. This guide
explains how a version is dated, which version a date selects, and the traps that catch
clients most often: exclusive end dates and what "today" means.

## 1. Works, versions and provisions

| Term | Means |
| --- | --- |
| **Work** | a law or a publication, such as one Dutch act. Its `id` is law-collector's own number, never reused. |
| **Version** | one text of the work in one language, valid for a period. A work has many. |
| **Provision** | an article or another unit of a version, under a `path` such as `/Hoofdstuk1/Artikel1` that stays the same from version to version. |

`GET /v1/works/<work-id>/versions` lists a work's versions. `GET /v1/works/<work-id>`
gives the text of one, with its provisions in document order.

## 2. The four kinds of date

Every `version` object carries four kinds of date, because legal sources need all four:

| Kind | Fields | Means |
| --- | --- | --- |
| Validity | `valid_from`, `valid_to` | when this text is the law. `valid_to` is null while it still is. |
| Efficacy | `efficacy_from`, `efficacy_to` | when it applies, where the source states that apart from validity. Null means the same as validity. |
| Publication | `published_on`, `gazette_ref` | when and where an official gazette published it. |
| Observed | `observed_at` | when law-collector first saw this version. |

`source_declared` is false when law-collector worked out the validity dates itself
because the source gave none. When law-collector last fetched the text is
`provenance.retrieved_at`, a fifth date that belongs to the copy and not to the law.

## 3. Every end date is exclusive

`valid_to` and `efficacy_to` are the **first day the version no longer holds**. A
version with `valid_from` 2026-01-01 and `valid_to` 2026-12-05 holds up to and including
2026-12-04.

Some sources publish the last day a version holds instead. The Dutch
Basiswettenbestand does, so its end date of 2026-12-04 appears here as `valid_to`
2026-12-05. To test whether a version holds on a date `d`, use
`valid_from <= d < valid_to`, treating a null `valid_to` as open.

## 4. Which version a date selects

`as_of` reads the version valid on that date: the one whose validity contains it. A
work, a provision and search take `as_of`, and a diff's `from` and `to` select their
versions the same way.

```bash
curl -s -H "Authorization: Bearer $LAWC_KEY" \
  "$LAWC_API/v1/works/<work-id>/provisions/Artikel1?as_of=2026-12-04"
```

- **When several versions contain the date,** the one that started latest wins, then
  the one observed latest. The Netherlands closes an old version only after the new one
  exists, so for a while both are open-ended, and the newer one is the law.
- **Versions dated in the future are kept.** An EU consolidation valid from 2030 is
  stored the day law-collector sees it and served for dates from 2030.
- **A date before the first version** gets a `404` of type
  `/problems/no-version-on-date`. Its detail gives the languages the work has and the
  first date it holds from.
- **Validity decides, never efficacy.** `as_of` always reads validity dates. Where a
  source states efficacy apart from validity, compare `efficacy_from` and `efficacy_to`
  yourself.

## 5. "Today" is today in the law's jurisdiction

Without `as_of`, the date is **today in the work's jurisdiction**, because a law takes
effect at local midnight:

| Jurisdiction | Time zone |
| --- | --- |
| `NL` | Europe/Amsterdam |
| `EU` | Europe/Brussels |
| `DE` | Europe/Berlin |
| `GB` | Europe/London |
| any other | UTC |

At 23:30 UTC on 31 December, a Dutch law is already read as of 1 January. Every
response states the `as_of` it used, so log that value along with the text.

## 6. Languages

`lang` takes an ISO 639-1 code such as `nl` or `en`. Without it, a work's text is in
English when the work has an English version valid on the date, and otherwise in the
first language, by code, that has one. The Dutch sources publish in Dutch. The EU
source keeps metadata in all 24 official languages and full text in Dutch, English,
German and French.

## 7. Laws not yet up to date

Every work, list item and search hit carries `unapplied_effects`: amendments the source
knows of but has not yet applied to the text. A text with unapplied effects is not the
law as it stands. The current sources declare none, so the list is empty today. Read it
anyway, because sources added later fill it.

The same answers carry `missing_versions`: versions that law-collector knows of and does not
have. Each gives the `language`, the first day it is valid, the version's `name` (for EU law its
CELEX number, so you can look it up on EUR-Lex) and the `reason`. When the list is not empty,
the text you see is not the newest: read that version at the source.

An empty list means that law-collector knows of none. It does not prove that there is none.

## 8. Withdrawn works

A work its source withdrew, or that law-collector took down, answers `410` of type
`/problems/work-withdrawn` on every path under `/v1/works/<work-id>`, and drops out of
every list and every search. The change feed keeps its `withdrawn` event
([changes and cursors](changes.md#4-withdrawals)).
