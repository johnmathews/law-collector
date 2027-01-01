# W89: the daily email names a law as a person does

The first scheduled email, of 1 January, said "4 documents missing" and named three of them by the portal's ids:
UUIDs with a language behind them. The owner read it and asked for two things: no UUID where a person reads, and
a link for each document. They also chose one line per law.

## What was wrong

- The four documents were one law in four languages.
- The mail program made links of the ids that end in ".nl" and ".de", because those are names of websites. They
  went to other sites. The one that ends in ".en" stayed text.
- The line did not say why, nor that waiting does not help.

## What was decided

- **The name is the official number and the subject,** from the title of a version that we have. Without one it is
  the number alone. It is put into words only for acts since 2015: before that, the order of year and number
  depends on the kind of act, and a wrong number is worse than a bare one.
- **The links go to the portals' own pages.** We have no page for a document that a person can open without a key.
  The addresses are made from the id. Nothing is asked of the portals for it.
- **What the email says about the future is what the runs do.** A refused file is tried again only when the portal
  describes it in another way, so the line names that, and our reader. Of a failed download it says "we ask for it
  again" only when the next run is sure to.
- **No limit is named.** The run records that a limit was passed. Its size is ours to change.
- **An older version counts as ours.** A new version of a law has a new id, so the email used to call it missing
  and did not say that we show an older text. Now it says "a newer version is missing", and from when our text is.
- **A command never has a UUID either.** One that starts named EU works again has `ID` in their place, and says in
  which row they are. That costs the owner a look-up, for a command that is rare.

## What the reviews found

The first version looked right, and ten of its sentences could be untrue. Mending them made more sentences, and five
of those could be untrue too. So the second time the email was made to **say less**: a sentence that is not true for
every document on a line, or that the tables cannot prove, is left out. Each case is a test now, from the rows to
the text (`tests/digest/test_digest_documents.py`). The ones to remember:

- "Will not come by itself" was wrong for a file that the portal describes anew, and "not up to date" for a version
  that starts next month.
- What only the look-back could not collect was never in the email: a run does not count it with its own failures.
- A law that we hold was called "a document without a number" once its document came, since storing a document
  removes its row in `missing_version`.
- "Not delivered by the portal" was also said of faults of ours, such as a full disk.
- A document that we have is listed again for two days, changed or not. When that download failed, the email said
  that a newer version was missing. Now it says "may have changed".
- "We ask for it again for 14 days" was wrong for a document that we have or refused: the look-back skips both.
- The query for the names of missing documents took 25 seconds for 1,000 of them on tables without statistics, as
  it joined the source. With the source's id as a subquery it is under 0.1 second.

A last fault was found after the review, in the pushed code: the email read `look_back.other_work` as a list of
ids, and a run writes a number there. On a day when it is not zero, and a document is missing, no email would have
been made. The test had a list too, since it was written by hand. So there is now a test in which a real run writes
the row (`tests/runs/test_look_back.py`), and the missing documents can no longer stop the whole email.

After it went live, the server showed one more: three of the queries about what we have took 23 seconds each.
They looked for changes by version, and the index is by work. So the database read all 680,000 changes, and for
each it unpacked the `stats` of its run. With the work in the join each takes a few milliseconds on the same rows.
A test now checks that the index is used. The earlier measurement used tables with few changes, and did not show it.

**Open:** a Dutch document whose download failed on three days is never asked for again, unless the portal changes
it. The EU has a look-back for this, the Dutch sources do not. The line then stays in the email without a promise;
nothing repairs it yet.
