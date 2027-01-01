# W39: nl_op parses STOP BesluitCompact

> Purpose: record why nl_op now reads the STOP text model `BesluitCompact`, what changed and the calls made.

## 1. What quarantined

The nl_op backfill probe of 2026-12-17 discovered 315 publications and parsed 314. The one failure was `stcrt-2026-45465`, a ministry's draft project decision ("Ontwerp-Projectbesluit KRW IJssel, maatregelen Fraterwaard"), delivered in STOP with the schema name `stop-uitlevering/1.2.0/BesluitCompact`. That name was not in `source.toml`, so the run counted it as schema drift and was quarantined, and `parse` refused the file. W31 had named `BesluitCompact` as the likely next text model (`docs/sources/nl-op.md` §5).

## 2. Decision

The owner chose to teach nl_op the new text model and then rerun the day, rather than skip unknown text models. Skipping would let any later model pass unread; drift detection exists to stop exactly that.

## 3. What changed

- **`source.toml`** lists `stop-uitlevering/1.2.0/BesluitCompact` (ten names now). The parser needed no new path: `stop.py` renames STOP elements whatever the text model is. A `BesluitCompact` holds the decision's parts directly (`RegelingOpschrift`, `Aanhef`, `Lichaam`, `Sluiting`, `WijzigBijlage`, `Motivering`), where a `BesluitKlassiek` wraps them in a `RegelingKlassiek`, and the builder reads both the same way.
- **Provisions follow the BesluitKlassiek path.** The `Artikel` and the `WijzigArtikel` are units (`artikel-1`, `artikel-2`). In this file the annex (`WijzigBijlage`) is free text (`RegelingVrijetekst`, the project decision itself), so the closing, the annex and the motivation form one block, `tekst-2`, as the explanatory note of a `BesluitKlassiek` does. A STOP `Divisie` is not a unit, so their sections stay lines in that block. No new provision model was invented; whether a long annex or motivation should split into units is a question for a later unit, across all STOP text models at once.
- **An annex with articles reads differently** (gate round 1). An amendment decision's annex carries a regulation with `Artikel` elements, and each becomes a unit between the decision's own articles and the motivation; a number already taken (the decision's `Artikel 1`) gives a positional key. An invented test pins `tekst-1`, `artikel-1`, `artikel-2`, `tekst-2`, `artikel@3`, `artikel@4`, `artikel-3`, `tekst-3`. The backfill will meet that shape; no real sample has been read yet. The parser needed no change for it.
- **Two inline elements.** `strong` (it opens each list item of the annex) and `ExtIoRef` (a reference to an information object, the sibling of the already mapped `IntIoRef`) were not renamed, so each broke its sentence into two lines. Both now map to their inline counterparts (`nadruk`, `extref`). No existing fixture uses either; all 17 expected files are unchanged.
- **Golden fixture `stcrt_stop_compact`.** The production file (184,434 bytes, sha256 checked) trimmed to 11,520 bytes by cutting whole elements, every kept byte the source's in order: the metadata, masthead, preamble, both articles, the closing, two sections of the annex with Bijlage I, and two of the motivation. The signing official's name is replaced by "Mevrouw mr. X. Voorbeeld" so no real person is in the public repository. The repository's metadata record was not kept with the file, so it was recorded on 2026-12-22 with one request through the fetch layer (`metadata/metadata.xml` on the repository host, the record nl_op's `fetch` reads; answered 200 on the first attempt) and put in the reference's hints unedited (gate round 1; a first version wrote the entries by hand). Its rubriek is "ruimtelijk plan of omgevingsdocument".
- **Tests** (red first): the parsed work and provisions, the annex and motivation in the closing block, `strong` and `ExtIoRef` continuing their line, and a made-up `BesluitOnbekend` or a versioned `BesluitCompact-9.9.9` still refused as drift. The old drift case that used `BesluitCompact-1.3.0` as the unknown model now uses `BesluitOnbekend`.
- The full production file parses into four provisions, none blank, and the sniff names it `stop-uitlevering/1.2.0/BesluitCompact`.

## 4. Next

- Rerun the backfill day 2026-12-17 on the server once this is released, and confirm 315 of 315 parse.
