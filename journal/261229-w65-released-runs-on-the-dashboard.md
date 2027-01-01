# W65: the worker sees a run that another process released

On 29 December the daily `nl_bwb` run (52) was held at 06:30 CET, and John approved it. It was
published at 08:36 CET with `lawc release`. Three hours later the dashboard still said `held`
and "1 day" since the last good run, and the alert "run held for review" was still firing.

**Cause.** The worker keeps the verdict and the time of the last good run in its memory.
`lawc release` is a process of its own, so it changed the database and its own copy of the
metrics, which ended with it. The worker would have noticed at the next `nl_bwb` run or at
its next start. Before that, "source stale" would have fired falsely, 36 hours after the last
good run it knew.

**Decision.** The worker reads both from the database every 30 seconds, as it already does for
the portals. Rejected: a message from `lawc release` to the worker, because every other command
that stores a verdict would need one too.

**Details that matter.**

- A reading that began before a run was judged can arrive after it. So a reading never replaces
  a newer run, and the last good run only moves forward.
- An outage is logged when it starts and when it ends, not at every reading.
- A dead run whose publish is tried again can be judged after a newer run. It no longer takes
  the gauge back either.
- This changes what sends a message: a held or rejected `lawc run` or backfill of an enabled
  source now raises the alert, which it did only after a restart of the worker before.
- Only enabled sources are read. A source without a schedule would raise "source stale".
