# The machine dashboard, reviewed after its merge

#120 and #123 went live with only their author's own review. An independent review on 30 December
found nothing that breaks the worker, its stop or security, and seven smaller problems, all fixed here.

- **The first failure after a deploy did not show** (confirmed in production). A counter that is born at
  1 has no increase, so `rate` gives 0. In 12 hours the API counted 6 requests and the website 12; the
  graph saw 4 and 6. Every counter now starts at 0. The graph no longer fills in a 0 of its own, so an
  API that is down is a gap.
- **The query for the jobs of a day read every job there ever was** (confirmed: 240 ms on a year of made-up
  jobs, 8 ms now, the same answer). Postgres could not see that few events come after the id it got
  from a subquery. The id is now a query of its own.
- **Jobs that a stopping worker cut short were missing.** They have a column.
- **A backfill started with `docker compose run` counted as the worker**, and `migrate` as monitoring. The page
  now names the containers that monitor; what is neither those nor ours is "backfills and other runs".
- **The age of the figures** was 57 years before the first reading. Now "none yet".
- **A job planned for a time over a day ago** would have hidden the day's jobs. Nothing makes one today.
- **Four tests checked less than they said.** One could never fail.

## What is deliberately not done

- **A slow caller still counts in "How fast we answer".** The review proposed to stop the clock at the start
  of the answer. That would not help: the app reads the whole request first. The panel says it instead.
- **Requests before Prometheus's first look at a new API process** still do not show. That is under a minute.
