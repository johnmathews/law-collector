# The EU portal at one request every 1.5 seconds (W55)

2026-12-28. The owner decided: "we should try 1 request every 1.5 seconds". Since the WAF block
of 2026-12-19 it was one every 2 seconds.

## Why

The rate alone sets the pace of an EU backfill. In the consolidated backfill that was
running, the median document took 4.00 seconds: two requests, 2 seconds apart. Parsing and
storing add almost nothing. At 1.5 seconds a document should take about 3.1.

## Decisions

- **The crawl delay holds the gap, not the rate.** 1/1.5 has no exact decimal, and 0.67 a
  second is a gap of 1.49 seconds. The rate stays as a backstop at 0.67: if the delay were
  ever removed, the gap would still be about 1.5 seconds, not the default of 1.
- **The durations in the docs are estimates** until a run at this rate is measured.
- **The rule for a block stays:** stop, no retry, ask the owner. The cause of the block of
  2026-12-19 is not known, and it came after about 147,000 requests at one a second.

## What follows

The running backfill keeps its old rate until this is live. Then it is stopped and started
again with `--reuse-run`, so its stored files are not downloaded twice.
