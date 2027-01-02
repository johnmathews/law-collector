# GOV.UK

**Status:** active. **Last updated:** 2027-01-02. **Last verified:** 2027-01-02 (§4 to §7: [the collector](../../tests/collectors/uk_govuk/test_govuk_copies.py), [its files](../../tests/collectors/uk_govuk/test_govuk_files.py), [its settings](../../tests/collectors/uk_govuk/test_govuk_source_config.py)). **Covers:** `src/lawc/collectors/uk_govuk/**`. **Supersedes:** none.

> Purpose
>
> How law-collector keeps a daily copy of chosen GOV.UK documents: what may be used, what the API gives, which
> documents and files are asked each day, when a copy is not complete, what it costs, and how the first one is made. There is
> no reader yet (`collect_only`, [collectors §6.6](../collectors.md#66-keeping-daily-copies-without-publishing-collect_only)).

## 1. Why a copy every day, and of what

GOV.UK serves only the current text of a document. An archived section of an HMRC manual even loses its text. So a day
without a copy is a day of history that cannot be had later.

The types to ask for are a setting, `[document_types]` in `source.toml`. Counted on 1 January 2027:

| Type | Live | Withdrawn |
| --- | --- | --- |
| `hmrc_manual_section`, `hmrc_manual` | 86,207 and 255 | 0 |
| `consultation_outcome`, `closed_consultation`, `open_consultation`, `consultation` | 6,428, 1,090, 81 and 1 | 27, 14, 0 and 0 |
| `cma_case` | 2,603 | 0 |
| `statutory_guidance` | 1,324 | 299 |
| `regulation` | 813 | 94 |
| `detailed_guide` | 10,665 | 1,649 |
| `manual_section`, `manual` | 2,669 and 176 | 0 |

The first copy, a day later, had 114,392 documents and 5,550 attachments that are pages of their own, 2,264 of all these withdrawn. "Regulation" is not law in
general: the samples are articles on military aviation and rules for exams.

**Left out:** `guidance` (25,539), `guide` (862), calls for evidence (756), `government_response` (642) and `statutory_instrument`
(361).

**Not switched on** (`enabled = false`). It waits for a first copy by hand (§7). The owner approved the types and the rate on
1 January 2027. Each is one place in `source.toml`.

## 2. Access and rights

- **Licence:** the Open Government Licence v3.0. GOV.UK's page on reuse says: "To reuse content published on GOV.UK you must meet
  the conditions of the Open Government Licence". All content is under it "except where otherwise stated". It allows commercial use
  with the source named: `attribution` in `source.toml`. The licence does not cover logos or the work of third parties.
- **`robots.txt`,** read on 1 January 2027, forbids every client `/*/print$` and `/search/all*`. Neither touches `/api/search.json` or
  `/api/content/…`, the only two addresses that are asked. GOV.UK also says: "You can scrape GOV.UK as long as you respect our
  robots.txt policy".
- **What is never asked:** any other page of the site, and any host but the file server. The addresses of documents come from answers of the
  portal, so each is checked twice. The collector refuses one with a part `.` or `..`, a backslash, a space or a control character, however it
  is encoded, and looks at the finished address once more. The fetch layer asks nothing outside `only_paths`, also not after a redirect
  ([fetch layer §3](../fetch-layer.md#3-host-policy-and-pace)).
- **The content API** publishes a limit of 10 requests a second. **The search API** is "unsupported" and may change
  without notice. It states no limit.
- **The file server,** `assets.publishing.service.gov.uk`, has no `robots.txt` (404) and publishes no limit. The owner approved
  the rate that it is asked at (§6) on 1 January 2027.
- **Who asks:** the User-Agent and the contact of the [fetch layer §2.3](../fetch-layer.md#23-who-we-say-we-are).

## 3. The API

From 59 requests, made on 1 January 2027 between 19:59 and 20:16 CET:

- **The search lists the set.** `filter_content_store_document_type[]` may be repeated. A page holds at most 1,500. Withdrawn documents come
  only with `debug=include_withdrawn`. With `attachments` among the fields, one page was 74 MB, so they are never asked for.
- **`updated_at` moves with every publication,** also for a small edit that leaves the public date alone. In the search it was 0 to 4
  seconds behind the document, and once 26 minutes.
- **It also moves without a visible change.** On 30 September 2026 most of the HMRC sections that were looked at moved at once.
- **A document** is JSON with the text in `details`. It has an `ETag`, and a 304 when nothing changed. The search has none.
- **An attachment that is a page of its own** is another document, named only by its parent. One held 167,000 characters, and its
  parent 1,300.
- **A withdrawn document** keeps its text and has a `withdrawn_notice`.
- **A document that moved** is a 200 with the type `redirect` and no text. A removed one is a 404. No 410 was seen.
- **A file** (PDF, Word) is named by its document: the address, the type, and `file_size` but for CMA cases. From 11 requests to the file server on
  1 January 2027, between 22:12 and 22:20 CET: `Content-Length` was equal to `file_size` (4 of 4), an unchanged file gives a 304, and an
  unknown address a 404 with JSON. INFERRED: a file that is replaced gets a new address. The address holds the time at which
  the file was made.
- **Translations** are not in the search list: none of 9,398 addresses ended in a language code. They are counted (§5) and not copied.

## 4. One copy

**First the whole list,** in about 78 pages with 50 documents of overlap, because a document that is published meanwhile moves the others.
A list that names fewer documents than it counts is read again, up to three times in all. Each reading has pages of another size, so that
the answers of all are kept and a later reading of the copy finds the same. A reading is also not whole when the number that the
search counts fell by more than 50, or fell so that the last page was not asked.

**Then the documents, one at a time:**

1. each one that the copies lack, or have in an older form: no complete copy before this one has a file of it, or its `updated_at` is
   later than one hour before that file came. Also each one without a date, and each with an `updated_at` at or after `since`;
2. **the slow pass:** one in 30 of the others. A hash of the address says on which day, by the London date on which the copy began, also when it is read weeks later. So the turns go on also while no copy is complete. It finds what
   changes without `updated_at`. A day without a run skips its part until the next round, so a document is asked at least once in 60 days,
   as long as no part is skipped twice;
3. after each document, its attachments that are pages, and then its files when its type is in `files_of` (§5). They come with their
   parent, and none is asked twice, whoever names it.

What follows from the first rule:

- **A change that the search names late** is asked on the day on which it is named, 10 hours or 9 days later, also when newer ones were named
  before it. The same holds after a search that stood still.
- **A day on which all is published again** is asked once. What came in the last 6 hours before a run (`overlap_hours`) is asked
  again by the next one.
- **A type that is added** to `[document_types]` is asked whole on its first day, so that copy can be complete.
- **An old answer** has an `updated_at` more than an hour before the change that the list names, when that change is at most 7 days older
  than the answer, or newer. A later try of the same copy asks for that document again. Of a change from longer ago there is nothing newer to wait for: the list and the
  document disagree, and the run counts that as `listed_with_another_date`. In 48 documents of 1 January 2027 the list was never
  more than 26 minutes ahead.
- **A small edit that the search never names** comes with the slow pass. In the first copy 417 documents had another date than the list. Of 170 guides
  asked again, 2 were 7 and 56 days newer than the list, with no new date of publication.
- **What can still come late,** until the slow pass: a change that the list never names.

**Complete** ([collectors §6.6](../collectors.md#66-keeping-daily-copies-without-publishing-collect_only)) also takes that the collector found no gap. These are gaps:

- the list names fewer documents than it counts, after three readings;
- a type has fewer documents than its number in `[document_types]`: 95% of the count of 1 January 2027. When GOV.UK really has
  fewer, a person lowers it;
- no document is withdrawn, or more than half of a type with at least 20;
- the newest change in the list is more than 7 days older than the start of the copy, so the search may stand still; or no document has a date
  that has passed. A date in the future does not count: one wrong date would hide for years that the search stands still;
- more than 20 answers are old (above): the portal gave texts from before the change;
- the number that the search counts fell while it was read, in all three readings;
- more than 20 documents of a type, and more than one in 50 of those asked, are not there (404, 410 or redirect); or none of a type, from
  5 asked on; or more than 200 of all types together;
- more than 20 documents of a type, and more than half of it, have no text. `hmrc_manual` and `manual` are not judged: their text is in their sections;
- more than 20 documents or attachments cannot be asked: the address is missing or wrong, the attachment is of an unknown type, or a
  consultation, statutory guidance, regulation, detailed guide or `manual_section` has no list of attachments. On 1 January 2027 all
  looked at had one, 22 of 30 detailed guides an empty one. An attachment without a type is a file when its format is not a web page:
  CMA cases of 2015 name their PDF files so, and three of them had 26 in the first copy;
- a copy that asked every document has fewer than 2,000 attachments that are pages (`html_publication`);
- the files have a gap (§5).

Up to 20 that cannot be asked are named in the log and counted in the run's `skipped`. One wrong address would otherwise keep every copy
incomplete, and each day would ask for everything again.

A few documents that are not there are answers, and no gap. A page of the search that is broken, or that names a type that was not
asked for, is passed over. After three in a row the search is not asked any more, and the documents that are known are still
copied. With no good page at all the run fails.

**An answer that is not the document** is an error: no JSON, another address, no `details`, or `attachments` that are no list. The next try of the same day asks for it again, and
also for each 404, 410 and redirect: a fault of the portal can look like that.

**Without a good answer,** though the copy is complete: a few documents that are not there, and up to 20 old answers. The copy keeps them in
`stats.copies.ask_again`, and the next one asks for each again; for an attachment, which the list never names, it asks the document that names it.
A document that the list does not name any more was removed, and is not asked again. So a fault of one day
costs one day. One that is still away and still listed is asked every day and counted as `still_not_there`. It counts only for the limit of 200 of all types
together: on a quiet day almost nothing else of its type is asked. A copy made before this was built has no such list: what it
lacks comes with the slow pass, within 30 days.

**A document that fails every day** goes in `[[leave_out]]`, by a person
([collectors §2.2](../collectors.md#22-what-to-ask-for-and-what-to-leave-out)). The list is empty. A copy of everything warns in the log about an
address there that matched nothing.

## 5. Files

In samples, 60% of the statutory guidance and 92% of the regulations had only files, with a short summary as their text. So the files of
these two types are copied. `files_of` in `source.toml` names the types. One more type is one line there, and one run by hand (§7).

**An attached page with files of its own** gets none of them. One such page was looked at, and it had none. The run counts them under
`html_publication`, so they would show.

**What is right, and what is not:**

| The answer for a file | The copy | The next try of the day |
| --- | --- | --- |
| the file, or 304 | complete | does not ask again |
| 404, 410 or 406 | complete; `files_not_there`. The next copy asks for its document and its files again (`ask_again`, above) | asks again |
| another size than `file_size` | complete: the file is kept, and named in the log; `files_of_another_size` | asks again |
| an address on another host, or none | complete: not asked, and named in the log; `files_elsewhere` | the same |
| more than 20 of one of these three in a type, and more than one in 50 of its files; or all of a type, from 5 on; or more than 200 files in all that are not there | **not complete** | asks the first two again |
| a web page, JSON in place of a file, an empty file, a redirect to another host, a server error | **not complete:** the file is named in `failed_documents` | asks again |
| fewer bytes than its `Content-Length` | the fetch layer tries three times, then as above | asks again |
| larger than 128 MiB | **not complete:** named, with the limit | asks again |

- **Another size is no error,** because one document with an old number would keep every copy incomplete, and leaving the file out would lose it.
- **A file that fails every day** goes in `[[leave_out]]` by its address, as a document does. That also ends the alert for one that is too large.
  The daily email names the first three documents and files that failed.
- **A dead link** goes there too. Until then its document is asked every day, with all its files, and counted as `files_still_not_there`.
- **When the file server refuses, asks for a long pause, gives no answer, or fails ten times in a row,** the run asks for no more files and goes on with the
  documents. Those are on the other host, and a day without them is lost. The copy is not complete and says how many files were not
  asked for. After a refusal the file server stays closed until the owner opens it
  ([operations §2.1](../operations.md#21-a-portals-request-rate)). Leave out the file that it refused before opening it, or that file closes it again.

**What the run counts.** For each type, what its documents hold. The last run of the first copy counts the whole set:

```sql
SELECT jsonb_pretty(stats->'counted') FROM run WHERE id = <the run>;
```

| Count | Of |
| --- | --- |
| `documents`, `withdrawn`, `translations`, `not_there` | the documents asked; `translations` are the other languages |
| `still_not_there` | documents that were not there in the last complete copy either |
| `without_text` | documents with an empty text |
| `with_pages` | documents with an attachment that is a page |
| `files` | the files that the documents name. One that two documents name counts twice |
| `listed_with_another_date` | documents that are newer or older than the list says. 417 in the first copy, none of them HMRC's (§4) |
| **Types in `files_of`** | |
| `files_copied`, `files_copied_bytes` | the files that the copy has, each once, and their real size. Files that did not change are among them |
| `files_not_there`, `files_of_another_size`, `files_elsewhere` | see above |
| `files_still_not_there` | files that were not there in the last complete copy either |
| **All other types: what is not copied** | |
| `file_bytes`, `files_without_size`, `formats` | all files. The bytes are what GOV.UK states |
| `only_files` | documents with files and no page |
| `only_files_files`, `only_files_bytes`, `only_files_without_size` | the files of those |
| `only_files_text` | the characters of text that those have on GOV.UK itself |

The files of CMA cases have no size. 59 of them, from 25 cases, had 0.63 MB on average and 0.22 MB in the middle. Some are on an older
host, `assets.digital.cabinet-office.gov.uk`, which `[endpoints]` does not name: before `cma_case` goes in `files_of`, that host has to be added.

## 6. What it costs

| | First copy | A day |
| --- | --- | --- |
| Requests, without files | 120,024 | about 5,000: 78 lists, up to 1,000 changed, 3,700 of the slow pass, attachments |
| At 60 a minute | 33 h | 1 h 25 min |
| At 300 a minute | 6 h 40 min | 17 min |
| At 600 a minute | 3 h 38 min, measured on the server | 10 min |
| Size, unpacked | 1.64 GB | 43 MB of lists, and the changes |

**The files of the two types come on top of that.** Estimates, from the attachments in the lists of 1 January 2027 and the sizes of 12 files:

| | In one go | A day | A year |
| --- | --- | --- | --- |
| Requests | 6,300, attached pages among them | about 300, most of them a 304 | 110,000 |
| Time, one at a time | 35 to 55 minutes, at 0.3 to 0.5 seconds for each | 1 to 2 minutes | |
| Disk for the files | 3 GB: a PDF hardly packs | | under 1 GB |
| Rows of `fetch_copy` | 2 MB | | 110,000, about 50 MB |

- **The rate is 600 a minute,** the limit of the content API. One request at a time then reaches about 515, measured with
  made-up answers of 0.1 second, the average that was seen. The times above use that.
- **The file server gets 600 a minute too,** one request at a time. It publishes no limit, so this is the owner's choice. With 0.3 seconds for a
  file it is asked about 200 times a minute.
- **The other types have far more files.** Counted in the first copy:

| Type | Files | Size | Documents that are only files |
| --- | --- | --- | --- |
| `statutory_guidance`, `regulation`: copied | 5,921 | 2.98 GB | 1,770 of 2,530 |
| the consultations | 24,908 | 29.6 GB | 4,725 of 7,641 |
| `cma_case` | 20,693 | about 13 GB, from a sample | 1,949 of 2,603 |
| `detailed_guide` | 36,111 | 57.6 GB | 2,594 of 12,312 |
| `manual_section` | 2,162 | not stated | 331 of 2,668 |

- **The search shares this rate,** as it is on the same host. Its pages take 0.5 to 1.7 seconds each, so one at a time is at most 120 a minute.
- **After a 429** the host is asked 20% slower ([fetch layer §3.2](../fetch-layer.md#32-what-slows-a-host-down-or-closes-it)).
- **A day on which HMRC publishes all its manuals again** has some 86,000 requests more, which is 2 h 50 min. The worker makes one run at a
  time, so the FCA Handbook waits that long. It costs that once, or twice when it
  happens in the 6 hours before a run.
- **Disk for the first copy:** 0.4 to 0.7 GB as Garage packs it, and 150 MB in the database.
- **Disk per year:** lists 16 GB unpacked, about 1.5 GB packed; changed documents about 3 GB, under 1 GB packed; 1.8 million rows, about 0.8 GB in the database.

**When:** 07:15 London time, which is 08:15 in Amsterdam all year: an hour after the last source there, and 75 minutes before the FCA's.

## 7. The first copy

The start of the first run is 10,000 days back (`initial_lookback_days`), before GOV.UK existed. **Give no
`--since`:** with a later one the copy is never complete, and the next run asks for everything from the start.

```bash
docker compose -f compose.prod.yml run --detach --name lawc-first-copy worker run uk_govuk
```

The steps around it are in [operations §2.4](../operations.md#24-a-source-that-only-keeps-copies). With `files_of` in force this copy has the files too.

**All files in one go,** for documents that an earlier copy has without them: after a complete first copy, and after each type that is added to `files_of`.
A first copy that is not complete needs no run of its own: going on from it with `--reuse-run N` asks for the files of every document that it has.

```bash
docker compose -f compose.prod.yml run --detach --name lawc-files worker run uk_govuk --route files
```

The route `files` lists only the types in `files_of`, and asks each document of them, its pages and its files: about 8,800 requests, 40 to
60 minutes. Without this run the files come all the same, but over 30 to 60 days, as the slow pass reaches their documents.

- **Run it after that day's copy is complete.** Otherwise the daily email names it as a copy that is not complete.
- **It always ends with `"complete": false`** and exit code 1, because it does not list everything. **It is good when `why` holds one reason:** "only the primary
  route lists everything, and it took another route". With a second reason, give the command again on the same day: it asks only for what is missing.
- **The daily copies go on as if it had not been:** it moves no start, and no daily run takes its answers over. So a file that this run did
  not get is not asked again the next day. Give the command again on the same day, which asks for what was not there.
- **A later reading** reads it as a copy of its own, and asks the same.

Why this way, and no other:

| Way | Why not |
| --- | --- |
| `--since` far back | 119,000 requests for 8,800 |
| ask the documents of these types each day | their files too would have to be asked each day: 8,800 requests a day, and about 46,000 with the consultations |
| a date for each type in the setting, before which every document is due | it runs by itself, but in the worker, where the other sources wait for it; and a deploy after that date misses it without a word |
| names of types for one run | a new argument in the command, the run, its row and the reading, for the same result |
| ask what the database lacks | a later reading could not ask the same |

| Question | Answer |
| --- | --- |
| Memory limit | 1 GB, the limit of the `worker` service, which this container gets too |
| Highest memory measured | 232 MB on the server; on a Mac 258 MB, with a made-up portal of 112,498 documents and 5,625 attachments, stopped after 60,000 and gone on with |
| Requests a minute | 600 at most, one at a time; about 515 in practice |
| Time | 3 h 38 min on the server at 600 a minute; the files take 35 to 55 minutes more |
| Disk | §6 |
| After a restart | the same command goes on: it reads the list again and asks for no document that it has, also on another day. Taking over 60,000 documents took about 6 minutes |

The first copy was made on the server on 2 January 2027, 07:50 to 11:28 CET: 120,024 requests, none failed, no 429 and no 5xx. The going on was measured on a Mac,
with the database beside it and the files on its disk. The made-up
documents were 9 kB each. The largest real one that was seen is 1.06 MB.

**Memory with files.** Measured on the same Mac with made-up files, over real HTTP and with the real store client before a small S3 server:

| The largest file | The first copy | The next day, not changed | The next day, and another size than stated |
| --- | --- | --- | --- |
| 450 kB | 155 MB | 155 MB | |
| 128 MiB, with a list of 110,060 documents | 319 MB | 435 MB | 551 MB |
| 200 MiB, with a list of 60 documents | 356 MB | 586 MB | 793 MB |

A file is in memory as a whole. When it did not change, the store reads it back, which takes twice its size for a moment. When it also
has another size than its document says, it is downloaded while the old bytes are still held: three times. So the limit is 128 MiB. The largest file that was seen is 810 kB. These
figures are for one large file: each further one above 32 MiB in the same run takes about 32 MB more.

When the first copy ends with `"complete": false`, give the command again on the same day. After midnight add `--reuse-run N`, with the number of
that run. Both ask only for the list and what is missing. So after a gap that was a false alarm, such as a number in `[document_types]` that is too
high, the mended setting can come a day later, and nothing is asked twice.

## 8. What is not known

- Whether an attachment that is a page can change while its parent does not. Then it waits for its parent's turn in the slow pass.
- Whether a CMA case without attachments has an empty list or none.
- How many documents change on a normal working day. The days that were seen are holidays.
- The limit of the search, and what it does when it is asked too fast.
- How many of the files that documents name are dead, or have another size than stated: 4 of 4 were right. When more than one in 50 is really dead, the first
  copy stays incomplete. Then `ONE_IN` in the collector has to change.
- What the file server does when it is asked fast. It took the `Accept` header of `source.toml` (3 of 3 files came).
- Whether a file that was replaced stays at its old address.
- Whether the `links` of a document change without `updated_at`. The slow pass will show it.
- The HMRC manual on capital gains holds exactly 4,000 change notes. SUSPECTED: a limit, so older notes are missing there.
