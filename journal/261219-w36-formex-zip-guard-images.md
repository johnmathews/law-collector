# W36: the Formex ZIP guard checks only the members the parser reads

> Purpose: record why an image no longer refuses an EU act, what still bounds an archive,
> and the evidence that led to the change.

## 1. The problem

On 2026-12-19, eu_cellar's Official Journal backfill (run 7) finished staging with 415 parse failures of 73,538 fetched (0.56%). All 50 failures the stats keep were the ZIP expansion guard:

- a `.fmx.tif` member, a TIFF image, expanded 101 to 202 times, over the bound of 100;
- so the whole act was refused.

The parser reads only the descriptor and the act's XML files. These acts were lost to an image the parser never opens.

The documentation said TIFF images deflate under 5 times. The largest archives seen until then bore that out. A mostly blank image over 1 MiB disproves it.

## 2. Decisions

- **The ratio applies to the members the parser reads.** These are the `.xml` members: the descriptor and the act's files. Every other member is skipped by the expansion check and is never decompressed.
- **The absolute bounds stay for every member:**
  - at most 2,000 members;
  - 64 MiB a member;
  - 256 MiB in all;
  - stored or deflated only.

  An image can no longer refuse an act by compressing well, but it still cannot make the archive large.
- **`FormexZip.read` refuses a member that is not XML.** Skipping the check is safe only while nothing inflates those members. The refusal makes that a rule the code enforces rather than a fact about today's callers, and a test pins it.

## 3. Tests

The tests are in `tests/collectors/eu_cellar/test_cellar_parse.py`:

- an image over the ratio now parses: red before the change;
- an image over the ratio still counts against the size bounds: red before the change, because the ratio refused it first;
- a non-XML member is never read: red before the change;
- an XML member over the ratio is still refused: the existing zip-bomb test, moved from a `.tif` member to an `.xml` member. It was seen red with the check switched off.

`lawc replay eu_cellar` is unchanged, 10 of 10.

## 4. Next

A later OJ run over run 7's dates retries the 415 acts. It may not recover all of them: only the 50 failures the stats keep were checked, and the other 365 could have failed for another reason. The run waits on the WAF block that stopped run 10 on 2026-12-19 (an AWS WAF challenge from `publications.europa.eu` 54 minutes after run 7 ended). The owner decided on 2026-12-19: no eu_cellar request before 2026-12-21 10:45 CET, a lower rate for `publications.europa.eu` first (W37), then one small OJ run. The rerun for the 415 comes only after that small run passes.
