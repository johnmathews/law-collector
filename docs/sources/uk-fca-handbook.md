# The FCA Handbook

**Status:** active. **Last updated:** 2027-01-02. **Last verified:** 2027-01-02 (§3 to §5: [the collector](../../tests/collectors/uk_fca_handbook/test_fca_copies.py), [what a day asks](../../tests/collectors/uk_fca_handbook/test_fca_daily.py), [its settings](../../tests/collectors/uk_fca_handbook/test_fca_source_config.py)). **Covers:** `src/lawc/collectors/uk_fca_handbook/**`. **Supersedes:** none.

> Purpose
>
> How law-collector keeps a daily copy of the FCA Handbook: what the terms allow and demand, what the API
> gives, what one copy asks and costs, and how to delete everything again. There is no reader yet
> (`collect_only`, [collectors §6.6](../collectors.md#66-keeping-daily-copies-without-publishing-collect_only)).

## 1. Why a copy every day

The Financial Conduct Authority (FCA) supervises financial firms in the United Kingdom. Its Handbook holds its
rules and guidance, and beside them stand the technical standards that came from EU law. Its API answers a question
about a past date with an error, by its own description. So a day without a copy is a day of history that
cannot be had later.

**Switched on** (`enabled = true`) after a first copy by hand
([operations §2.4](../operations.md#24-a-source-that-only-keeps-copies)). The worker copies it every day at 08:30 London time.
Clients do not see it until its copies are read.

## 2. Access and rights

The FCA's "Terms and Conditions of Use" for its Handbook site and API. **The owner saved them on 1 January 2027**, and
they were read in full from that copy. They can change at any time (clause 5), so read them again when the key is renewed.

**Storing and selling are allowed.** No clause forbids either, and clause 25 says: "You may use the information on the
Site or the API in accordance with the terms of the Open Government Licence v3.0." That licence allows commercial use,
with the source named.

**Naming the source** (clause 26): "The source of Our material should be acknowledged in all copies, either by
appropriate words or by adding the FCA copyright symbol (i.e. © FCA)." The attribution in `source.toml` does both.

**Deleting** (clause 13): "We shall have the right at any time upon notice to You to revoke Your access to the API. If We
do so: [...] 13.3. You shall at Our request immediately delete all copies of the API and/or the API Data then in Your
possession, custody or control". Section 6 says how.

| Clause | What it asks | How we keep to it |
| --- | --- | --- |
| 14 | the token and the user name are the only means of access; keep to the API's limits and to what its portal publishes | the key goes to one host; the rate is the limit that the API states (§5). The API's own example sends no user name, and it answers without one |
| 17 | do not hide who is asking | an honest User-Agent with a contact ([fetch layer §2.3](../fetch-layer.md#23-who-we-say-we-are)) |
| 27 | the definitive text is the one in the Instruments on the site | the source is not authoritative; its reader has to say so |
| 35.3 | no program may read the website | **only the API is asked, never a page of the FCA.** Links inside the answers are not followed |
| 41 | no use of the FCA's name or logo | the name stands only where clause 26 asks for it, as the source; no logo |

## 3. The API

`https://api.handbook.fca.org.uk`, with a key ([fetch layer §2.2](../fetch-layer.md#22-a-key-for-a-portal)). Every
route is a POST with a JSON body. `timeline_date` is left out: it is today by default, and with a date in it each day
would be another question.

| Route | What we ask | Answer |
| --- | --- | --- |
| `get_all_handbook_tree` | `{}` | `generated_at` (a date) and `tree` |
| `get_all_technical_standard_tree` | `{}` | `technical_standards`, the tree |
| `get_latest_handbook_provisions` | `chapter_id`, `is_metadata_required: true` | `provision`: one entry per rule |
| `get_latest_technical_standard_provision` | the same | `provision`: one entry per article |
| `get_latest_glossary` | `{}` | `glossary`: one entry per term |

### 3.1 Seen on 1 January 2027

From fourteen requests, made between 19:05 and 19:14 CET:

- **The id to ask with is a node's `entityId`** (`prin1`, `s17c122`), not its `id`, which is a number.
- **The Handbook's tree:** 10 blocks, 63 sourcebooks, 979 chapters, 3,814 sections. No `entityId` is missing, occurs twice or
  breaks the API's pattern (1 to 64 letters, digits, `.`, `_`, `-`). `isDeleted` is empty on every node.
- **The tree of standards:** 25 blocks, 171 sourcebooks, 1,357 chapters, and up to three levels below. The ids are
  good here too, but the number in `Id` occurs twice for 74 nodes. 14 nodes are marked as deleted: 10 articles and 4
  sourcebooks, 3 of them without chapters. No chapter is. "[revoked]" in a name is not the same: most of those are not marked.
- **A chapter's answer holds all below it.** SUP 16 gave 520 provisions of 111 sections, and the standard `s17c122` all its
  60 articles, from four levels. So chapters are asked, and no sections. Two of the 113 sections that the tree has under
  SUP 16 are not in the answer.
- **The glossary comes whole:** 3,754 terms. Asking for the letter C gave 456, the same ones as in the whole.
- **The metadata is worth having.** It names, for each rule, the instruments that made it and the consultation papers and
  policy statements behind it. The rest of the answer is the same. It made PRIN 1 54% larger and SUP 16 21%. The one
  standard that was asked had none.
- **The same question twice** gave the same bytes, some seconds apart. Only the Handbook's tree has `generated_at`.
- **An unknown id is a 400** ("Invalid chapter_id").
- **A chapter of the Handbook without provisions is a 404** ("No provisions available"), such as `glossaryter` and `glossarydef`, the
  glossary's own two in the tree. Such an answer is `without_file`, and the copy can be complete.
- **A standard without provisions is a 200** with an empty list ([§4.2](#42-when-a-copy-is-not-complete) says how it is counted).
- **A chapter can be a link only:** `iprufsoc-link` has one provision, which points to a PDF on the website.
- **Small answers can be slow.** The first ten took 0.2 to 0.5 seconds, SUP 16 included. Five minutes later three small ones took about
  11 seconds each, and a fourth was a 502 with `Retry-After: 60`. The fetch layer waits as long as asked.
- **A rule has two dates,** `ProvisionDate` and `TimeLine`. `TimeLine` often differs from the section's `lastmodifieddate` in the
  tree: in 101 sections of SUP 16. The reader has to find out what each means.
- **The limit stands in the headers:** `x-ratelimit-limit: 60`, `x-ratelimit-reset: 60`, counted for each route.
- **A chapter that fails** is in the daily email by the name that the FCA's tree gives it, with a link to its page. A technical
  standard has its name only: its id (`s17c122`) is no part of a page's address.

### 3.2 Supposed, not seen

- SUSPECTED: every chapter of the trees can be asked, revoked standards too. One of those was tried (`s167c1486`) and got the 502,
  which says nothing about it. A chapter that answers 400 would keep every copy incomplete, and the run names it. Then a person
  decides whether to leave it out.
- SUSPECTED: the slow answers are of chapters that nobody had asked for lately. It may also have been a bad moment.
- SUSPECTED: an answer stays the same from day to day when no rule changed.
- Not known: whether `lastmodifieddate` moves with each change of a rule. In PRIN 1, SUP 16 and `s17c122` the newest date in the
  tree is also the newest date of the rules. But 55 of the 111 sections of SUP 16 have an older date than their newest rule. So
  the tree's dates are not trusted alone (§4.1). Two whole copies, compared, will show how often they miss a change.

## 4. One copy

`discover` asks for the glossary, the Handbook's tree and its chapters, then the tree of standards and its chapters. The first
copy asks for every chapter. After a complete copy, a day asks for the chapters that are due.

### 4.1 Which chapters are due

1. **Without a text so far:** a new chapter, and one that has answered 404 each time.
2. **With a new date:** the newest date in the tree, of the chapter or of anything below it, is later than a week before our last
   text. The week is there because a date is the day of a change, and a change can be entered later.
3. **Not there last time:** it answered 404 in the last complete copy, or was a standard with an empty answer that the list does not explain.
4. **In the slow pass:** one in 7 of the others. A hash of the id says on which day, by the London date on which the copy began. A
   chapter that missed its turn, because that day's copy was not complete, is asked the next day.

**A change that the tree does not show is seen up to 7 days late.** So for such a change we know only that it came after the day
on which the chapter was last asked. `fetch_copy` has a row for each question of each day, so a reader can tell which chapters
were asked on a day, and must not give a change a surer date than that, unless the rule itself has one (`ProvisionDate`). The
run's row counts why chapters were asked (`stats.counted`).

**A whole copy by hand:** `lawc run uk_fca_handbook --since 2005-01-01`. That is the oldest date in the trees, so every chapter
is due, and the copy counts as complete like any other.

### 4.2 When a copy is not complete

- **An empty or broken tree is an error,** and so is a sourcebook without chapters that is not marked as deleted. The run
  first collects all that the other lists name, and then fails. So the day is not lost, the copy is not complete, and the
  worker tries again.
- **A standard can have an empty answer,** `{"provision":[]}` with status 200. That is how the API says that it has no text. In the first
  copy 76 of the 1,357 were so. The list's own names say why for 74 of them, such as `[revoked by SI 2026/587 on 13 July 2026]`.
  Such an answer is kept, is no gap however many there are, and is asked again in the slow pass. An empty one whose name does not say
  `[revoked` or `[deleted` counts as not there, as a 404 does.
- **The two without such a name** are `s101c1514` (Delegated Regulation 2017/571, chapter I, whose articles are all marked as revoked) and
  `s117c1023` (annex III of a standard of 2017, dated 28 September 2026). The second can be a fault of the API.
- **Any other answer without entries is an error,** for that one document: an empty one for a chapter of the Handbook or the glossary,
  a broken one, or one without the field. The worker's next tries that day ask for it again.
- **The copy is not complete,** though each request had its answer, when:
  - a tree names fewer than 930 chapters of the Handbook, or 1,290 of the standards. That is 95% of what they named
    on 1 January 2027. When the FCA really takes that many away, a person lowers the number (`TREES` in `collector.py`);
  - a chapter has no id, or one that does not fit the pattern. The run's `skipped` counts them, and the log names them.
    An id that is listed twice is asked once, and is no gap;
  - the glossary answers 404;
  - more than 49 chapters of the Handbook or 67 of the standards are not there: one in twenty of what each tree names. In the first copy
    24 of the Handbook's answered 404: the glossary's two, GEN TP 3, and lists such as "Sch 4 Powers exercised". Of the standards
    none did, and two had an empty answer that the list does not explain.
- **A 404 is asked again** by the next try of the same day, like a broken answer: a fault of the API can look like it.
- **A chapter that is marked as deleted is asked all the same.**

## 5. What a copy costs

| | The first copy, or a whole one | A later day |
| --- | --- | --- |
| Requests | 2,339: 2 trees, 979 chapters, 1,357 standards, the glossary | about 360 to 400, an estimate |
| Time at 60 a minute | 39 minutes at least | 7 minutes at least |
| In the first copy, the night of 2 January 2027 | 3 hours and 4 minutes | about 30 minutes at that pace |

| | |
| --- | --- |
| Size, unpacked | 134 MB in 2,238 files; about an eighth of that over the line, an estimate |
| Largest answer seen | SUP 16, 4.1 MB |

Requests go one at a time, so a slow answer counts in full, and a higher rate helps only as long as answers come faster than it asks.

**The API has good and bad minutes.** In good ones an answer took 1 to 3 seconds, in bad ones 20 to 30, and after about 30 seconds came a
504. The first 52 minutes of the first copy (03:13 to 04:06 CET) gave 246 answers, and the other 2 hours and 12 minutes nearly 2,100.
Over the whole night 49 requests got a 502 or a 504, and the waits that went with them took 67 of the 184 minutes. After three of them the rate went
from 60 to 30 a minute within 24 minutes, and it stayed there. Since 2 January 2027 such an
answer is only waited for, and the rate stays ([fetch layer §3.2](../fetch-layer.md#32-what-slows-a-host-down-or-closes-it)). Two requests failed for good, and no answer was a 429. The size of a
chapter has no part in it: SUP 16, 4.1 MB, once took 0.4 seconds.

**The rate is the limit itself: 60 a minute,** one request at a time. The owner chose it on 1 January 2027, in place of
[80% of a published limit](README.md#31-how-fast-to-ask-the-portal). The limit counts for each route, and nearly all requests go
to two routes, one after the other. If the API answers 429, we wait as long as it asks and go on 20%
slower: at 48 a minute, and after a further 429 at 38, then 30. An hour without one brings 60 back ([fetch layer §3.2](../fetch-layer.md#32-what-slows-a-host-down-or-closes-it)).

**Storage per year:**

- **The Handbook's tree is a new file every day,** because of `generated_at`: 1.1 MB a day, 390 MB a year, about 50 MB as
  Garage packs it. The date is not taken out: what is stored is what the FCA sent.
- **Rows:** about 140,000, some 45 MB in the database.
- **Changed chapters:** not known yet. In the trees, 63 chapters and 3 standards have a date in the last 30 days.

**When.** 08:30 London time, which is 09:30 in Amsterdam all year. The other sources have finished by then, and the whole day is
left to finish and to try again: a copy counts for the London day on which it started.

## 6. Deleting everything, if the FCA asks

No command does this yet. It is work for a person, in this order:

1. **Stop:** `enabled = false`, and take the key out of the secret store.
2. **List the files** before any row goes: each `raw_sha256` in `fetch_copy` and `fetch_state` with this source's `source_id`.
   Leave out a file that a row of another source names.
3. **Delete the rows** of the source in `fetch_copy` and `fetch_state`, and then those files' rows in `raw_snapshot`. The rows in
   `run` and `fetch_issue` hold counts, addresses and reasons, and no text of the Handbook.
4. **Delete the files** from the bucket in Garage, by the `blob_key` that `raw_snapshot` had.
5. **Once the source is published,** also all that was made from it: `staged_item`, `text_check`, `missing_version`,
   `change_event`, `tombstone`, `expression_provision`, `provision_version`, `provision`, `expression`, `identifier_alias`
   and `work`, and the webhook deliveries that name them.
6. **The backups** still have it: the nightly backup of the server, and the snapshots and the replica of Garage's blocks
   ([operations §4](../operations.md#4-backup-and-restore)). Delete those too, or let them run out and tell the FCA when that is.

## 7. When the key ends

The key ends on **1 April 2027 at 14:13 CEST**. An alert comes from 14 days before. Without a new key, the first request
after that gets a 401, the run says that the key has expired or is refused, and the portal closes. Nothing else stops. But each day until the new key
is a day of the Handbook's history that is lost. What to do: [operations §2.3](../operations.md#23-a-portals-key). Read the
terms again that day.
