# Tests that failed between 04:30 and 04:40

On 2027-01-02 a measurement on GitHub's machines ran the database tests 53 times. Every run
that was going on between 04:30 and 04:40 in Amsterdam went wrong: three ended with 25, 32 and 1
failed tests, and five never ended, until the job's limit of an hour stopped them.

**Cause.** The toy source of the tests has the schedule `30 4 * * *` in Amsterdam time.
Procrastinate queues a scheduled job up to ten minutes late, when a worker starts. So each test
that starts a worker in those ten minutes got one more run of the toy source. In one test that run
waited for a gate that never opens, so the whole suite would wait until the job's time limit.

**Proof.** With procrastinate's clock set to 04:35 and nothing else changed, 33 tests fail and at
least one waits for ever. With the mend, all 2,442 tests of the same folders pass at that clock.

**Mend.** `tests/conftest.py` gives procrastinate's schedules a fixed time in every test: 09:03 in
Amsterdam, when no source, no daily email and no hourly clean-up is due. The five-minute and
one-minute jobs are still queued, as before. Production code did not change: there, a run that is
queued up to ten minutes late is what we want after a restart.

**Not explained.** One more run, between 03:45 and 03:51 in Amsterdam, had one failed test. Its name
was not recorded, and the clock of that moment breaks nothing. Postgres's disk safety was off in
that run and in 18 later ones, which all passed.
