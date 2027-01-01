# GOV.UK

**Status:** active. **Last updated:** 2027-01-02. **Last verified:** 2027-01-02 (§4 to §7: [the collector](../../tests/collectors/uk_govuk/test_govuk_copies.py), [its settings](../../tests/collectors/uk_govuk/test_govuk_source_config.py)). **Covers:** `src/lawc/collectors/uk_govuk/**`. **Supersedes:** none.

> Purpose
>
> How law-collector keeps a daily copy of chosen GOV.UK documents: what may be used, what the API gives, which
> documents are asked each day, when a copy is not complete, what it costs, and how the first one is made. There is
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
| `detailed_guide`, `manual_section`, `manual` | 10,665, 2,669 and 176 | not counted |

That is 112,746 documents, and an estimated 5,000 to 6,000 attachments that are pages of their own. "Regulation" is not law in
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
- **What is never asked:** any other page of the site, and any other host, so no files. The addresses of documents come from answers of the
  portal, so each is checked twice. The collector refuses one with a part `.` or `..`, a backslash, a space or a control character, however it
  is encoded, and looks at the finished address once more. The fetch layer asks nothing outside `only_paths`, also not after a redirect
  ([fetch layer §3](../fetch-layer.md#3-host-policy-and-pace)).
- **The content API** publishes a limit of 10 requests a second. **The search API** is "unsupported" and may change
  without notice. It states no limit.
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
- **Translations** are not in the search list: none of 9,398 addresses ended in a language code. They are counted (§5) and not copied.

## 4. One copy

**First the whole list,** in about 78 pages with 50 documents of overlap, because a document that is published meanwhile moves the others.
A list that names fewer documents than it counts is read again, up to three times in all. Each reading has pages of another size, so that
the answers of all are kept and a later reading of the copy finds the same. A reading is also not whole when the number that the
search counts fell by more than 50, or fell so that the last page was not asked.

**Then the documents, one at a time:**

1. each one that the copies lack, or have in an older form: no complete copy before this one has a file of it, or its `updated_at` is
   later than one hour before that file came. Also each one without a date, and each with an `updated_at` at or after `since`;
2. **the slow pass:** one in 30 of the others. A hash of the address says on which day, by the London date of `since`. It finds what
   changes without `updated_at`. A day without a run skips its part until the next round, so a document is asked at least once in 60 days,
   as long as no part is skipped twice;
3. after each document, its attachments that are pages. They come with their parent, and none is asked twice.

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
- **What can still come late,** until the slow pass: a change that the list never names, and up to 20 old answers in a complete copy. The log names them.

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
  looked at had one, 22 of 30 detailed guides an empty one;
- a copy that asked every document has fewer than 2,000 attachments that are pages (`html_publication`).

Up to 20 that cannot be asked are named in the log and counted in the run's `skipped`. One wrong address would otherwise keep every copy
incomplete, and each day would ask for everything again.

A few documents that are not there are answers, and no gap. A page of the search that is broken, or that names a type that was not
asked for, is passed over. After three in a row the search is not asked any more, and the documents that are known are still
copied. With no good page at all the run fails.

**An answer that is not the document** is an error: no JSON, another address, no `details`, or `attachments` that are no list. The next try of the same day asks for it again, and
also for each 404, 410 and redirect: a fault of the portal can look like that.

**A document that fails every day** goes in `[[leave_out]]`, by a person
([collectors §2.2](../collectors.md#22-what-to-ask-for-and-what-to-leave-out)). The list is empty. A copy of everything warns in the log about an
address there that matched nothing.

## 5. Documents whose text is only in a file

Files (PDF, Word) are on another host and are not copied. In samples, 60% of the statutory guidance and 92% of the regulations had only
files, with a short summary as their text.

Each run counts, for each type, what its documents hold. The last run of the first copy counts the whole set:

```sql
SELECT jsonb_pretty(stats->'counted') FROM run WHERE id = <the run>;
```

| Count | Of |
| --- | --- |
| `documents`, `withdrawn`, `translations`, `not_there` | the documents asked; `translations` are the other languages |
| `without_text` | documents with an empty text |
| `with_pages` | documents with an attachment that is a page |
| `files`, `file_bytes`, `files_without_size`, `formats` | all files. The bytes are what GOV.UK states |
| `only_files` | documents with files and no page |
| `only_files_files`, `only_files_bytes`, `only_files_without_size` | the files of those |
| `only_files_text` | the characters of text that those have on GOV.UK itself |
| `listed_with_another_date` | documents that are newer or older than the list says. It should stay near 0 |

The files of CMA cases have no size, so their bytes are not known.

## 6. What it costs

| | First copy | A day |
| --- | --- | --- |
| Requests | about 119,000 | about 5,000: 78 lists, up to 1,000 changed, 3,700 of the slow pass, attachments |
| At 60 a minute | 33 h | 1 h 25 min |
| At 300 a minute | 6 h 40 min | 17 min |
| At 600 a minute | 3 h 50 min | 10 min |
| Size, unpacked | about 1.4 GB, and 2.6 GB if attachments are as large as the one seen | 43 MB of lists, and the changes |

- **The rate is 600 a minute,** the limit of the content API. One request at a time then reaches about 515, measured with
  made-up answers of 0.1 second, the average that was seen. The times above use that.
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

The steps around it are in [operations §2.4](../operations.md#24-a-source-that-only-keeps-copies).

| Question | Answer |
| --- | --- |
| Memory limit | 1 GB, the limit of the `worker` service, which this container gets too |
| Highest memory measured | 258 MB, with a made-up portal of 112,498 documents and 5,625 attachments, stopped after 60,000 and gone on with |
| Requests a minute | 600 at most, one at a time; about 515 in practice |
| Time | 3 h 50 min at 600 a minute, 6 h 40 min at 300, 33 h at 60 |
| Disk | §6 |
| After a restart | the same command goes on: it reads the list again and asks for no document that it has, also on another day. Taking over 60,000 documents took about 6 minutes |

It was measured on a Mac, with the database beside it and the files on its disk. The server and Garage were not measured. The made-up
documents were 9 kB each. The largest real one that was seen is 1.06 MB.

When the first copy ends with `"complete": false`, give the command again on the same day. After midnight add `--reuse-run N`, with the number of
that run. Both ask only for the list and what is missing. So after a gap that was a false alarm, such as a number in `[document_types]` that is too
high, the mended setting can come a day later, and nothing is asked twice.

## 8. What is not known

- Whether the whole list can be read without a gap: no more than two pages that follow each other were read.
- Whether an attachment that is a page can change while its parent does not. Then it waits for its parent's turn in the slow pass.
- Whether a CMA case without attachments has an empty list or none. Each of the 300 attachments seen in 8 cases and 5 sections of manuals
  names its type.
- How many documents change on a normal working day. The days that were seen are holidays.
- The limit of the search, and what it does when it is asked too fast.
- How many withdrawn documents the last three types of §1 have, and how large an attachment is on average.
- Whether the `links` of a document change without `updated_at`. The slow pass will show it.
- The HMRC manual on capital gains holds exactly 4,000 change notes. SUSPECTED: a limit, so older notes are missing there.
