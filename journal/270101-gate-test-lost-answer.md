# The gate test that took no answer for a yes

`test_no_container_is_left_when_the_worker_or_the_gate_is_killed` failed now and then in CI with "another
session is running" (30 December on `main`, 1 January on #170). The fault was in the test. Nothing in `src/`
changed.

**Cause (confirmed).** The test asks the gate whether it is free by sending a request and a bad file at once. A
busy gate refuses on the request alone and hangs up. When the file goes out after that, sending fails, and
asyncio drops the connection without reading the refusal that had already come. The test's client then
returned an empty answer, and the loop took that for "free".

**How it was shown.** Two things have to meet: the lost answer, and a gate that is still cleaning up. With the
file sent 50 ms late and the gate's last step 1 s slower, the old test fails with the error and the log lines of
CI. With only one of the two it passes. By itself it never lost an answer on the Mac (0 of 4,000).

**Fix.** The client sends the rest once the gate has accepted the request, as the worker does. An answer that is
missing now fails the test there, and no longer counts as "free". With both delays the new test passes.

The worker was never at risk: it waits for "accepted" before it sends its files. #129 mended another cause of the
same message, in the gate itself.
