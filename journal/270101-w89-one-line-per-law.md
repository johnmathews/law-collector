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
  describes it in another way, so the line names that, and our reader. A failed download is asked for again on the
  days that the runs read: 14 for the EU, 3 for the Dutch sources. After that the line says that we stopped.
- **No limit is named.** The run records that a limit was passed. Its size is ours to change.
- **An older version counts as ours.** A new version of a law has a new id, so the email used to call it missing
  and did not say that we show an older text. Now it says "a newer version is missing", and from when our text is.
- **A command never has a UUID either.** One that starts named EU works again has `ID` in their place, and says in
  which row they are. That costs the owner a look-up, for a command that is rare.

## What the review found

The first version looked right, and ten of its sentences could be untrue. Each is a test now, from the rows to the
text (`tests/digest/test_digest_documents.py`). The ones to remember:

- "Will not come by itself" was wrong for a file that the portal describes anew, and "not up to date" for a version
  that starts next month.
- What only the look-back could not collect was never in the email: a run does not count it with its own failures.
- A law that we hold was called "a document without a number" once its document came, since storing a document
  removes its row in `missing_version`.
- "Not delivered by the portal" was also said of faults of ours.

**Open:** a Dutch document whose download failed on three days is never asked for again, unless the portal changes
it. The EU has a look-back for this, the Dutch sources do not. The email says so now; nothing repairs it yet.
