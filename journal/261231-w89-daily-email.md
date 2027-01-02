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
- **An alert that fires is never hidden.** Each line names the alerts that it is about, and until when. At the
  end one check joins an alert to such a line, or gives it its own. The first version had a rule per alert, and
  the review found three of them that hid an open problem: behind a repair that was going on, behind a document
  that had arrived long ago, and behind a refusal that had only seemed to end. A line too many is better.
- **Only a run that would resolve a problem is waited for.** Any run that was going on used to do.
- **Commands are whole.** The first version said `lawc release 52`, which works nowhere as it is. A long
  collection gets a container of its own: in the worker, the next deploy would stop it.
- **Resolved needs proof.** The second review found six ways in which a line said Resolved too early: a rerun of
  one year that closed ten, half a second reading, a correction of the old version. Each came from a rule that
  guessed. Now there is one rule, and the email says what it cannot know. The price is a line that can stay too
  long.
- **`lawc runs close` ends such a line.** It writes who closed the run and why, and nothing else, so a held run
  can still be released. The phone alert about a run reads another figure and does not see it; the email
  and the command say so. Changing that figure is a follow-up.
- **Closing a run says nothing about a second reading of its files.** The fourth review found that a held one
  disappeared with the run that it read. It now keeps a line of its own.
- **A daily run is resolved by one that started as early.** On the server two trials of 16 and 17 December are
  open again by this rule: no daily run read their first days. The owner reads those days or closes them.
- **The email's commands are tried, not only parsed.** The third review found two that failed: `--route` with a
  route that cannot backfill, and corrections in an order that `lawc release` refuses.
- **After a day without an email the next one covers it too,** up to seven days, and says so.
- **A held run follows the dashboard's rule** (`lawc.runs.source_metrics`), so the two cannot disagree.

## What real days showed

The emails of nine past days were made from the server's rows and compared with the mockups. Four things
showed up that no invented example had:

- Backfills that were rejected, and whose files were read again later, stayed open for ever.
- "Sat 13:01 to 20:43" had no day for its end when that was today.
- On 29 December an alert fired until 12:26 for a run that was released at 08:36: the gauge did not see
  releases then. The email of that day shows both, and since W65 the gauge follows within a minute.
- A document from a held run counted as arrived when it was downloaded, not when the run was released.

## The name in the email

The owner chose the product's name, Constanto, on the evening of 31 December. The subject, the footer and the
example of a sender say it. The repository, the package, the Grafana folder and the alert titles keep
`law-collector`, because the email finds its alerts by them.

## The first emails

- **31 December, 23:10 CET:** one trial email, sent by hand for that day. It arrived, and the owner accepted the
  layout as it is. It can change as features and portals are added, so a new one comes with a look at the email
  ([daily email §9](../docs/daily-email.md#9-verification)).
- **1 January, 11:01 CET:** the first scheduled one, taken by the mail service at the first try. Made again from
  the server's rows, it has the same subject. It names the four documents that were refused that morning.

## Still to do

Nothing. The alert rule "daily email not sent" has been loaded in Grafana since 1 January 2027, 13:17 CET.
