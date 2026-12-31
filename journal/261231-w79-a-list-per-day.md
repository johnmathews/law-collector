# 2026-12-31: the look-back asks for a list per day (W79)

**Why.** The EU's search leaves works out of a list for a time. On 30 December the lists per day named 198
works changed from 22 to 24 December, and the one list over 14 days 107 of them. That list also had 2
that the lists per day lacked.

**Decisions**

- **Both are asked:** a list for each day and one for all of them. 16 requests in place of 1, under half
  a minute at the EU's pace.
- **A list that fails loses only itself.** The works of the others are read, and the run's row names it.
- **Three failures in a row end the asking,** since each took three tries. A refusal still ends the run.
- **A download that failed on an earlier day is still tried again** when a list failed.

The limits of the look-back stay: 1,000 documents and 90 minutes. A work that every list lacks for 14 days
is still found only by `lawc compare`.
