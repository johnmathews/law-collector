# Removed and new text in one publication

**Question:** some Dutch publications change a law by showing it with the old words crossed out and the new words underlined. How does our text hold that? The look with colours stays as decided on 1 January 2027 (ChangeHighlight).

**Status:** decided

**Link:** https://claude.ai/artifact/PqZqqumq1TiKZNzfCRpCwQ

## Options

- **A. Both, between signs:** `[-old-]{+new+}`. (Recommended: a customer who reads only the text loses nothing, and a program can tell old from new.) Search has to skip the signs and the old words.
- **B. Both, between words:** `[verwijderd: old][toegevoegd: new]`. Clear to a person, long where many small words change.
- **C. Only the new words.** Reads well and search works as it is, but the text does not say what changed.

The examples are article 1 of Staatscourant 2025, 21885 and Annex XXIV of Staatscourant 2026, 46054, cut short. The two pictures are parts of the official PDF files.

## Decision

**2 January 2027, 13:55 CET, the owner: "A".** Both, between signs.

## Rounds

- **1, 2 January 2027:** the first options.
