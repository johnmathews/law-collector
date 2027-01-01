# Provenance

Every text in Constanto comes from an official source. Every response that carries a
document's data says which source, when Constanto collected it and under which licence, so
you can trace any text to the original file and show your own users where it came from.

## 1. Where the texts come from

- **Official publishers only.** Dutch law comes from the Basiswettenbestand, the national
  gazettes (Staatsblad, Staatscourant and Tractatenblad) and the parliamentary papers. EU
  law comes from the Publications Office of the European Union, which publishes the
  Official Journal. The [coverage pages](coverage/index.md) list every source.
- **The original is kept.** Constanto stores the exact file each text was made from, with
  its SHA-256 and the address it came from.
- **History is kept.** A new version never overwrites an earlier one, so you can read a law
  [as of a date](versions.md) and [see what changed](changes.md).
- **Checked before it goes live.** Constanto checks each day's collection, and holds it back
  when something looks wrong.

In exceptional cases a text or an update can be wrong or late.

## 2. The `provenance` object

Every `version` object carries one, so every work, provision, diff side, list item,
search hit and change event has it:

```json
"provenance": {
  "source": "nl_bwb",
  "source_url": "https://repository.officiele-overheidspublicaties.nl/bwb/...",
  "retrieved_at": "2026-12-14T15:24:43Z",
  "sha256": "490e35a1...",
  "licence": {"name": "CC0 1.0 Universal (legislation carries no copyright: Auteurswet article 11)",
              "url": "https://creativecommons.org/publicdomain/zero/1.0/"},
  "attribution": "Bron: Basiswettenbestand, wetten.overheid.nl",
  "authoritative": false,
  "authentic_url": null,
  "integrity": "verified"
}
```

| Field | Holds |
| --- | --- |
| `source` | the source's key ([coverage](coverage/index.md)) |
| `source_url` | where Constanto fetched the original file |
| `retrieved_at` | when it fetched it, in UTC |
| `sha256` | the SHA-256 of the original file's bytes. Constanto keeps that file, so the text can be traced to exactly what the source served |
| `licence` | the licence the source publishes under: `name` and `url` |
| `attribution` | the text you must show with the data |
| `authoritative` | whether the source gives its own publication legal force. An act in the Official Journal has it. A consolidated text, which combines a law with its amendments, is published for information |
| `authentic_url` | a link to the publication with legal force, such as the Official Journal's PDF, when the source names one |
| `integrity` | whether the file matched the hash its source declared for it: `verified`, `unverified` or `none` (below) |

**`integrity`.** Some sources publish a hash of each file, so a copy can be checked
against it. The Basiswettenbestand does, in each law's manifest.

- `verified`: the file Constanto fetched matches the hash the source declared.
- `unverified`: the source's record is out of date. Its declared hash and size both
  differ from the file it serves, usually because the source re-rendered the file later
  and never updated the record. The text is what the source serves now, and there is no
  current hash to compare it with.
- `none`: the source declares no hash, or Constanto collected this copy before it
  recorded the check. Nothing was compared.

A `withdrawn` change event carries no provenance, because its text is no longer served.

## 3. Using the data

- **Show the attribution.** Wherever you show data from a source, show its
  `attribution` text, to your own users included.
- **Keep to the licence.** The [coverage pages](coverage/index.md) name each source's
  licence and link to it.
- **Delete withdrawn texts.** When a `withdrawn` event arrives, delete or stop showing
  your copy ([changes and cursors](changes.md#4-withdrawals)).

The terms of service, still being drafted, will set this out formally.
