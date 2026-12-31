# 2026-12-30: a run that got too little (W77, part 2)

**Why.** The 60% volume rule compared a day with the median of its weekday. It stopped ordinary quiet
days, and it could not see a list that lacked a third. One unreadable act in four languages could also
stop a whole quiet day.

**Decisions**

- **Compare documents, not numbers.** Two runs read the same 48 hours, so what the first listed there
  must come back in the second. Under 80% of at least 20 documents is short.
- **Publish a short run, and keep the start.** What it found is right. The next run reads its days again.
- **No new verdict and no migration.** The mark is in the run's row (`stats.short`), so the API and the
  tables stay as they are.
- **Nothing found where 20 or more were due counts as documents missing**, so it gets the retry and the
  message. An empty weekend with little due stays ordinary.
- **One retry, on the same route, after three hours.** Another route reads less by design, and on 30
  December the EU's list was short for hours.
- **After seven days a short run moves on, an empty one never does.** Past 29 days the Dutch event files
  lose withdrawals, so an alert on the age of the start comes at 14 days. It also covers held and
  quarantined runs, which leave the start where it is too.
- **A short or empty run closes no incident**, also when a person releases it: releasing publishes what
  was collected and does not say that the fault is solved.
- **Unreadable documents stop a daily run from three laws on**, or from over half of the documents. A
  backfill keeps the plain 5%, because a person starts it and looks at the result.
- **A repair session is told of two faults:** the one that opened the incident, and the latest one that
  joined it, whose files it gets. Before, it was told the first reason with the number of the latest run.
  The reasons themselves left the task: they can quote a portal's text, so the agent reads them as data.

**After the review (2026-12-31)**

- **The seven days count from the first short run that read documents,** in calendar days. They counted
  from the last whole run, so a week of quarantined runs used them up, and the first cut list after it
  would have moved the start past documents that nobody read.
- **A run with a later `--since` never moves the start.** It did so before W77 too.
- **An empty answer on a weekday also gets the retry,** and a retry is marked in its row, so it never
  starts another. It waits in a job without the source's lock.
- **New failures are compared with the last published run,** not with a quarantined or held one between.
- **The agent's good files come from a whole run** that still has them: staged files go after 3 days.

**What it cannot see.** With fewer than 20 documents due it says nothing, and new documents that a list
lacks are never due. Two or three runs read each document, which covers most of that.

**Next.** The Grafana rules and the table are in the repository and are loaded only with the owner's go.
