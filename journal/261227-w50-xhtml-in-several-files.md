# An act whose XHTML is several files is fetched as one ZIP

> Purpose: record why 113 EU documents could not be downloaded, how they are read now, and what was left open.

## 1. What happened

The rerun of the EU backfill (run 40, published on 2026-12-27) missed 113 documents of 38 acts in force. CELLAR had answered each XHTML request with HTTP 300: the language's text is stored as several files, and the answer lists them. In the one read in full, they are a Council decision and the agreement it signs. For 36 of the 38 the English version is one file and was published, so only Dutch, German and French were missing.

Eight requests on 2026-12-27 showed the way out. The end-user manual documents an Accept header that returns all the files of a language in one ZIP, and it works on the same URL.

## 2. What was decided

- **One extra request, only after a 300** to the XHTML request. A second 300 is a failure.
- **The files are read as one page**: the first is the act, each later one a provision (`anx_<n>` or `doc_<n>`), as W47 reads several documents on one page.
- **The order comes from the file names**, which carry the OJ page. The ZIP's own order was wrong in the recorded example. A ZIP that leaves the order in doubt is refused, as is one with a member that is neither HTML nor an image, or with a file that gives no text. The review found the last case: an act that is only an image would have vanished, and its agreement stood alone. The refused file stays stored for a re-parse.
- **The reference still says `application/xhtml+xml`.** Reuse of a dead run (W48) matches on it, and the ZIP is only the way CELLAR delivers that format.
- **One bounded ZIP reader for both kinds.** The Formex reader's class became `BoundedZip`, with the suffix it reads and its name in messages as parameters. A second copy of the zip-bomb checks would have been one to forget.
- **A file with a NUL byte is refused.** A security review of the change found that the entity check reads bytes while the parser reads characters, so a UTF-16 file could declare entities unseen. Formex files had the same gap. No EU file is known to have used it.

## 3. How it was checked

- 40 new tests, 34 of them seen failing first; the others guard behaviour that had to stay or was already right. The Formex tests pass unedited, and the 13 earlier golden files give the same result.
- In the real ZIP, all 17,429 characters outside the page headers are in the provisions, in order.
- At the size limit the reader peaks at 388 MB, against 374 MB for a single page.
- Not checked: the other 112 documents. Three listings were read and one ZIP was downloaded. A name of another shape will show as a parse failure.

## 4. Left open

The 113 documents still have to be collected. No command asks for named works, and run 40 is published, so its files cannot be reused. The first option to size is the sweep by modification date over the 16 days on which those acts were last changed.
