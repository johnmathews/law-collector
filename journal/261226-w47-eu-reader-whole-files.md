# The EU reader keeps whole pages, reads all six Formex versions and refuses files too big to parse

> Purpose: record what stopped the EU backfill of 2026-12-21, what the survey of its stored files found, and what changed in the reader.

## 1. What happened

The backfill of acts in force was killed on 2026-12-26 at the container's 1 GiB, near its end. One XHTML file of 130 MB holds 1.55 million elements, and its tree needs about 1.5 GB. Reading the stored files to plan the recovery turned up three more faults, none of which had raised an alarm:

- **Text lost.** An OJ page can hold the act, then each annex or agreement, in containers of their own. The reader kept the first. In a sample of 800 accepted pages, 210 had lost more than a fifth of their text.
- **Two versions refused.** `formex-01` and `formex-04` were not declared, so 6,582 files were refused.
- **Nothing logged.** One-off commands never set up logging, so five days of refusals were invisible.

No published text was affected: every live EU text comes from Formex.

## 2. What was decided

- **Each later document of a page is one provision.** Its articles stay lines of its text, so an agreement's Article 1 never collides with the act's. An annex keeps its own number (`anx_II`); a protocol, an agreement or an unnumbered annex is `doc_<n>`, by its place. That place is in the path only, not in `number`, and a part stays in the label (`anx_IIIB`, `anx_7-A-1`). The first version numbered them all as annexes, and the review found a protocol serving as `anx_1` while Annex 1 became `anx_1@2`.
- **No text node is dropped.** The review also found loose text in a container lost. The reader now takes every text node outside the page furniture.
- **The first language of a header is the edition's.** `DE EN EN EN` stands beside the German journal title.
- **At most 450,000 elements a file, or a whole ZIP**, counted from the tags before a tree is built. That peaks near 470 MB. Five files of two acts are over it and count as failures. Dropping unused attributes saved only 15%, so it was not worth the code.
- **Images no longer count towards a ZIP's size bounds.** W36 had kept them in; that refused 47 files of 12 acts with at most 2 MB of XML. The reader refuses to open an image, so its size costs nothing.
- **Byte bounds** too: 40 MiB for an XHTML page, 32 MiB for one XML file of a ZIP and 64 MiB for all of them. Few elements can still hold much text.
- **One-off commands log to stderr**, without a line for each request.

## 3. How it was checked

- The fixed reader parsed all 11,825 stored files, as 13,357 documents, offline. Of 6,689 XHTML documents, 4 failed (0.06%); of 6,668 documents refused before, 27 (0.40%). The result was the same in a container limited to 1 GiB.
- The 31 failures: 15 files in a language nobody asked for, 8 ZIPs with one XML file over 64 MiB, 4 without a date, 4 over the element limit.
- The whole path peaked at 608 MB in 1 GiB, on a run holding the largest files.
- Every character of every text node outside the page furniture is in a provision, in all 5,161 XHTML files read. Left out on purpose: article lines that only repeat the number. No Formex file lost more than a fifth of its words.
- Old and new reader agree on 400 accepted Formex files. On 590 single-document pages only the journal's header line went.
- Every one of 5,150 table rows with footnotes kept its cells, and all but 4 of 268,130 without.

## 4. Left open

Three acts are too large for a reader that builds a tree: 32019R0439, 32018R0688 and 32012D0196. So is one 130 MB page. They need a streaming reader.
