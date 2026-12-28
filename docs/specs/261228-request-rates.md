# Request rates per portal: set, measure and tune them while collecting

**Status:** proposed, waits for the owner's approval. **Last updated:** 2026-12-28. **Last verified:** not yet: nothing is built. **Supersedes:** none.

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
- **The table `fetch_host` holds the rate in use,** one row per host.
- **Before each request, a process asks the row for its turn.** One `UPDATE` takes the turn if the
  gap since the last request is over and the host is open. Otherwise the process sleeps and asks
  again. Postgres's clock decides.
- **A change counts from the next request,** so within seconds. Only a pause that the portal asked
  for delays it.
- **The rate is checked at every turn.** A value below 1 or above the ceiling counts as wrong: the
  start rate applies, and the log says so.
- **No database, no request.** A run stops, as it does today when Postgres is away.
- **`lawc discover` and `lawc count`** use the shared pace too. Without a reachable database (a
  laptop with no stack) they print a warning and use the start rate alone.
- **Requests are evenly spaced.** The burst of two on the Dutch document server goes away.

## 5. What makes a portal slow down or stop

| Sign | What happens | How it ends |
| --- | --- | --- |
| A bot check or a 403 | the host closes for every process, and an alert goes out | `lawc rates open` |
| 429, or a `Retry-After` | every process pauses as long as the portal asks; then the rate goes back | by itself |
| 10 addresses with a server error or a timeout within 10 minutes | the rate goes back | by itself |
| Answers twice as slow, during a trial only | the trial ends | by itself |

- **"Goes back"** means: during a trial, to the last rate that held, and the trial ends. Outside a
  trial, to half the rate, until one hour passes without a sign.
- **The count is in addresses,** because one broken document in four languages gives 12 errors.
- **HTTP 300, 204, 404 and 410 are no signs.** They say something about a document. The 32 traceable
  download errors of the EU run of 26 December were all HTTP 300.
- **Slowness compares the median time to the first byte** of the last hour with the last hour
  before the trial, with at least 500 requests in each.
- **Requests already on their way cannot be called back.** Each process looks at the host's state
  again before every request, so no new one starts after the host closes.
- **A run that meets a closed host** ends `blocked` and publishes nothing, as today.
- **The waiting rules of a run stay** ([fetch layer §3.1](../fetch-layer.md#31-long-waits)): the
  longest wait and the budget per run. A process that may not wait gets `throttled`.

## 6. Experiments

1. **The owner approves a step:** `lawc rates set publications.europa.eu 48 --by john --why "..."`.
   A rate above the last one that held starts a **trial**. The command refuses more than 25% above
   that rate, and anything above the ceiling.
2. **The trial runs on real work.** It holds after **24 hours of collecting at that rate** with none
   of the signs in section 5. Time counts in slots of 5 minutes with at least 75% of the possible
   requests, so quiet hours do not count.
3. **The result reaches the owner** as one Pushover message: the trial held, with the command for the
   next step, or it ended and why.
4. **Nothing goes up without the owner.** Going down, or back to a rate that held, works at once.

| Host | Start | Steps | Ceiling | Why this ceiling |
| --- | --- | --- | --- | --- |
| `publications.europa.eu` | 40 | 48, 60 | 60 | run 7 ran at up to 60 for 41 hours with no refusal; the bot check came 53 minutes later, cause unknown |
| `repository.officiele-overheidspublicaties.nl` | 120 | 150, 180 | 180 | three backfills ran at 120 for 7 to 14 hours with no refusal |
| `zoekservice.overheid.nl` | 60 | none | 60 | a daily run asks it once or twice |
| `repository.overheid.nl` | 60 | none | 60 | a few requests a day, and it has answered 500 and 504 |

A higher ceiling is a pull request, with the evidence in it.

**Large backfills are needed for this.** The daily runs take 1 to 25 minutes, so 24 hours of
collecting would take weeks. The EU backfill that ends about 30 December is the last one planned.

**A new portal** starts at 30 a minute, one request at a time, with a ceiling of 60. When the portal
publishes a limit, the ceiling is 80% of it. The onboarding checklist gets these steps: read the
published rules, ask the portal's owner, start slowly, then use the first backfill for the trials.

## 7. The record

| Table | One row per | Holds |
| --- | --- | --- |
| `fetch_host` | host | rate in use, last rate that held, pause, closed since when and why |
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
- `lawc rates set | close | open | note <host>`: each asks for `--by` and `--why`.
- **Grafana:** the worker reads the tables and exposes the rate in use, the rate reached, the
  problems and "closed" per host. So backfills show up there for the first time.
- **Two alerts:** a portal is closed; a trial ended.

## 8. Two pull requests

| Part | Holds |
| --- | --- |
| **W61a** | the tables, the shared pace, `ceiling_per_minute`, going back and closing, the record, `lawc rates` with `set`, `close`, `open` and `note`, the "closed" alert, ADR-0020 |
| **W61b** | counting a trial's hours, the slowness rule, `lawc rates show`, the known evidence, the dashboard, the "trial ended" alert, the onboarding steps |

W61a is enough to change a rate safely and to record what happens. Until W61b, a person reads the
hours of a trial from the table.

**Files besides lane c's own:** `src/lawc/cli.py`, `src/lawc/db/models/fetch.py` (new),
`src/lawc/runs/service.py`, `src/lawc/runs/worker.py`, `src/lawc/healer/tools.py`,
`src/lawc/healer/driver.py`, one line in each `source.toml` (`eu_cellar`, `nl_bwb`, `nl_op`,
`_template`), `deploy/grafana/**`, their tests, `docs/adr/0020-*.md`, `docs/adr/in-force.md`,
`docs/README.md`, `docs/data-model.md`, `docs/health.md`, `docs/operations.md`,
`docs/sources/README.md`, `docs/sources/eu-cellar.md` §2.1 and `CLAUDE.md` (commands).

## 9. How it is tested

No test asks a real portal. A small server on the test machine plays the portal, and two real
processes share one Postgres:

- together they stay within the rate
- a new rate reaches both while they collect, within 5 seconds
- after a bot check to one of them, neither sends another request, and a new process does not either
- a missing, zero or too high value gives the start rate

A test may bring its own clock, as most fetch tests do. It then gets today's pace in memory.

## 10. Decisions for the owner

1. The ceilings and steps in section 6.
2. Whether the current EU backfill tries 48 a minute. It needs one more restart, about 50 minutes.
   Proposed: yes, if W61a is live by 12:00 CET on 29 December; otherwise the next large backfill.
