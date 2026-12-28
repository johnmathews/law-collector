# Every text of a Formex ZIP, once (W57)

2026-12-28. The EU reader lost text without any error. A check that compares the letters of
every stored file with the document made from it now finds none missing, apart from the
limits listed in `docs/sources/eu-cellar.md` §5.

## What was wrong

- **Included files were skipped.** A file can say "the text of that file goes here". An
  amending act does so with the annex it replaces: 8,356 of the published documents missed
  such a text.
- **Appendices came twice** when the sheet lists them inside their annex: 1,053 documents.
- **Notes were dropped** in table cells, in other notes, and in headings.
- **Numbers were dropped.** "2. (a) Member States…" was stored as "(a) Member States…". It
  affects 1% of the published files, and 14% of the consolidated ones read so far.

## Decisions

- **The reader refuses a ZIP with a text it did not read.** The old reader could not tell
  that something was missing, which is why this took so long to find.
- **An included annex is part of the provision that quotes it.** Its own title stays text: it
  is the number in the act being amended.
- **An included annex that stands alone between the blocks is an annex** (31 files). The
  review asked for "never", so that no text beside an include could be lost. The stored files
  showed whole acts and annexes there, and none with text beside it.
- **The act's own provisions get their paths first.** In UN Regulation 154 the included
  appendices 1 and 2 had taken the paths of the act's annexes, parts A and B.
- **A named file that is not in the ZIP is a warning, not a refusal.** The rest of the act is
  right, and the file will not appear by trying again.
- **Four losses stay for now** and are listed as known limits. The operators in formulas are
  the one that matters: showing a formula in plain text needs a design of its own.

## What it taught

The review found six faults that no stored file has: words around an include, two numbers
that became one, an annex read as the act when the act's file is missing. A count over all
files proves the past, not next week's file, so each has a test now.

Golden fixtures and samples had not shown any of this. Counting every letter, over all
files, did. Codes without letters (a quotation mark, a plus sign)
need their own count.
