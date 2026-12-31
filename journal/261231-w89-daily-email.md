# W89: a daily email about what went wrong

The owner asked for a daily email that shows which issues and alerts happened and whether they are resolved.
It follows the SRE agent's weekly email: the answer first, each problem once, and no gap that reads as good news.

## What the owner decided (31 December)

- **Layout:** the status board, from two mockups with real days in them.
- **Where:** in law-collector, because the runs, incidents and documents are in its tables. Grafana knows only
  the alerts.
- **Mail service:** Resend.
- **Time:** 11:00, when the second read of a quiet day is done.

## What was decided while building

- **The email describes 11:00,** however late it is sent. So a second try says the same, and no event is in two
  emails as new.
- **The job table is the only memory** of what was sent. A small table of our own would survive a clean-up of
  jobs, but nothing cleans them, and an empty table reads as "not sent", which alerts.
- **A look every 15 minutes** in place of procrastinate's retries. It also covers a worker that was away at 11:00.
- **Settings that are not complete are a warning.** An error would stop the worker, and then nothing is collected.
- **A failed one-time collection is resolved only by a run that did the same work.** The first version took any
  later one. The review found that; on the server's rows its example was right by luck, since that route reads
  everything in force whatever the days. Runs that were killed store nothing about their work, so the owner
  closes those.
- **After a day without an email the next one covers it too,** up to seven days, and says so.
- **A held run follows the dashboard's rule** (`lawc.runs.source_metrics`), so the two cannot disagree.

## What real days showed

The emails of six past days were made from the server's rows and compared with the mockups. Three mistakes
showed up that no invented example had:

- Backfills that were rejected, and whose files were read again later, stayed open for ever.
- "Sat 13:01 to 20:43" had no day for its end when that was today.
- A document from a held run counted as arrived when it was downloaded, not when the run was released.

## Still to do

The Resend account, the settings on the server, the first real email and then the alert rule, each with the
owner's go.
