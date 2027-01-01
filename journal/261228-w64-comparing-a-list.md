# 2026-12-28: comparing the EU's list with what is published (W64)

**Why:** the list of consolidated texts moves while a backfill of two days reads it. In four hours
five versions left it and one came in. Failed downloads are missing too, and nothing showed the
difference. `lawc compare` does
([eu_cellar §4.4](../docs/sources/eu-cellar.md#44-comparing-a-list-with-what-is-published-w64)).

**Choices:**

- **Per document, a work in one language.** Two acts of the running backfill miss only one language.
  A comparison of ids would have called them present.
- **A failed request ends the asking.** The fetch layer has then tried three times or met a bot
  check. The list comes first, so a failure there costs seconds. The rest is reported as `not read`.
- **Gone needs a whole list.** After a list that broke off, nothing is called gone.
- **`not listed` beside `gone`.** About 2,000 published works came through the feed or the OJ route
  and may never have been in the list. The reasons are worded to be true for both.
- **It holds the run lock.** Beside a run it would double the requests to the EU.
- **The counts allow no shortfall.** A backfill accepts 0.5%, which is 76 works of 15,220: too many
  for a command that looks for the few that are missing.

**Rejected:** marking a gone text as withdrawn. Leaving the list can also mean that the EU replaced a
file.

**Not known:** the query for the reasons has not been sent to the EU. If CELLAR refuses it, the
result says `reason not asked` and is incomplete.
