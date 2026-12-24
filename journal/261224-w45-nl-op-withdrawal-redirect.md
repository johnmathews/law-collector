# W45: nl_op confirms a withdrawal on the repository's redirect to its root

> Purpose: record why nl_op confirmed no withdrawal on the live repository, what the repository answers for a missing file, and the rule that replaces "404 or 410".

## 1. What happened

Catch-up run 32 (2026-12-24, W44) read the event files from 2026-12-21. They list 298 Staatscourant publications whose `xml` was last `Verwijderd`, 274 of them in the collection. It withdrew none. Each XML check got `204`, and the withdrawal check confirmed only `404` or `410`, so all 298 were skipped as `withdrawal_check_failed`. That fails safe: nothing live was withdrawn. But the API kept serving text the repository had removed.

## 2. What the survey found

A read-only survey on 2026-12-24 made 31 requests through the fetch layer, stored nothing, and read the production database with `select`s only:

- **The repository never answers `404` for a missing file.** A removed XML answers `301` to the host root, which answers `204`. An invented identifier answers exactly the same, and a live XML answers `200` directly. The event-file reader already read that redirect as "no such file" (`_absent`, recorded 2026-12-14). The withdrawal check did not, so as written it could never confirm an nl_op withdrawal on the live repository. Its tests used recorded `404`s.
- **What a removal looks like.** For 297 of the 298, the event files remove `xml`, `html` and `odt`, remove the metadata and add it again seconds later, and leave the `pdf`. All of this happens in the nightly batch. No later event restores any of them. SRU still lists each publication, with only `metadata`, `metadataowms` and `pdf`.
- **What they are.** The 274 collected were published from 2026-08-28 to 2026-12-21. By rubriek: overige overheidsinformatie 156, deurwaardersexploot of betekening Belastingdienst 73, insolvency 17, guardianship 15, court summonses 8, the healthcare professionals register 3, divorce 2. Most are notices about private persons. This entry and the docs give categories and counts only.

## 3. What was decided

The coordinator accepted the survey's proposal (2026-12-24):

- `_confirmed_withdrawal` confirms when `_absent` does: a `404` or `410` from the repository's host, or a redirect to that host's root that answers an empty `204`.
- These stay `withdrawal_check_failed`: a redirect to any other page, a `5xx`, a `429`, a `403`, a timeout or a network error.
- `200` and `304` stay `withdrawal_unconfirmed`.
- No SRU corroboration, so the check still works while SRU is down, as it was on the morning of 2026-12-24.

Why this is safe:

- A live publication's XML answers `200` directly.
- Only a publication whose last `xml` event is `Verwijderd` is asked.
- If the repository ever redirected everything to its root, the hold rule (5%, about 4,400 works) would hold the run. The 274 are 0.3%.

The withdrawal's note says which answer confirmed it ("its XML redirects to the repository root, which answers 204").

## 4. What changed

- `src/lawc/collectors/nl_op/collector.py`: the rule above. A self-review before the gate found that `_absent` checked only the final path, so a redirect to the root of SRU's host, which also has a fetch policy, would have counted. It now also requires the host that was asked; a test was seen red first. An independent review then found two more cases, each confirmed and given a test seen red first:
  - the redirect branch ignored what the root answered, so a root that answered `5xx`, `403`, a `200` page or nothing at all would have confirmed a withdrawal. Only the root's empty `204` counts now;
  - a `404` reached through a redirect to SRU's host also confirmed one. Now only the repository's own host speaks for its files.
  Both apply to the event-file reader too: a missing day whose root fails now breaks the route instead of reading as "no events". A `200` reached through a redirect no longer counts as "still served" (`withdrawal_unconfirmed`); it is `withdrawal_check_failed`.
- Tests, the new ones seen red before the change:
  - `test_op_withdrawal_confirmed.py`: a redirect to the root that answers `204` withdraws, with its note; a redirect to another page or host, a root that answers `503`, `403`, `200` or refuses the connection, and a `404` on another host do not. `test_op_discover.py`: a missing event file whose root answers `503` breaks the route.
  - `test_op_withdrawal_tombstone.py` runs end to end with the XML answering `404` or redirecting to the root: one tombstone and one `withdrawn` event either way.
  - The mock repository (`conftest.py`) can redirect a publication's XML.
- `docs/sources/nl-op.md`: §3 (the rule, the missing-file quirk, the counter), §4.1 and §8.

## 5. Next

After the release, one hand run applies the 298: `lawc run nl_op --since 2026-12-21T00:00:00+01:00`, route `events`. It falls under the owner's catch-up decision of 2026-12-24. Expected: about 274 withdrawals, publishable under the 5% rule. Event files reach back 31 days, so it must run before about 2027-01-20. The daily runs confirm each night's removals from then on.
