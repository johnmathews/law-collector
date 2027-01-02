# Changes and cursors

`GET /v1/changes` is the change feed: every change Constanto published, in the
order it published them. Read it with a cursor and you get each event exactly once,
even while new ones are being published.

## 1. What an event is

Constanto compares each new version of a law with the one before, provision by
provision, and records each difference as an event:

| `kind` | Means |
| --- | --- |
| `added` | a new work, a new version or language, or a new provision (`scope` says which) |
| `modified` | a provision's text changed |
| `renumbered` | a provision moved to another number or path. `similarity` is 1.0 when only its place changed, and lower when its text changed too |
| `removed` | a provision is gone from the new version |
| `withdrawn` | the source withdrew a work or a version, or Constanto took it down |
| `state_changed` | the source marked a version as no longer current, or took that mark back. [The text stays](#5-a-text-that-is-no-longer-current) |

New kinds can be added: ignore an event whose `kind` you do not know.

An event a source caused by correcting a version's text in place has `correction: true`,
and its `previous_version_id` equals its `version.id`.

```json
{
  "id": 42, "cursor": "YzE6NDI", "kind": "renumbered", "scope": "provision",
  "recorded_at": "2026-12-14T05:02:11Z",
  "work": {"id": 7, "source": "nl_bwb", "jurisdiction": "NL", "class": "legislation",
           "type": "wet", "native_id": "BWBR0001886", "url": "/v1/works/7"},
  "version": {"id": 19, "native_id": "BWBR0001886_2027-01-01_0", "language": "nl",
              "valid_from": "2027-01-01", "state": null, "state_since": null, "page_url": null},
  "previous_version_id": 12,
  "provision": {"path": "/Artikel4", "number": "4", "previous_path": "/Artikel3",
                "previous_number": "3", "kind": null, "text_changed": false, "similarity": 1.0},
  "change_class": "moved",
  "correction": false,
  "state_change": null,
  "withdrawal": null,
  "provenance": {"...": "..."}
}
```

**Only healthy runs publish.** Constanto checks each day's collection before it
publishes anything. A run that looks broken, such as one with blank texts or half the
usual documents, is quarantined, and one that would change an unusual share of a
source's documents is held for review. Neither reaches the feed, so a parser fault does
not show up as a false change.

### What kind of change it is

`change_class` tells you what changed in a provision, so you can read a new amount first and a new
quotation mark later. The feed and webhooks carry every class.

| `change_class` | Means |
| --- | --- |
| `text` | the words changed |
| `added`, `removed` | the provision is new, or gone |
| `repealed` | the provision is still listed, and its text now only says that it was repealed |
| `figures` | only numbers changed: an amount, a date, a percentage |
| `reference` | only the number of an article, law or publication it refers to changed |
| `moved` | the provision has another number or place, and the same text |
| `punctuation` | only a mark changed at the end of a line, before a list or in a heading |
| `formatting` | only the look changed, such as the style of quotation marks |
| `correction` | our text was corrected, and the law did not change |

A comma inside a sentence, a capital or a single letter can change what a law says, so those are `text`.
`change_class` is null for an event about a whole work or version, for older events, and when no class could be given. New classes can be added: treat one you do not know as `text`.

## 2. Reading the feed with a cursor

1. Start at the beginning, or at the end if you only want new changes:

    ```bash
    curl -s -H "Authorization: Bearer $LAWC_KEY" "$LAWC_API/v1/changes?start=latest"
    ```

2. Each page answers `{"data": [...], "has_more": ..., "next_cursor": "..."}`. Store
   `next_cursor` once you have processed the page.

3. Ask for the next page with it:

    ```bash
    curl -s -H "Authorization: Bearer $LAWC_KEY" "$LAWC_API/v1/changes?cursor=<next-cursor>"
    ```

4. When `has_more` is false you are at the end. Keep the `next_cursor` and poll with it
   later. Sources publish once a day, so polling more often than hourly gains nothing.

`next_cursor` is always set, even on an empty page. `limit` sets the page size (1 to
1,000, default 100).

## 3. What a cursor promises

- **Never a repeat, never a gap.** Constanto makes event ids visible in increasing
  order and reads each page in one snapshot, so an event published while you read a
  page appears on a later page.
- **Opaque.** Send a cursor back unchanged. Never build or parse one: what it holds may
  change without notice.
- **Durable.** A cursor does not expire.
- **One endpoint.** A cursor from `/v1/changes` works only on `/v1/changes`. Any other
  endpoint answers `422`.
- **A position in the whole feed.** The same cursor works with any filters
  (`jurisdiction`, `source`, `class`, `type`, `work`), and an event's own `cursor`
  resumes the feed right after that event. A filtered page that matches nothing still
  moves your cursor past the events it skipped.

`class` keeps the events of works that are of that [class](versions.md#9-what-a-text-is-class-and-kind)
now: `class=legislation` leaves guidance out. A document's class can change without an
event, so a filter or a watch on a class can start or stop matching it.

To catch up after an outage, keep reading from your last stored cursor until `has_more`
is false.

## 4. Withdrawals

A `withdrawn` event tells you to delete your copy, or stop showing it. A source can
withdraw a document, where it signals withdrawals, and Constanto can take one down. The event's `withdrawal.reason` is `source_withdrawn` or
`takedown`, and its `provenance` is null because the text is no longer served.

Once a work is withdrawn, the feed keeps only its `withdrawn` events: one for the work,
and one for each version withdrawn before it. Its earlier events are no longer served,
so a client that reads past them later sees only the withdrawal.

## 5. A text that is no longer current

A source can keep a text online and mark it as no longer current. Constanto keeps
serving it, with its history, and the feed has one `state_changed` event:

```json
{
  "kind": "state_changed", "scope": "expression",
  "work": {"id": 8, "class": "guidance", "...": "..."},
  "version": {"id": 31, "native_id": "2026-03-02.5c1f77ab", "state": "no_longer_current",
              "state_since": "2027-01-11", "page_url": "https://www.example.org/guidance/page",
              "...": "..."},
  "state_change": {"before": null, "after": "no_longer_current"}
}
```

- When the source takes its mark back, another event has `after: null`.
- A document that has the mark when Constanto first reads it has only its `added` event,
  which carries the `state`.
- An event keeps the `state`, `state_since` and `page_url` of its own moment. The version
  itself has them [as they are now](versions.md#11-a-text-that-is-no-longer-current-state).

## 6. Other ways to see changes

- **One law between two dates:** `GET /v1/works/<work-id>/diff?from=&to=` gives the
  structured diff with a redline. It uses the same comparison as the feed, with one
  exception: a very large diff does a bounded amount of work, and then a provision that
  both moved and changed shows as `removed` plus `added` where the feed says
  `renumbered`.
- **Pushed to you:** a [watch](webhooks.md) sends each matching event to your URL
  within about a minute of its publication.
