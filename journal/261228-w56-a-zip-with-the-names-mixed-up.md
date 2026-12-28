# A Formex ZIP with the names mixed up (W56)

2026-12-28. In some of CELLAR's Formex ZIPs the file names are on the wrong files. The
reader trusted the names, so it read the description sheet as the act.

## What it did

- **Wrong text, no error:** 36 of the first 3,524 documents of the consolidated backfill
  held a title and some numbers where the law should be. One OJ act, Decision 2013/410/EU,
  was already published that way in four languages.
- **Refused:** 13 files failed on a NUL byte. The `.xml` names were on TIFF pictures.

## Decisions

- **Contents decide only when the names are proven wrong.** Every other ZIP reads as before.
- **The files' own numbers give the order of several texts.** The first proposal refused
  such ZIPs because "nothing in the files says which annex is which". That was wrong: each
  file of an OJ act states its number, and the sheet lists the same.
- **With wrong names, any doubt is a refusal.** A missing document is counted and can be
  read later. A wrong text is not noticed.
- **An annex listed as the act is a wrong name too.** The review asked for it, and the stored
  files had it: four of the first 33,108 published ZIPs, all of early 2015, all wrong.
- **Two annexes under each other's names stay unnoticed.** Their numbers could show it, but
  the reader does not read nested appendices right yet. That comes first.
- **A description sheet is never text,** wherever it turns up.
