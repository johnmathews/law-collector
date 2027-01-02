# Versions and `as_of`

A law changes over time, and Constanto keeps every version of it. This guide
explains how a version is dated, which version a date selects, and the traps that catch
clients most often: exclusive end dates and what "today" means.

## 1. Works, versions and provisions

| Term | Means |
| --- | --- |
| **Work** | a law or a publication, such as one Dutch act. Its `id` is Constanto's own number, never reused. |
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
| Observed | `observed_at` | when Constanto first saw this version. |

`source_changed_on` is a date of the source's own: the day it last changed this version,
where it gives one. A provision has one too, where its source dates provisions.

`source_declared` is false when Constanto worked out the validity dates itself
because the source gave none. When Constanto last fetched the text is
`provenance.retrieved_at`, a date that belongs to the copy and not to the law.

A source can give only its text of today, without the versions before it. For such a
source: This source publishes its current text. `valid_from` is the day Constanto first
read this version. `source_changed_on` is the day the source last changed it. Every
version since then is kept, like any other.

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
  stored the day Constanto sees it and served for dates from 2030.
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

## 7. Amendments and newer versions

A source can list the amendments that it knows of and has not worked into the text yet.
Every work, list item and search hit has them in `unapplied_effects`, in the language you
see:

- `GET /v1/works/<work-id>` gives the whole list, newest first.
- Every other answer gives the newest three. `/v1/works/<work-id>/versions` gives the newest
  three of each language.
- `unapplied_effects_total` is the number of all.

It is the list of today, also when you read an older version.

Each names the amending act (`affecting`, with its official page in `affecting_url`), the
provisions that change (`affected_provisions`) and what happens to them (`effect_type`).
`requires_applied` says whether the source will put the amendment in the text, and is null
when the source does not say. Three fields say when:

| The source says | `in_force_on` | `dates` | `date_to_come` |
| --- | --- | --- | --- |
| a day | that day | that day | `false` |
| several days, each for a part | the first of them | each day, with its `part` | `false` |
| that a day is still to be fixed | null, or the first day that is known | the days that are known | `true` |
| nothing | null | empty | `false` |

An amendment can be in force for some purposes only. Then `part` has the source's words,
such as `for specified purposes`.

A change of this list sends no event. When the source puts an amendment in the text, the
change feed tells you as with any change. The current sources declare none, so the list is
empty today.

The same answers carry `missing_versions`: versions that Constanto knows of and does not
have. Each gives the `language`, the first day it is valid, the version's `name` (for EU law its
CELEX number, so you can look it up on EUR-Lex) and the `reason`. When the list is not empty,
the text you see is not the newest: read that version at the source.

An empty list means that Constanto knows of none.

## 8. Withdrawn works

A work its source withdrew, or that Constanto took down, answers `410` of type
`/problems/work-withdrawn` on every path under `/v1/works/<work-id>`, and drops out of
every list and every search. The change feed keeps its `withdrawn` event
([changes and cursors](changes.md#4-withdrawals)).

## 9. What a text is: `class` and `kind`

Every work has a `class`, which means the same for every source. Its `type` is the
source's own word.

| `class` | Means |
| --- | --- |
| `legislation` | acts, decrees, ministerial regulations and treaties |
| `regulator_rules` | binding rules that a regulator or a public body makes |
| `guidance` | how an authority reads or applies the law |
| `publication` | other official documents, such as parliamentary papers |

`class=legislation` keeps only legislation in `GET /v1/works`, `/v1/search`, `/v1/changes`
and `/v1/publications`, and a [watch](webhooks.md) takes it too. `class` is null for a
type without a class, and no value of the filter returns it.

One document can mix rules and guidance. There each provision says what it is, in `kind`:
`rule`, `guidance`, `evidential_provision` or `other`. It is null where the class of the
document says it already. `kind=rule` in search returns only such provisions. In
`GET /v1/works` it returns the works whose version in force has one.

## 10. Where a text applies: `extent`

A source can say in which parts of a country a text applies. `extent` is then a list of
codes. They are the source's own, and `GET /v1/sources` gives them with their names in
`extents`, which is empty for a source that gives none.

- On a version, null means that the source does not say where it applies.
- On a provision, null means that the version's `extent` applies. A provision with its own
  `extent` can apply in fewer places, or in more.
- `extent=<code>` in `GET /v1/works` and `/v1/search` returns what applies there, also when
  it applies elsewhere too. Null never matches.

## 11. A text that is no longer current: `state`

A source can keep a text and mark it as no longer current. Its version then has `state`
`no_longer_current`, and `state_since` where the source gives the day. The text stays, and
so does its history. `GET /v1/works?state=no_longer_current` lists the works whose version
in force has that mark today, or on the day in `in_force_on`. A mark without a day counts
for every day. Each change of a mark is an
[event](changes.md#5-a-text-that-is-no-longer-current).

A provision can have a `state` too: `not_in_force` when it is part of the text and not in
force on that day. `page_url` is the version's official page, for people, where one is
known.
