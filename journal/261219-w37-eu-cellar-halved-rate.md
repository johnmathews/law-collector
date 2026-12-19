# W37: eu_cellar halves its request rate after the WAF block

> Purpose: record the WAF block of 2026-12-19, the owner's decisions and the policy change.

## 1. What happened

On 2026-12-19, eu_cellar's run 10 met an AWS WAF challenge from `publications.europa.eu` after 36 fetches:

- run 7 had made 73,538 document fetches over about 41 hours, and had ended 54 minutes earlier. Each fetch is two paced HTTP requests (the content-negotiation 303, then the file; read from the fetcher, not counted), so about 147,000 HTTP requests at the cap of one a second;
- the fetch layer then stopped asking the host (3,067 requests blocked);
- the run failed `blocked` and published nothing;
- the cause is unknown.

## 2. Decision

The owner decided:

- every eu_cellar run halves its rate: 0.5 requests a second, burst 1, one request at a time;
- no eu_cellar request of any kind before Monday 2026-12-21 10:45 CET;
- then one small Official Journal run, one day and about 200 requests, at the new rate;
- if that run is blocked too, no EU requests until the Publications Office answers a letter the owner sends.

## 3. Change

- `source.toml`, `[hosts."publications.europa.eu"]`: `rate_per_second` 1 to 0.5, `burst` 2 to 1, `max_concurrency` 2 to 1, with a comment.
- `tests/collectors/eu_cellar/test_cellar_hosts.py`: a test loads the real `source.toml` and pins the three values. It failed before the edit and passes after.
- `docs/sources/eu-cellar.md`: new section 2.1 with the account and decisions; the volume estimate notes it was measured at the old rate.

## 4. Verification

- `uv run lawc replay eu_cellar`: 10 of 10, unchanged.
- `uv run pytest tests/collectors`: green.
- `make lint` and `make docs-check`: green.
- No request went to any EU or Dutch portal.

## 5. Next

- Nothing runs against eu_cellar before 2026-12-21 10:45 CET.
- The owner sends the letter to the Publications Office.
- The small OJ run follows the wait. Its result decides whether EU requests resume.
- The rerun for run 7's 415 parse failures (W36) waits until that small run passes.
