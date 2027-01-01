# W69: what the repair agent did, and what it cost

The repair agent has never run in production. Before it does (W70), a person must be able to see
what a session did and what it cost. Until now `agent_session` held the money only: the steps were
lost when a session ended, and a second attempt overwrote the first one's patch.

## Decided with the owner

- **Texts stay 90 days,** the row with outcome, tokens and cost for good.
- **One new alert,** at half of the month's cap ($25).
- **Grafana and a command, no web page.** The web app is for subscribers.
- **The documents count as public,** so a name in one needs no further measures.

The design is `docs/specs/261229-repair-agent-record.md`.

## What was found on the way

- **The worker never called `AgentBudget.refresh`** at its start, though the documentation said so.
  Each deploy would have set "budget exhausted" back to 0 and ended a firing alert. A test failed on
  it first; the worker now reads the figures at its start and every 30 seconds.
- **A cost could get lost.** When the database was away at the end of a session, `settle` raised and
  the measured cost was gone. It is now tried again for five minutes.
- **Text of documents in the log was hidden, and is not any more.** The first versions logged only the
  class of an error, because its message can quote a document. The owner decided that the documents are
  public and may be in the logs, so errors are logged whole again: hiding them only makes a fault
  harder to find.
- **"Spent per month" used `sort_by_label`,** which Prometheus only runs with an experimental flag. The
  local picture had the flag on. The panel sorts in Grafana now.

## What the gate found

- **The alert would have repeated until the month ended.** It fired on "more than half", and Grafana
  repeats a firing alert. The worker now reads from the tables when half was reached, and the alert
  fires for three hours after that moment. `promtool` ran it over simulated days with a restart,
  outages and a new month: one message each time.
- **A finished session could read "worker stopped"** when its outcome was not saved at the first try.
- **A month without a session showed $0** in the bars.
- **A stop on a silent connection took 40 seconds.** Nothing waits for such a save any more.

## How it was checked

Breaking the code in 27 places turned a test red each time. The first round did not: the test that a
stopping worker stops at once could not fail, because the expected cancellation hid the timeout. It
counts the tries now.
