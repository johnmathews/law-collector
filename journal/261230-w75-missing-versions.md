# W75: the API says when a newer version exists that we do not have

The pesticide limits (32005R0396) stood in the database with their text of 2008 as the newest,
because 65 later versions were too large to read. Nothing told a client. Now every answer names the
newer versions that lawc knows of and does not have.

- **A table of its own**, `missing_version`, keyed on the source's ids. A law may be known only by a
  version we could not read, and get an older one later.
- **Publishing writes it.** A held or quarantined run says nothing to clients, so it writes nothing here.
- **Three reasons**, and "too large" is not one of them: earlier runs did not record it, so it would
  have been missing for exactly the law that started this.
- **A run removes a row only when the EU offers the law in other languages and not in this one.** The EU
  describes some works without their texts for a few hours (W71), and reports a deletion when it only
  loads a work again (F4). The look-back does not try a refused file twice, so a row removed too early would
  not come back. `lawc compare --record` settles the rest.
- **No slower.** The extra query first made short lists 10 to 13% slower. Reading the work's source in the
  same query took that back. Joining it to the languages instead made Postgres read every version in the
  database for a page of 1,000 works: 42% slower, seen only because pages of 20, 100 and 1,000 were measured.
  Now, old against new on 30,000 works, 90 calls each: search 0% (20 and 100 hits), lists of 20, 100 and
  1,000 works +7%, -3% and +5%.
