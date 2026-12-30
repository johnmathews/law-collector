# A stopping worker left its count's connection open

CI on `main` failed after #120: two tests of `test_worker.py` met a database connection that was thrown away
while open. The pull request itself was green.

**Cause (confirmed).** The worker counts the documents of every source as soon as it starts (W67, #116). A stop
cancelled the count and did not wait for it to close. After each stop in
`test_a_worker_that_starts_shows_the_closed_portals` the tasks and connections left were listed: 50 of 50 stops
left a count with its connection open, before #120 and with it, and none without the count. The test failed only
when Python cleaned up the connection while a test ran.

**Fix.** A reading that a stop cuts off gets one second to close its connection. A limit, because on a silent
connection a cancel ends nothing, and Docker kills the worker 60 seconds after a stop.
