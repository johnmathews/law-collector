# Law topics: the storage, the job and the fill

The second part of [the law topics](../docs/specs/270102-law-topics.md) is built and switched off.

## 1. Decisions

- **The job follows the change feed.** The design spoke of a step when a document is published. Following the feed needs no change
  in the code that publishes, so a run cannot fail or wait because of topics. Corrections come along without extra work.
- **Five tables, where the design had two.** The others hold the documents that wait, how far the job has read, and what was paid
  for without a usable answer.
- **An answer belongs to a text.** The hash of the title and opening is part of its key, so the same text is never paid for twice.
- **The money is reserved before the question.** Several questions are out at once, and each counts as the dearest one possible until
  its real cost is known. Money for answers that
  cannot be used counts too.
- **The text is read again after the answer.** If it was corrected in the meantime, the answer is kept and gives no topics.
- **The daily runs come first.** The job and the fill stand still from 06:00 to 07:45 in Amsterdam and during a publication, which
  they see by its lock. 500 documents in one pass took the process from 143 to 147 MB, with a stand-in for Jev on the Mac.

## 2. What a second reading found

- A document of a source that is switched off stayed in the count of waiting documents, and would have raised the alert for ever.
- An answer that could not be used was paid for and not counted. Had the service answered with another model, a whole fill could
  have been paid for without the cap seeing it. An automated security review found this. Such an answer now ends the job at once.

## 3. What is next

The key on the home server, the paid run over all documents of today, and the check of 360 random documents before any customer
sees a topic.
