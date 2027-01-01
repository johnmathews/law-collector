# Correcting published documents from the stored files (W59)

## 1. Why

The reader fixes of 26 to 28 December (W54, W56, W57, W60) reach only documents that a run reads
again, and a run reads a document again only when the EU changes it. So the documents published
before the fixes keep their faults. Each published Formex file was read twice on a laptop, with the
reader of its own run and with today's:

| Kind | Documents |
| --- | --- |
| Same text | 130,288 |
| Only the quotation mark before a number | 16,428 |
| Text lost, doubled or misplaced; formula or label; wrong names | 11,332 |
| Refused by today's reader | 12 |
| XHTML, or file not at hand: not compared | 6,863 |

## 2. What was built

`lawc reparse eu_cellar --expressions FILE` reads the documents of a list again from storage, as a
run that waits for `lawc release` ([collectors §6.4](../docs/collectors.md#64-correcting-published-documents-lawc-reparse---expressions)).

## 3. Decisions

- **The metadata comes from the EU's stored answers.** The parser cannot read a file without it.
  The published rows keep a part of it, and the staged rows that keep it all are deleted after
  three days. The answers cover all 42,508 published works.
- **Only the text is taken from the reader.** The first version also wrote the other fields, from
  the answer of the document's own time. The review showed two ways in which that goes wrong. One
  answer is kept for each question, so a later run can replace it. And a corrected document
  belongs to the correction's run, so a second correction picks a newer answer. Now every other
  field keeps its published value, and a difference is counted and named.
- **A correction is always held.** The 2% rule would publish a small list at once. The rule reads
  the run's own stats, so a publish that the worker takes up after a crash is held too.
- **The list decides, not the code.** The command does not know why a document is on it.
- **`correction: true` now has two meanings** in the change feed: the source corrected a text, or
  we read its file better. The API document says so. An event of its own for the second was left
  out: nobody reads the feed yet.

## 4. A lesson about the break test

Each unit breaks its own code in many places, to see whether a test notices. The script counted any
failed test as "noticed". Under load the local Postgres refused connections, so tests failed for
that reason, and breaks that nothing noticed were counted as noticed. The script now treats a
refused connection as no result and tries again.
