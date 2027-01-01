# Two tests that failed now and then

CI on #146, which changes documents, failed three times on tests that have nothing to do with it (#147, #148).
Both fixes are in the tests. Nothing in `src/` changed.

## The diff of a large law (#148)

The test allows the event loop to stand still for 0.25 seconds. The failures measured 0.30 to 0.32.

**Cause (confirmed).** Python's garbage collection stops every thread. The whole suite ran five times on GitHub
with the collections timed, and the diff test five times in each. One of the 25 diffs met a full collection: it
took 0.339 seconds, and the stall was 0.331. The other 24 stalled 0.043 at most. A test process holds about
490,000 objects by then, twice as many as when the test runs alone, so runs of that test alone showed nothing.

**Fix.** The test times the collections and leaves only those out. The limit stays 0.25. With a diff that blocks
the event loop on purpose, the test still fails, also when a collection falls in it.

The first explanation was a slow machine. The third failure came in the fastest run of the evening, which ruled
that out.

## The connection that a worker test left open (#147)

Two worker tests failed on a database connection that was thrown away while open. Python cleans such a
connection up later, in whichever test runs then, so the tests that failed were not the ones that left it.

**Cause (strongly supported).** `test_a_silent_database_neither_floods_the_log_nor_holds_up_the_worker` lets up
to six held readings go at once and ended at the first good answer. The event loop could close while others were
finishing. In a script that ends six readings at a random moment, 17 of 1,911 ends left a connection open. In
one that ends like the test, it was 1 of 1,922, with the two warnings and the connection state that CI showed.
The test itself was never seen to do it.

**Fix.** The test waits for every reading it let go. If the warning returns, another test does the same: list
the tasks that are alive when each test's event loop closes. In five CI runs the only readings on that list were
stand-ins that never touch the database.

The search also found a test that no CI run is known to have failed on:
`test_of_two_runs_started_together_exactly_one_proceeds` let the first run finish before the second had tried the
lock, when the second was slow to connect. It now waits until one of the two has been refused.

At midnight UTC a fourth test failed, and would have failed in every later run: it expected a key to be "revoked on
2026-". It now compares with the date on which the key was revoked.
