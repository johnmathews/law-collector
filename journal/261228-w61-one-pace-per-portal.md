# 2026-12-28: one pace per portal, changed while runs collect (W61, first part)

**Why:** the owner wants to set the request rate of each portal without a release, and to find a good
one by careful steps, with evidence. Until today each process paced itself, so two processes on one
portal added up, and after a bot check the next run asked again.

**Built:** the pace in Postgres ([ADR-0020](../docs/adr/0020-shared-pace-per-portal.md)), `lawc rates`,
trials that count their own hours, the record of each portal's answers with what was known before, and
the alert "portal closed". The [design](../docs/specs/261228-request-rates.md) has the owner's approval.

**Choices while building:**

- **A closed portal stops a run at once.** Before, the run went on and marked each later document as
  failed without asking for it. The same now holds for a pause that is too long.
- **A pause belongs to the portal, patience to the caller.** The two settings for long waits left
  `eu_cellar`'s `source.toml`. A run waits up to an hour on any portal, a command one minute.
- **Strain is counted over two slots of five minutes,** the running one and the one before. So the
  window is 5 to 10 minutes long, and one table serves both the record and the rule.
- **The rule for a wrong rate is in SQL and in Python.** The turn is one statement, and `lawc rates`
  needs the same answer. A test compares the two.
- **The worker reads the closed portals from the table every 30 seconds.** Prometheus does not scrape
  a backfill container, and that is where most requests come from.

**Found on the way:**

- **Three ways to lose a bot check,** found by reviews: an impossible date in `Retry-After`, a body that
  breaks off or cannot be unpacked, and a Postgres that is away at that moment. A refusal now counts
  from its status and headers, goes into the log first, and is stored however long that takes.
- **Each download from the EU would have been a "problem".** It is a redirect and then the file, and the
  record counted the redirect as an error. About 42,000 false rows were on their way.
- **Two requests at once after a wait for the row.** The statement read the clock before it got the
  row. It now locks the row first.
- A review found that a portal's header text could steer the terminal that shows it, and that a page
  could make the repair agent slow a portal down for every run. Unprintable characters are now stored
  as spaces, and the agent's server errors are no sign of strain.
- A run that waits for Postgres outlives its run lock, because Postgres drops the lock with its
  connection. Two real processes then collected one source side by side. A run now checks its lock
  before each request, each document and its end, and stops when it may have been replaced.
- **One 404 would have turned a lost lock into an incident.** Triage counts errors against 404s, and
  the stop counted as one error. With the healer on, that queues a paid repair session. The run now
  records why it stopped, and triage reads that. The other way out, counting more errors than there
  were, would have made the record untrue.
- The first draft of that rule excused a failed hash and could blame a healthy portal for a lost lock.
  The coordinator found both by reading. Each has a test.
- A redirect to a captcha elsewhere was in the record as "all is well". Only a redirect that is
  followed is.
- The run tests opened a database connection per query, and Docker Desktop dropped connections under
  them. With a pool, as in production, 55 of them take 7 seconds instead of 14.

- **A bot check met while Postgres was away was stored too late.** The tries came up to 30 seconds
  apart, and in a test the other process sent 50 requests in that time. The refusal is now tried each
  second, and a run that noticed the outage waits 25 seconds before it asks again. In the same test the
  other process now sends none.
- **The first fix held only for a restart.** After a network fault the connections in the pool are dead
  without a sign, and each cost a hanging try: 48 seconds with three of them. A refusal now gets new
  connections as well. The worst case measured is 16 seconds.
- **The second fix broke another case.** With only new connections, a refusal was never stored while
  Postgres was at its connection limit, and the others noticed no outage. A review had named the case,
  and it was put aside as unlikely; the gate did not accept that. Both ways are now tried.
- **A slow commit or a late answer put two requests together.** A turn that arrives later than the gap
  is given up, three in a row at most.
- **Several texts told the operator to wait for the next run.** That is no longer enough: the portal
  stays closed until the owner opens it. The alert, the verdict and the documents now say so.
- Tests that measured the distance between requests with their own clock could fail on a busy machine.
  A trigger in the test's database now notes each turn, so Postgres's clock measures it.

**Not yet:** `lawc rates show`, the dashboard, the alert "trial ended" and the onboarding steps are the
second part. No portal has been asked at a new rate.
