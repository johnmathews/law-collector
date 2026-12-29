# W66: a dashboard for every source, from the tables

John asked what the dashboard could do better. It showed only the two daily Dutch sources, it was
empty while a backfill of the EU source ran all day, and "reached" was 0 for every portal.

**Causes.**

- Backfills run in containers that Prometheus does not read.
- Runs and documents came from counters in the worker's memory. A daily source adds 1 to a counter
  that starts again at every deploy, so `increase()` gave 0 over 14 days.
- "Reached" covered the last hour, and the daily portals are asked for a few minutes a day.

**Decisions.**

- The worker reads the figures of every registered source from the tables, every 30 seconds.
- Everything is per day, because sources are collected once a day or less (John's point). How far a
  running run is, is the exception. "Reached" covers 24 hours, here and in `lawc rates`.
- New metric names. The alerts read the old ones, which stay limited to scheduled sources.
- No stored text in a label. The first proposal had the verdict's reason in one; the coordinator
  refused it, because a reason can quote a document. A fixed word and a fixed sentence replace it.
- The word is found from the start of the stored reason. Storing the check with the run would be
  cleaner, but would leave the runs of before without one. A test takes each reason from the check
  that writes it, so a check that is worded anew fails there.
- Corrections of our own reading are counted apart from changes in the law.
- Orange starts at 26 hours. A daily run that ends some minutes later than the day before is not late.
- John approved a picture with example figures before the build.
- A held run leaves the table only when a later run read everything it covers, without a failure. A
  re-parse copies the route and window of its run and reads a part, so it does not count. Showing a
  held run too long is better than hiding one (review, round 1).
- A killed run's row says `running` until the source's next run. For eu_cellar that can take weeks,
  so a run counts as going on only while the source's run lock is held.

**Left out.** The panels on quarantines per check, triage actions and schema drift: the table says
which check decided. The counters behind them stay.

**Known limit.** The backfill of 28 December runs an image from before the requests were counted. Its
documents show, its requests do not.
