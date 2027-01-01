# A portal that never answers ends its run

Issue #167: the worker makes one run at a time, and a run went on after any number of failed documents. Measured
on the test clock: 200 documents that time out at 60 seconds kept one run going for 10 hours.

- **The rule:** a run gives a host up after at least 5 requests in a row without an answer that took at least 30
  minutes together ([fetch layer §3.5](../docs/fetch-layer.md#35-a-host-that-stays-silent)).
- **Number and time, not one of them.** A number alone ends a run on a row of broken documents, which fail within
  seconds. Time alone ends it on a few that time out. 15 minutes was considered: the FCA's API once gave a 502 with
  `Retry-After: 60`, so a broken document there can cost over 2 minutes, and 7 in a row would have been enough.
- **A constant, no setting per host** as the issue proposed: the slowest settings of today (three tries at 120
  seconds) and the fastest both end between 30 and 40 minutes.
- **No second way to stop a run.** It is one more `FetchStoppedError`, beside a closed host and a pause that is too
  long, so the run's record, the triage, the next try and the copies worked as they were.
- **In the look-back it ends only the look-back,** as a long pause does. Otherwise a portal that goes down after the
  day's documents came would cost that day.
- **At the limit an address that answered before is asked once more.** The first version stopped at once. Measured
  then: with 12 silent documents scattered over 60, the first copy reached its end, and the run that went on from
  it met the 12 in a row and ended as if the portal were dead. Before a source's first complete copy, every next day
  would have gone on from the old answers.
- **At most twice in a row, decided after a measurement.** Without a cap, a portal whose list answers and whose 200
  documents do not kept its run going for 10 hours again. Now the third limit ends it, after 1.5 to 2 hours. The 12
  of 60 above need one such question.
- **An answer to a POST that was taken over counts too:** the FCA's API is asked that way, and it is the first source
  that only keeps copies.
- **Not done:** a queue of its own for sources with long daily runs (point 4 of the issue).
