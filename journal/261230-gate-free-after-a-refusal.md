# The agent gate stayed busy after a refusal

CI on `main` failed once at b4a033b: `test_no_container_is_left_when_the_worker_or_the_gate_is_killed` got
"another session is running" from a gate that had nothing running.

**Cause (confirmed).** The gate sent its refusal first and freed its one place only when the refused caller had hung
up, or after 10 seconds. The test asks again right after a refusal, so it could come too early. A new test keeps the
refused caller connected: the old gate then refuses the next request every time.

**On the server.** The same could happen to a repair that starts right after a refused one. It would cost no money and
no attempt, but the incident would say `unhealed` and alert the owner without a session. The worker hangs up at once
and runs one repair at a time, so the gap was very short.

**Fix.** The gate frees its place before it sends the refusal. By then the containers are removed, the money is counted
and the files are gone; the new test checks that too.
