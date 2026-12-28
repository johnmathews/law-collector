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
- **A named file that is not in the ZIP is a warning, not a refusal.** The rest of the act is
  right, and the file will not appear by trying again.
- **Four losses stay for now** and are listed as known limits. The operators in formulas are
  the one that matters: showing a formula in plain text needs a design of its own.

## What it taught

Looking at samples had found nothing for two weeks. Counting every letter, over all files,
found four kinds of loss in one night. Codes without letters (a quotation mark, a plus sign)
need their own count.
