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
- **With right names, the names decide.** The numbers could also show two annexes under each
  other's names, but none was found, and the EU gives an annex and its appendix the same
  number in some acts. A rule for a case never seen would only add risk.
- **A description sheet is never text,** wherever it turns up.
