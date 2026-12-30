# W75: the API says when a newer version exists that we do not have

The pesticide limits (32005R0396) stood in the database with their text of 2008 as the newest,
because 65 later versions were too large to read. Nothing told a client. Now every answer names the
newer versions that lawc knows of and does not have.

- **A table of its own**, `missing_version`, keyed on the source's ids. A law may be known only by a
  version we could not read, and get an older one later.
- **Publishing writes it.** A held or quarantined run says nothing to clients, so it writes nothing here.
- **Three reasons**, and "too large" is not one of them: earlier runs did not record it, so it would
  have been missing for exactly the law that started this.
- **A run removes a row only by storing the document.** The first version also removed it when the EU
  offered the law in other languages and not in this one. The review proved that wrong: the EU leaves a
  language out for a few hours (W71), the look-back does not try a refused file twice, and the notice was gone
  for good. A notice that stays too long does less harm than silence. `lawc compare --record` names what the
  EU seems to have dropped, and removes only the documents that the operator names.
- **The newest run wins.** Releasing an older run overwrote what a newer one had written, and so did a
  re-parse, which has a new id and old knowledge. Its rows now name the run it read again.
- **A document is found by its id alone**, since a source may move it to another law. That needed an index on
  `expression.native_id`: 450,000 rows today.
- **The migration makes that index first.** After the new table, whose foreign keys lock `run`, it ended in a
  deadlock with a running publish.
- **Collectors that wrap another one** (a backfill that reuses files, a re-parse) named nothing at first,
  because the check for an optional method does not see through the wrapper. `version_of` is now a method of
  every collector, with None as its answer.
- **No slower.** The extra query first made short lists 10 to 13% slower. Reading the work's source in the
  same query took that back. Joining it to the languages instead made Postgres read every version in the
  database for a page of 1,000 works: 42% slower, seen only because pages of 20, 100 and 1,000 were measured.
  Now, old against new on 30,000 works, 90 calls each: search 0% (20 and 100 hits), lists of 20, 100 and
  1,000 works +7%, -3% and +5%.
