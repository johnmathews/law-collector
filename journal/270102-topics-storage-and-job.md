# Law topics: the storage, the job and the fill

The second part of [the law topics](../docs/specs/270102-law-topics.md) is built and switched off.

## 1. Decisions

- **The job follows the change feed.** The design spoke of a step when a document is published. Following the feed needs no change
  in the code that publishes, so a run cannot fail or wait because of topics. Corrections come along without extra work.
- **Five tables, where the design had two.** The others hold the documents that wait, how far the job has read, and what was paid
  for without a usable answer.
- **An answer belongs to a text.** The hash of the title and opening is part of its key, so the same text is never paid for twice.
- **The money is reserved before the question.** Several questions are out at once, and each counts as the most that its six tries can
  cost until its real cost is known. Money for answers that
  cannot be used counts too.
- **The text is read again after the answer.** If it was corrected in the meantime, the answer is kept and gives no topics.
- **The daily runs come first.** The job and the fill stand still from 06:00 to 07:45 in Amsterdam and during a publication, which
  they see by its lock. 500 documents in one pass took the process from 143 to 147 MB, with a stand-in for Jev on the Mac.

## 2. What a second reading found

- A document of a source that is switched off stayed in the count of waiting documents, and would have raised the alert for ever.
- An answer that could not be used was paid for and not counted. Had the service answered with another model, a whole fill could
  have been paid for without the cap seeing it. An automated security review found this. Such answers now count.

## 3. What a review at full size found

The coordinating session read the code, ran it on 181,549 documents and broke it in 24 ways. 18 of those no test noticed. All now have one.

- **Four documents without an answer stopped everything.** The pass ended at the first one, and the next pass began with the same. Now a
  document without an answer waits while the others go on. Only five different ones in a row end the pass.
- **An outage used up the month's money in hours,** because each broken try counted as 64,000 tokens, the longest request the service
  takes. 1,320 measured requests gave a better bound: one token for each character and 4,000 for the questions. The job also pauses
  for longer each time, so an outage of a month stays below the cap.
- **The count of documents without topics failed at full size.** Postgres shared one large table between processes, in the 64 MB that a
  container has for it. The query now uses one process.
- **Two fills at once passed the cap together.** The second is now refused.
- **A source that was switched off and on kept old topics.** The list now also takes changed documents
  of a source that is off, if they have topics. Its new documents are for the fill: a backfill of a source that was never on would
  use up the job's money of the month.
- **A second reading found a wait that grew without end.** After 35 refusals, about a month, the number was too large for the code, and
  every pass would have failed. The power now has a limit.

## 4. What is next

The key on the home server, the paid run over all documents of today, and the check of 360 random documents before any customer
sees a topic.
