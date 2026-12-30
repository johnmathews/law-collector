# W74: the EU collects daily

> Purpose: record what had to be true before eu_cellar's schedule was switched on, how that was checked, and what stays open.

## 1. What was decided

John decided on 2026-12-29: the EU goes on daily without asking again, once the catch-up is published and checked, and only if the EU has not blocked us. Anything odd is asked first.

`docs/sources/eu-cellar.md` §4.6 has the runs, the figures and the documents that are missing.

## 2. What was checked

- **Every catch-up run is published and checked:** runs 58 to 68. None was held, and none met a 403, a 429 or a bot check. In run 59 CELLAR answered HTTP 500 often enough that the pace went from 40 to 20 requests a minute for an hour, as it should.
- **The start of the first scheduled run** is 2026-12-28 16:55 CET: run 68's start less 48 hours, read from the live database after that run. Before it, the last publishable run that was no backfill was run 4 of 2026-12-17.
- **Two runs on the same laws.** Runs 66 and 68 took the daily route on the code of W78. Between them nothing published disappeared (212,874 documents compared), and the second run reported no change of a law. One value got poorer: 32023D2447 had 2 amending acts, and 1 again half an hour later. So these acts are now joined, like titles.
- **The recount.** Every Formex file of the backfill was read again with today's reader and compared, provision by provision, with the hashes in the database: 158,024 of 158,036 are equal. The other 12, of 3 acts, keep an older text, because today's reader refuses their files. The rest of the 211,920 published EU documents were read by today's reader in runs 51, 55, 58 and 59. The 34,563 documents of run 55 were also compared text by text. 335 differ from what was staged, all through the storage's own clean-up (Unicode form, invisible characters).

## 3. The points that waited for the switch-on

| Point | State |
| --- | --- |
| Re-read run 7's failures first, because daily runs can block a re-read (W41) | done: run 43 read them again, and 341 were published. eu_cellar never withdraws, so its daily runs cannot block a re-read |
| Works whose CELEX number or text formats are missing in CELLAR's answer for a time | done: the look-back (W71) |
| Consolidated texts without exactly one base CELEX number: count them | done: 1 of 15,245 in force, 02021D0512-20231227 (`lawc compare`, 2026-12-29). It is not collected, and each run counts such works as `no_base_act` |
| A metadata answer that reaches the endpoint's 10,000 rows may be cut short | done: the collector asks for that batch again in two halves |
| The time of a mass re-ingestion in §7 (W19) | done: §7 says 32 hours since W55 |

## 4. What stays open

- **425 documents are missing.** 393 are too large: the reader needs to work in pieces for them. 65 versions of the regulation on pesticide limits (32005R0396) are the largest group. 15 cannot be delivered by CELLAR.
- **A document that a daily run refuses is not tried again** after a fix of the reader. It takes `lawc backfill --works`.
- **A text that moves to another base act** can be published twice by the normal part of a run. It is probably rare.
- **The EU's search leaves things out for a time**, in its lists and in its descriptions. What is published is safe from that (`261230-w78-what-an-answer-leaves-out.md`), and the look-back asks again for 14 days. What stays out for longer only `lawc compare` finds.
- **294 consolidated laws lack titles** in other languages, 2,183 in all. Before W78 the version read last decided the titles of the whole law. Reading them again by name brings most of them back, after the first seven daily runs.
- **4 laws are stored again at every reading.** CELLAR makes their ZIP files anew, with another time inside and the same content.
- **A quiet day can still be quarantined** by a too large act or a file in another language: 4 of 25 documents is 16%.
- **The first seven daily runs** are watched against a count from the source (`docs/sources/README.md` §5).
