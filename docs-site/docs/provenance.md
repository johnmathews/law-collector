# Provenance

law-collector's copy of a law is never the authentic text. Every response that carries
a document's data says where it came from, under which licence, and where the authentic
version is, so you can pass that on and check what matters.

## 1. Not an official source

- **The authentic version is the official publication.** For the Netherlands that is
  the Staatsblad, Staatscourant or Tractatenblad, and for the EU the Official Journal of
  the European Union.
- **Consolidated texts are for information only.** The Dutch Basiswettenbestand and EU
  consolidated legislation combine a law with its amendments. The EU publishes its
  consolidated texts for information only, and both publishers exclude liability for
  their accuracy.
- **A copy can be wrong or late.** law-collector converts each source's files into
  provisions, and a source can lag the official publication. Some amendments may not be
  applied yet (`unapplied_effects`), or a newer version may be missing here
  (`missing_versions`, [versions](versions.md#7-laws-not-yet-up-to-date)).

Before anyone relies on a text for a legal decision, check it against the authentic
version. If you show law-collector's data to others, tell them it is a copy.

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
| `source_url` | where law-collector fetched the original file |
| `retrieved_at` | when it fetched it, in UTC |
| `sha256` | the SHA-256 of the original file's bytes. law-collector keeps that file, so the text can be traced to exactly what the source served |
| `licence` | the licence the source publishes under: `name` and `url` |
| `attribution` | the text you must show with the data |
| `authoritative` | whether the source says this text has legal force. The Official Journal does, and consolidations do not. Even when it is true, law-collector's copy is not the authentic version |
| `authentic_url` | a link to the authentic publication, such as the Official Journal's PDF, when there is one |
| `integrity` | whether the file matched the hash its source declared for it: `verified`, `unverified` or `none` (below) |

**`integrity`.** Some sources publish a hash of each file, so a copy can be checked
against it. The Basiswettenbestand does, in each law's manifest.

- `verified`: the file law-collector fetched matches the hash the source declared.
- `unverified`: the source's record is out of date. Its declared hash and size both
  differ from the file it serves, usually because the source re-rendered the file later
  and never updated the record. law-collector keeps the file the source serves now, but
  cannot check it against an independent hash. Treat the text as you would any copy, and
  check the authentic version where it matters.
- `none`: the source declares no hash, or law-collector collected this copy before it
  recorded the check. Nothing was compared.

A `withdrawn` change event carries no provenance, because its text is no longer served.

## 3. Your duties when you use the data

- **Show the attribution.** Wherever you show data from a source, show its
  `attribution` text, to your own users included.
- **Keep to the licence.** The [coverage pages](coverage/index.md) name each source's
  licence and link to it.
- **Say it is a copy,** and point to the authentic version (`authentic_url` where it is
  set).
- **Delete withdrawn texts.** When a `withdrawn` event arrives, delete or stop showing
  your copy ([changes and cursors](changes.md#4-withdrawals)).

The terms of service, still being drafted, will set these duties formally, with the
no-warranty and liability terms.
