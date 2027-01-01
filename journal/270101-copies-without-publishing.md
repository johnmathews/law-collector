# Copies without publishing

Two pieces of work for the portals that come next. One serves only today's text, another refuses questions about
earlier days, so each day without a copy loses what changed. Copying starts now; the readers come weeks later.

## Asking such a portal (W3)

- A question can be a POST with a JSON body. Its answer is stored under the address and a hash of the body
  (`request_key`), so the tables, a re-parse and the copies know both kinds.
- A portal's key belongs to the hosts named in `PORTAL_KEYS`. It goes to no other host, and never into a log, a row or an
  error. An answer that holds the key, in any form, is refused.
- A missing key stops a run before its first request (`stopped: "key"`), so the portal does not close for it. An alert
  comes 14 days before a key ends.

## Keeping the copies (W4)

- **`collect_only = true` is a setting of the source,** not a kind of run: the schedule, the clients' lists and the
  alerts need it too.
- **One row per request** (`fetch_copy`), also for an answer without a file: later somebody has to say why a document
  has none. The key is a hash of the request, which Postgres computes. Measured with 200,000 rows and addresses of 82
  characters: 309 bytes a row with the index. With the address itself in the key it is 90 more.
- **A request is what was asked, not only where.** One address can give each language or format its own file, so what
  `Accept` and `Accept-Language` ask beyond the host's settings is part of the key. The address stands in the form in
  which it is sent: a reading knows no other.
- **A 404 or 410 does not make a copy incomplete.** The portal has answered. A network error, 5xx, 401, 403, 429, a
  bot check or a web page in place of a document does: there the portal may have had something to say.
- **Going on names the earlier runs and copies no rows.** So a run that reached its end keeps its own copy whole, and a
  restart costs no room. Only on the same day, or for the first copy: an answer of yesterday is not today's. That goes for
  each answer by itself, as a run can pass midnight.
- **Nothing goes on by itself from a run with a late `--since`.** Each later run of that day would take its start over,
  and the days before it would be lost.
- **A long first copy runs beside the worker,** with the source not on its schedule yet. The worker makes one run at a
  time, so in there it would hold up every other source for a day or two.
- **A copy counts from the start of its first run,** also for the next discovery. A first copy of two days with a restart
  would otherwise leave out what changed on its first day.
- **A reading takes one copy, not one day.** Two runs of a day can have listed different documents, also when the second
  went on from the first. So both are read.
- **A reading plays a redirect again.** Collectors decide by the final address, and `source_url` is part of what we
  publish.
- **A copy is given up by closing the run that read it,** not for ever: `--day` still reads it.
- **A damaged file is mended by the next download.** The store wrote each key once, so a damaged file stayed damaged, and
  behind a 304 it kept every later copy incomplete.
- **A copy that is not complete can be read,** when its run reached its end. Otherwise one document that always fails
  would make every day unreadable. Only complete copies move the start and end the alert.
- **Older copies cannot be read after newer ones.** Changes would appear in the wrong order. So the copies are read
  while the source is still in this mode, and publishing starts afterwards.
- **A source without a reader** has a base class of its own, and loads only in this mode.
- **`read_copies = true` is a setting beside `collect_only`.** A reading publishes documents and events, so clients have
  to find the source from then on, while its daily runs still only copy. Having a reader could have decided the same by
  itself, but then merging the reader would show the source to clients before somebody chose to.
- **In the daily email only a missing copy is a problem.** All runs since the last complete copy are one line, since one
  complete copy settles them all. A run that fails on a day that has its copy has no line: nothing of that day is lost.
