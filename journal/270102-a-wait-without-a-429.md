# A portal that says "come back later" keeps its rate

The owner decided on 2 January 2027: a server error with a `Retry-After` (a 502, 503 or 504) is only waited for. A 429 still
makes the rate 20% lower.

1. **Why:** in the first copy of the FCA Handbook, the FCA's server was slow by itself. It answered 502 and 504 with a wait of up
   to two minutes. Three of those took the rate from 60 to 30 a minute, and it stayed there for the rest of the night.
2. **What changed:** such an answer pauses every process as before. It lowers no rate, ends no trial of a higher rate, and is
   none of the three server errors that halve a rate.
3. **What stayed:** a refusal closes the portal. Server errors without a wait still halve the rate. A portal that answers only
   errors is still given up, and long waits still use up a run's three hours.
4. **In the record:** the pause is in `fetch_host_event`, the answer in `fetch_issue`, and both count in `fetch_slot`, where the
   answer is now a pause and no longer a server error too.
5. **A wait of 0 seconds** asks for nothing, so it counts as a server error without a wait.
