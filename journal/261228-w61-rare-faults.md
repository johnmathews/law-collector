# 2026-12-28: rare faults around the shared pace (W61, third part)

**Why:** the reviews of the first two parts ([pace](261228-w61-one-pace-per-portal.md),
[what the owner sees](261228-w61-what-the-owner-sees.md)) left a list of faults that need two rare
things at once. No rate goes up on a real portal before they are fixed.

**Fixed:**

- **`docker stop` on a run or a backfill was not heard.** As the first process of a container it had
  no answer to SIGTERM, so Docker killed it a minute later and its run stayed `running`. It now ends
  as `cancelled`, with exit code 143.
- **A 429 or a pause was lost when the answer broke off in its body,** or when the run was stopped just
  then. It counted as "no answer", and the next try went out at the normal rate. It was found while
  reading for the second case; the first was in the live version.
- **A run that a person cancelled while Postgres was away was started again.** The run lock goes with
  the connection, so the cancel succeeded. The run then wrote `failed` over `cancelled`, and triage
  retried it. The first fix only covered the check of the lock; the review found that a 403, a 404, a 503 or
  a stop still wrote over it. A run's row is now closed in one place, which looks at it first, and the
  publish looks too.
- **A run rested 25 seconds after any error of the database.** After one that Postgres answered with it
  is 3 seconds now: no try hangs then, so the refusal of another process follows at once.
- **A refusal had one way to the database when the first try failed within a second,** and no line in the
  log when that failed.
- **A reading of the portals that could not be ended stopped all later ones,** and the worker's own stop.
  It is left behind now, three at most.
- **Old readings looked like new ones.** A metric has the time of the last reading, and an alert goes out
  after 15 minutes without one. It starts at 0 with the worker, and the alert looks an hour back: otherwise
  a worker that waits for Postgres, or starts again and again, would have sent nothing.
- **Half an answer could be stored as a whole one,** if a source declared 429 or a server error as good.
  None does.
- **Several portals in one push** could pass Pushover's 1,024 characters. Each portal has its own push.
- **Texts:** an error that the database answers with is not called an outage, and `lawc compare` leaves a
  work id with a line break out of its commands.

**Left as it is, on purpose:**

- **A lock wait rests as long as an outage.** From the outside both are a try without an answer.
- **"Could not record" can be a false alarm** when a second signal comes in the moment of the commit. It
  errs on the safe side: closing a closed portal changes nothing.
- **A pause of a few seconds over an hour sends no message of its own.** A lower threshold would send a
  false one for each pause of exactly an hour, which a run waits out. The run that stops is quarantined,
  and that has an alert.
- **A pause that grows by seconds can send two messages.** Both name the right time.
