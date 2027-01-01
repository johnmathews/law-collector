# W75: counts that disagree no longer stop the recording

**Date:** 2026-12-30

`lawc compare --record` writes down the versions that a source lists and we do not have. Its first
trial on the server, for the EU's consolidated texts, would have written nothing. The EU counted
15,260 works, then listed 15,243, then counted 15,247. The rule was that the list must lie between
the two counts. The comparison of the day before had failed on it too, by one work.

## 1. Decisions

- **Counts that disagree with a whole list: add rows, remove none.** Each row is a document that the EU
  listed and described itself. A list that is too short leaves rows out, and makes no wrong one.
  The output says it, and the exit code stays 1.
- **Every other fault still writes nothing:** a failed request, a listed work without a description, a
  lost run lock. Also when the counts disagree as well.
- **A consolidated text without its consolidation date gets no row.** The code fell back on the date of
  the document, which can be another day. A missing row is better than a wrong date. This also holds for
  the rows that a run writes.

## 2. What the trial named

372 documents: 98 versions of 16 laws. Two laws would get a notice on the text shown today: the
pesticide limits (32005R0396, shown as of 2008, 64 newer versions) and, in French, the rules for
deactivated firearms (32015R2403). Seven laws have no version here at all, so the API cannot name them.
