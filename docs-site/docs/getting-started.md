# Getting started

This guide takes you from an API key to the text of a Dutch regulation as it stood on a
given date, then to what changed in it. Each step shows the request and a shortened
response.

## 1. What you need

- **An API key.** Constanto is in an invite-only beta, and its operator issues the
  keys. A key looks like `lawc_k3v9q2m8x1ab_V7cK...` and is shown to you once.
- **The API's address,** written `https://<api-host>` below.
- **curl,** or any HTTP client.

Put both in your shell once:

```bash
export LAWC_API="https://<api-host>"
export LAWC_KEY="<your-api-key>"
```

## 2. Check your key: the sources

```bash
curl -s -H "Authorization: Bearer $LAWC_KEY" "$LAWC_API/v1/sources"
```

```json
{
  "data": [
    {"key": "nl_bwb", "name": "Basiswettenbestand (BWB)", "jurisdiction": "NL",
     "description": "Dutch consolidated legislation: acts, decrees, regulations and treaties, every version.",
     "extents": [],
     "licence": {"name": "CC0 1.0 Universal (legislation carries no copyright: Auteurswet article 11)",
                 "url": "https://creativecommons.org/publicdomain/zero/1.0/"},
     "attribution": "Bron: Basiswettenbestand, wetten.overheid.nl",
     "status_url": "/v1/sources/nl_bwb/status"}
  ]
}
```

A `401` means the key was not accepted: the body says why ([keys and quotas](authentication.md)).

## 3. Find a law by its official identifier

Paths take Constanto's own work `id`. `GET /v1/resolve` finds it from any identifier
a source uses, such as a BWB id, a CELEX number or an ELI:

```bash
curl -s -H "Authorization: Bearer $LAWC_KEY" "$LAWC_API/v1/resolve?id=BWBR0039792"
```

```json
{
  "data": [
    {"work": {"id": 1, "source": "nl_bwb", "jurisdiction": "NL", "class": "legislation",
              "type": "ministeriele-regeling", "native_id": "BWBR0039792", "url": "/v1/works/1"},
     "version": {"id": 3, "title": "Regeling vergoedingen militairen DSI", "valid_from": "2026-12-05"},
     "unapplied_effects": [], "unapplied_effects_total": 0, "missing_versions": []}
  ]
}
```

The match is exact and case-sensitive. To search by title words instead, use
`GET /v1/works?q=`, and for the text of provisions, `GET /v1/search?q=`. Both take
`class=legislation` to leave everything else out
([what a text is](versions.md#9-what-a-text-is-class-and-kind)).

## 4. Read the law as of a date

```bash
curl -s -H "Authorization: Bearer $LAWC_KEY" "$LAWC_API/v1/works/<work-id>?as_of=2026-12-05"
```

```json
{
  "work": {"id": 1, "native_id": "BWBR0039792"},
  "as_of": "2026-12-05",
  "language": "nl",
  "version": {"id": 3, "valid_from": "2026-12-05", "valid_to": null, "provenance": {"...": "..."}},
  "provisions": [
    {"path": "/Artikel1", "number": "1", "heading": "Begripsomschrijving",
     "text": "In deze regeling wordt verstaan onder: ...", "sha256": "5c0e..."}
  ],
  "unapplied_effects": [],
  "unapplied_effects_total": 0,
  "missing_versions": []
}
```

Without `as_of` you get the version valid today in the law's own jurisdiction. Every
response says which date it used. [Versions and `as_of`](versions.md) explains which
version a date selects.

## 5. See what changed

```bash
curl -s -H "Authorization: Bearer $LAWC_KEY" \
  "$LAWC_API/v1/works/<work-id>/diff?from=2026-12-04&to=2026-12-05"
```

The answer lists each provision that differs (`added`, `removed`, `modified` or
`renumbered`), with its text before and after, and a `redline_html` fragment that marks
deleted words with `<del>` and inserted ones with `<ins>`. Every character of the
source's text in that fragment is escaped, so you can insert it into a page as it is.
For a very long provision, or a very large diff, the fragment is coarse: the whole old
text in one `<del>` and the whole new text in one `<ins>`. The `redline` field says
which (`fine` or `coarse`).

## 6. Follow every change

To keep a copy up to date, read the change feed, `GET /v1/changes`, with a cursor
([changes and cursors](changes.md)), or let Constanto push each change to you
([webhooks](webhooks.md)).

## 7. Before you show a text to anyone

- Show the source's attribution text, which every version carries in
  `provenance.attribution`.
- To link to the original, use `provenance.source_url`, or `provenance.authentic_url`
  where it is set ([provenance](provenance.md)).
