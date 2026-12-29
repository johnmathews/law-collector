# A record of what the repair agent does and what it costs

**Status:** approved by the owner on 2026-12-29; being built. **Last updated:** 2026-12-29. **Last verified:** 2026-12-29 ([the budget](../../src/lawc/healer/budget.py) and [the driver](../../src/lawc/healer/driver.py), read at 9b50db9). **Supersedes:** none.

> Purpose
>
> The design of unit W69: what law-collector saves of each repair session, how the owner reads
> it back, what Grafana shows of the money, and how long the texts stay. The agent itself is
> described in [the repair agent](../repair-agent.md).

## 1. Goals and limits

**The owner asked** (29 December 2026) to be able to track the agent's actions and costs before it is
switched on.

**Today:**

- The cost of a session is saved, and the caps are enforced.
- Its steps are thrown away when it ends.
- A second attempt overwrites the first one's result on the incident.
- Grafana shows no amount.
- The "budget exhausted" metric is not set when the worker starts, although the documentation says
  so. A restart would end a firing alert.

**Not in this unit:** switching the agent on, its access to Docker, its memory (W70).

## 2. What is saved

**One row per session**, in `agent_session`, which exists. New in it:

- the incident and the number of the attempt
- how it ended: finished, failed, out of time, or the worker stopped
- what came of it: fix proposed, part of a fix, no fix, with the reason
- the patch, the host's replay of it, and the pull request
- the calls to the model and their tokens, which the proxy already logs (Golden Path AI-19,
  2026-12-29)
- whether the cost was measured, or is the whole cap because the real amount is unknown

**One row per step**, in a new table `agent_step`: when, what kind, and the text. A step is something
the agent says, a tool it uses, or the answer it gets.

| Limit | Value |
| --- | --- |
| One text | 2,000 characters, as the runner cuts it today |
| One session | 2,000 steps and 2 MiB; after that the steps are only counted, and the record says how many are missing |
| Expected | under 0.5 MB a session |

**When the worker stops in the middle,** the steps so far are there: they are written within two
seconds, not at the end. The session counts as working for an hour at most, then as "worker stopped",
at the whole session cap.

**When the database does not answer,** the session goes on and its steps wait in memory. What could
not be saved is counted in the row and logged, without the text.

## 3. How long it stays

- **The row of a session stays for good,** with its outcome, times, tokens and cost.
- **The texts go after 90 days:** the steps, the patch, the replay and the reasons in words, also the copy on a closed
  incident. The setting is `LAWC_HEALER_TEXT_DAYS`.

The owner chose 90 days (29 December 2026): long enough to compare a quarter of repairs. The documents
the agent reads are already public, and one rarely names a private person, so the owner asks for no
further measures.

## 4. Where the texts can go

- **Into Postgres, onto the terminal of `lawc agent show`, and into the log.** The steps themselves are
  not logged, but an error or the reason of an outcome is logged whole and can quote them. The
  documents are public, so nothing hides that (the owner, 29 December 2026).
- **No metric or Grafana panel holds a text:** as a label it would make a new series each time.
- **No key** is in a step, the record or a log line. Only the proxy reads the API key (ADR-0015).
- **The pull request does not change.** It gets what it gets today and nothing from the steps.

## 5. How the owner reads it

- **`lawc agent list`** prints the sessions, one line each.
- **`lawc agent show 13`** prints one session: outcome, cost, and every step. `--patch` adds the patch
  and the replay.
- **No web page.** The web app is for subscribers and has no admin part; a page would need one.

## 6. What Grafana shows

The row "Repair agent" on the existing dashboard gets:

- **The agent now:** switched off, ready, working, or stopped because the month's money is spent
- **Spent this month**, and **left this month**; a working session holds its $5
- **Last 10 sessions:** source, incident, attempt, outcome, time, steps, tokens, cost, pull request
- **Spent per month**, from the first month with a session, with the cap as a line

Without a session it says "no session yet" or "none yet this month", never $0. "Incidents by state"
stays; "Agent budget" goes, because "The agent now" says it.

**The figures come from the tables.** The worker reads them every 30 seconds, as it does for the
sources, so a restart loses nothing. The month's amount is the same sum that the cap uses. A month
is a UTC month, as for the cap.

## 7. Alerts

One new alert, **at half of the month's cap** ($25), as the owner chose on 29 December 2026: "look whether the sessions are worth it". One
incident costs $10 at most, so half means at least three incidents, and there is still time to act.
None at 80%: that is $40, and the existing alert "budget exhausted" comes above $45, one session later.

## 8. How it is built and checked

- One pull request, with migration `0011`; tests first.
- A stub agent runs these sessions: a fix, no fix, two attempts on one incident, out of time, a
  refused one, and a worker that is killed. Each must be readable afterwards with its steps and cost.
- The month's amount in the metric is compared with the sum in the database.
