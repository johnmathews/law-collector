# Dutch publications: removed words, and tables that keep their columns

The owner asked why stcrt-2026-46054 was missing. Our reader refused a whole publication as soon as one
passage in it was marked as removed: 94 publications since 2023, each an act that changes a law by showing it
with the old words crossed out and the new ones underlined.

**Decisions**

- **Our text keeps both, between signs:** `Richtlijn [-79-]{+2009+}`. The owner chose this from three options
  on a mockup. Only the new words, as for EU laws in force, would leave out what the act says.
- **A version says that its text has signs** (`marked_changes`). One EU document on the development machine has
  `[-2% to -7%]` by itself, so the signs alone prove nothing. A marked publication with a sign of its own is refused.
- **Tables in the same change.** Every value of a table row stays behind as many separators as its column says, as for
  the EU source. Acts that show a change in place often do so in tables.
- **A removed article gives up its path.** The article that has the number now gets `artikel-3`.

**How it was checked:** by a walk over the publisher's XML that shares no code with the reader: the same letters
in the same order and of the same kind, and each table value in its column, in all 99 STOP files here. Two readers
broken on purpose were caught.

**Whole sections.** `<Verwijder>` and `<VoegToe>` say of a whole section that it goes or comes. The official print of
stcrt-2025-21885 shows how, so the official print is one of the things to compare with.

**Left for later:** the mark for publications that come in late.

**Collecting one publication by name.** `lawc backfill nl_op --route sru --works stcrt-2026-46054` asks SRU for one
publication by its identifier. Until now only whole days could be collected, and a weekday has about 700 publications. Tried
on the development machine with the recorded search answer and the stored file: three requests, published at once with
one `added` event, and a second run adds nothing.

**Corrections from storage.** `lawc reparse nl_op --expressions FILE` works now, as for the EU source. The stored metadata
record gives the reference, and a correction takes `marked_changes` together with the text, so a text never has signs
without the word that says so.

**Search.** A text with signs has a second search vector: of the text as it read, and of the text as it will read. A new
expression in the vector that every row has would rewrite the largest table and its index under a lock. A second column
costs nothing for the other rows. Measured on 172 marked provisions of 94 publications: the largest vector takes 162 KB of
the 1 MB that Postgres allows, and filling it takes at most 0.2 seconds. Since unchanged words stand in both readings, such a text ranks
somewhat higher.
