# Request rates per portal: set, measure and tune them while collecting

**Status:** approved by the owner on 2026-12-28; the first part (W61a, section 8) is on the server, the second (W61b) is built, the third is open. **Last updated:** 2026-12-28. **Last verified:** 2026-12-28 ([two processes](../../tests/runs/test_two_processes.py), [the shared pace](../../tests/runs/test_shared_pace.py)). **Supersedes:** none.

> Purpose
>
> The design of unit W61 ([issue #100](https://github.com/johnmathews/law-collector/issues/100)):
> how the request rate of each portal changes without a restart, what law-collector
> records about each portal's answers, and how it finds a good rate by careful steps.

## 1. Goals and limits

**The owner asked for** (28 December 2026):

- a request rate that configuration changes, with no restart or redeploy
- the best speed per portal, found by experiments
- a record per portal of the problems met, such as bot checks and error codes

**The owner decided:** a person approves each step up. Automatic steps come later.

**Fixed rules:**

- Nothing works around bot protection. After a bot check, only the owner reopens the portal.
- No request is made only for a test. An experiment uses real collecting work.
- An experiment never looks for the point where a portal blocks. Its result is the fastest
  rate that held, which is lower than the real limit.

**Not in this unit:** automatic steps up, a settings page in the web app, a second address or a
proxy, and changing the number of requests in flight while a run works (`source.toml` keeps it).

## 2. How it works today

- Each run reads the rate from `source.toml` once, at its start.
- Each process keeps its own pace in memory. Two runs on one portal add up: both Dutch sources
  ask the same document server.
- A bot check stops one run. The next run asks again.
- Prometheus does not read backfill containers, so a bot check in a backfill raises no alert.

## 3. Approaches

| Approach | For | Against |
| --- | --- | --- |
| **A. The pace lives in Postgres (chosen)** | one exact pace over all processes; a change or a stop counts from the next request; no new service | one or two short queries per request |
| B. Each process rereads a setting every few seconds | small change | processes still add up; a stop arrives late |
| C. All requests go through one gateway service | one pace, for any program | a new service to run, and it has to open the encrypted traffic |
| D. One run at a time per portal | simple | a backfill of days would hold up the daily runs |

A fits what the project has: every run needs Postgres already, and at most a few requests a second
go out. A switch that changes while the app runs belongs in the database (Golden Path BE-08,
2026-12-28).

## 4. One pace per portal

A portal here is one host name. Rates are in **requests per minute**.

- **`source.toml` holds the start rate and a new ceiling,** `ceiling_per_minute`. A host without a
  ceiling cannot go above its start rate. A test fails when two sources give one host different
  values.
- **The table `fetch_host` holds what the owner set,** one row per host. Until the first
  `lawc rates set`, the start rate applies. After it, the set rate wins, also over a later edit of
  the start rate. The ceiling in the repository always wins.
- **Before each request, a process asks the row for its turn.** One `UPDATE` takes the turn if the
  gap since the last request is over and the host is open. Otherwise the process sleeps and asks
  again. Postgres's clock decides.
- **A change counts from the next request,** so within seconds. Only a pause that the portal asked
  for delays it.
- **A wrong value gives the start rate:** below 1 or above the ceiling. The log says so.
- **Nothing stays locked.** A turn and a pause are times in the row, and they pass by themselves
  when a process dies. Only a closed host waits for a person.
- **The cost is small.** Measured on the development machine, with 2 to 4 tasks of one process that
  share a pace of 40 or 180 a minute: a turn takes 11 to 26 ms (median) and the record 4 ms. They
  reached at least 98% of the rate. Not measured yet: several processes, and the server.
- **No database, no request.** When Postgres is slow or restarts, the turn tries again for up to 10
  minutes. After that the run stops as `failed`, and `--reuse-run` continues it. The other queries
  of a run have no such retry today, and this unit does not add one. A run that waited checks its run
  lock, which Postgres drops with its connection (added while building).
- **`lawc discover`, `lawc count` and `lawc compare`** use the shared pace too. The first two also work
  without a reachable database: they print a warning and use the start rate alone. A laptop cannot
  see what the server has closed, so the onboarding steps say: ask a portal from the server. In
  production they do not go on alone (changed while building: a slow database or a missing setting would
  have been enough to ask a closed portal).
- **Requests are evenly spaced.** The burst of two on the Dutch document server goes away.

## 5. What makes a portal slow down or stop

| Sign | What happens | How it ends |
| --- | --- | --- |
| A bot check, or a 403 to a run or a command | the host closes for every process, and an alert goes out | `lawc rates open` |
| 429, or a `Retry-After` | every process pauses as long as the portal asks, and the rate goes back | by itself |
| Within 10 minutes: at least 3 server errors or timeouts, and at least 1 in 5 requests | the rate goes back | by itself |

- **"Goes back" during a trial:** to the last rate that held. The trial ends.
- **"Goes back" outside a trial:** to half the rate, until one hour passes without a sign. More signs
  make the hour start again; they do not halve again.
- **After a change, signs count again after 10 minutes,** so one problem counts once. A bot check
  always counts.
- **One broken document is not strain.** Four languages with three tries each give 12 errors, about
  3% of ten minutes at 40 a minute.
- **HTTP 300, 204, 404 and 410 are no signs.** They say something about a document. All 32 traceable
  download errors of the EU run of 26 December were HTTP 300.
- **A 403 to the repair agent** ends that session only: the agent chooses addresses itself, so it can
  ask for one that no run would. The commands ask only what a source's own code asks, so there a 403
  closes the host. For the same reason its server errors are recorded but are no sign (added while
  building, after a security review).

**What a run does:**

- **Closed host:** it stops at once as `failed` with the verdict `blocked`. Today it goes on and
  marks every later document as failed. Its staged documents stay while the host is closed, so that
  `--reuse-run` can continue. Today they go after three days.
- **Pause:** it waits, up to an hour at a time and three hours in all. These are the limits of
  `eu_cellar` today; now they hold for every host. Past them, the run stops as `failed`.
- **The three commands and the repair agent** do not wait longer than 60 seconds. `lawc compare` then
  says that its result is incomplete.
- **A request already on its way cannot be called back.** No new one starts after the host closes.

**Ending a pause early** (approved by the owner on 28 December 2026, after the first part): `lawc rates
resume <host> --by <who> --why <why>`. A pause can last up to 7 days, and both Dutch sources share a
host. Only a person can end one. It opens no closed host and raises no rate. An alert goes out when a
pause is longer than a run waits, with the portal and the end of the pause.

**Opening again:** `lawc rates open <host> --rate N --by <who> --why <why>`. N is at most the last
rate that held, and it becomes the last rate that held. Every step up from there is a trial again.

## 6. Experiments

1. **The owner approves a step:** `lawc rates set publications.europa.eu 48 --by john --why "..."`.
   A rate above the last one that held starts a **trial**. The command refuses more than 25% above
   that rate (below 4 a minute: more than one request a minute extra), and anything above the ceiling. The start rate counts as held.
2. **The trial runs on real work.** It holds after **24 hours of collecting at that rate** with none
   of the signs in section 5. Time counts in slots of 5 minutes with at least 75% of the possible
   requests, so quiet hours do not count.
3. **Without work, a trial waits.** The rate stays, and the hours count on with the next work.
4. **The result reaches the owner** as a Pushover message: the trial held, with the command for the
   next step, or it ended and why. It gives the answer times before and during the trial. Grafana
   sends a second one, "resolved", about three hours later; it means nothing more. When the trial
   ended because the portal closed, only "portal closed" comes.
5. **Nothing goes up without the owner.** Going down, or back to a rate that held, works at once.

**Slower answers do not end a trial by themselves.** Discovery pages, redirects and files take
different times, so a different mix of requests would look like strain. The owner sees the times and
decides about the next step.

| Host | Start | Steps | Ceiling | Why this ceiling |
| --- | --- | --- | --- | --- |
| `publications.europa.eu` | 40 | 48, 60 | 60 | run 7 ran at up to 60 for 41 hours with no refusal; the bot check came 53 minutes later, cause unknown |
| `repository.officiele-overheidspublicaties.nl` | 120 | 150, 180 | 180 | three backfills ran at 120 for 7 to 14 hours with no refusal |
| `zoekservice.overheid.nl` | 60 | none | 60 | a daily run asks it once or twice |
| `repository.overheid.nl` | 60 | none | 60 | a few requests a day, and it has answered 500 and 504 |

A higher ceiling is a pull request, with the evidence in it.

**Large backfills are needed for this.** The Dutch daily runs take 1 to 25 minutes, and the EU source
has no daily run yet. The first job for a trial is collecting the 12,111 older EU acts (about 42,000
documents), planned after the seven-day test. That takes an estimated 38 hours at 40 a minute and 32
at 48, so it can finish one step. The next step then waits for the next large job, such as the first
backfill of a new portal.

**The EU backfill of 28 to 30 December is not used.** A restart reads the collected documents again,
at about 270 a minute. At 12:00 CET on 29 December that is an estimated 40,000 documents, or 2.5
hours, and 48 a minute would win about 2.7 hours. The trial could not complete its 24 hours either.

**A new portal** starts at 30 a minute, one request at a time, with a ceiling of 60. When the portal
publishes a limit, the ceiling is 80% of it. The onboarding checklist gets these steps: read the
published rules, ask the portal's owner, start slowly, then use the first backfill for the trials.

## 7. The record

| Table | One row per | Holds |
| --- | --- | --- |
| `fetch_host` | host | rate set, last rate that held, half speed until, pause until, closed since when and why |
| `fetch_host_event` | change | what, old and new rate, who, when, why |
| `fetch_slot` | host, 5 minutes and rate | requests, count per status, bot checks, network errors, waits asked for, times to the first byte in buckets |
| `fetch_issue` | problem answer | time, run, address, status, rate, the header or error that names the problem |

- Every process writes to it, backfill containers too. Nothing expires: a busy host adds fewer than
  300 slots a day.
- **The evidence known so far goes in with the migration,** as events marked with their origin (run
  number or document).

**How the owner sees it:**

```
$ lawc rates
portal                                         rate  reached  ceiling  state
publications.europa.eu                           48       47       60  trial: 9 of 24 hours, no strain
repository.officiele-overheidspublicaties.nl    120        -      180  held
zoekservice.overheid.nl                          60        -       60  held, at its ceiling
```

- `lawc rates show <host>`: per rate the hours, requests, problems and answer times; then the
  history.
- `lawc rates set | close | open | resume | note <host>`: each asks for `--by` and `--why`.
  `close` stops a portal by hand. `resume` ends a pause early.
- **Grafana:** the worker reads the tables and exposes the rate in use, the rate reached, the
  ceiling, the state and the problems per portal. So backfills show up there for the first time. The
  dashboard has a table of all portals, a graph per portal and the problems per day (the owner's choice
  from two pictures, 2026-12-28).
- **Three alerts:** a portal is closed; a trial ended; a pause is longer than a run waits.

## 8. Three pull requests

| Part | Holds |
| --- | --- |
| **W61a** | the tables, the shared pace, `ceiling_per_minute`, all of section 5, trials with their hours, the record with the known evidence, `lawc rates` with `set`, `close`, `open` and `note`, the "closed" alert, ADR-0020 |
| **W61b** | `lawc rates show`, the dashboard, the "trial ended" alert, the onboarding steps, `lawc rates resume` and the "long pause" alert |
| **W61c** | what happens in rare faults: a stopped `lawc run`, a database that fails for a moment, a deploy while a portal is closed |

W61a is enough to run a trial safely. Until W61b, `lawc rates` shows how it ended, and no message goes
out.

**Files besides lane c's own:** `src/lawc/cli.py`, `src/lawc/db/models/fetch.py` (new),
`src/lawc/runs/service.py`, `src/lawc/runs/worker.py`, `src/lawc/runs/jobs.py`,
`src/lawc/healer/tools.py`, `src/lawc/healer/driver.py`, one line in each `source.toml` (`eu_cellar`, `nl_bwb`, `nl_op`,
`_template`), `deploy/grafana/**`, their tests, `docs/adr/0020-*.md`, `docs/adr/in-force.md`,
`docs/README.md`, `docs/data-model.md`, `docs/health.md`, `docs/operations.md`,
`docs/sources/README.md`, `docs/sources/eu-cellar.md` §2.1 and `CLAUDE.md` (commands).

## 9. How it is tested

No test asks a real portal. A small server on the test machine plays the portal, and two real
processes share one Postgres:

- together they stay within the rate
- a new rate reaches both while they collect, within 5 seconds
- after a bot check to one of them, neither sends another request, and a new process does not either
- a process that is killed does not hold up the other
- a run survives a Postgres that is away for a minute between two turns
- a missing, zero or too high value gives the start rate

A test may bring its own clock, as most fetch tests do. It then gets today's pace in memory.

## 10. The owner's decision

The owner approved this design on 28 December 2026, with the ceilings and steps of section 6, and later
that day the two additions about pauses in section 5. Each step
up on a live portal still needs its own yes.
