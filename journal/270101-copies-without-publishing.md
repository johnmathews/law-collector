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
  characters: 301 bytes a row with the index, against 391 with the address in the key.
- **A 404 or 410 does not make a copy incomplete.** The portal has answered. A network error, 5xx, 401, 403, 429, a
  bot check or a web page in place of a document does: there the portal may have had something to say.
- **Going on names the earlier runs and copies no rows.** So a run that reached its end keeps its own copy whole, and a
  restart costs no room. Only on the same day, or for the first copy: an answer of yesterday is not today's.
- **A long first copy runs beside the worker,** with the source not on its schedule yet. The worker makes one run at a
  time, so in there it would hold up every other source for a day or two.
- **A copy counts from the start of its first run,** also for the next discovery. A first copy of two days with a restart
  would otherwise leave out what changed on its first day.
- **A reading takes one copy, not one day.** Two runs of a day can have listed different documents.
- **A copy that is not complete can be read,** when its run reached its end. Otherwise one document that always fails
  would make every day unreadable. Only complete copies move the start and end the alert.
- **Older copies cannot be read after newer ones.** Changes would appear in the wrong order. So the copies are read
  while the source is still in this mode, and publishing starts afterwards.
- **A source without a reader** has a base class of its own, and loads only in this mode.

The daily email does not know these runs yet. That is the next pull request.
