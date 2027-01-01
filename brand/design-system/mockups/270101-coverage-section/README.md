# A coverage section for the landing page and the guides

**Question:** which coverage section goes on `/`, under the headline, in place of the short "What we cover" list, and does its portals chart show the United Kingdom as planned? The rest of the page, the tokens and the type stay as they are.

**Status:** decided

**Link:** https://claude.ai/artifact/1dhogn8dSsKqSefhDkihbn

## Options

- **A. The climb.** Charts only: documents stacked by portal, with a numbered pin where each portal went live.
- **B. The bookshelf.** (Recommended.) One shelf per portal, one book per 1,000 documents, and a date to drag from 14 December to today.
- **C. Written like a law.** Five articles that change over time, with the changed words marked. It uses the marker and the law type for text that is not law, which the system forbids today.

All three have the portals chart, the document count, and the growth of metadata fields, checks, tests and updates. The coverage guide is the same for each.

## Where the figures come from

Counted on 1 January 2027 at about 15:25 CET. "Day" is an Amsterdam day.

| Figure | Source |
| --- | --- |
| Documents today and from 29 December, by source | Prometheus, `lawc_source_documents` |
| Documents before 29 December | the backfill tables in `docs/sources/nl-bwb.md` §4.2, `nl-op.md` §4.1 and `eu-cellar.md` §4.6, and the release commands in the server's log |
| Texts, 451,792 | Prometheus, `lawc_source_texts` |
| Kinds of document, 29 | the types with a document: 19, 7 and 3 |
| Portals and their dates | the day `enabled = true` reached main in each `source.toml` |
| Metadata fields, 10 to 51 | fields of `Work`, `Version`, `Provenance`, `Licence`, `Identifier`, `Provision`, `UnappliedEffect` and `MissingVersion` in the API, per day in git |
| Checks, 8 to 9 | the members of `Check` in `src/lawc/health/checks.py`, per day in git |
| Automated tests, 864 to 3,608 | test functions in `tests/` and `web/`, per day in git |
| Updates shipped, 10 to 108 | commits on main that merged a pull request, documentation included |

**To settle before the page is built:**

- The Dutch gazettes came in four parts "by 24 December". The mockup counts them all on 24 December. The true day of each part is in the database.
- Dutch documents added from 22 to 28 December are missing from the curve, a few hundred at most.
- The server should draw today's state, and the figures need one file that a script updates and a test checks.

## Decision

**1 January 2027, 16:45 CET, the owner:** option A, "The climb", with the United Kingdom shown as "planned" in the portals chart (`portals.html`, second picture). No date is given for it.

On the same day the owner cut two sentences that the mockups still show, in the wording of pull request #161: the footer is now "Every text comes from an official source.", and "Where each text came from" says "Every answer names its official source and its licence." The built page follows those, not the mockup.

**Later the same day,** after seeing it on the landing page, the owner gave it a page of its own, `/updates`. The landing page keeps its "What we cover" list and links there.

The same evening the owner approved the built page and its Dutch words.

## Rounds

- **1, 1 January 2027:** options A, B and C in English. Fixed before showing: odd numerals in the large figures, a shelf that wrapped, unnamed pins in A, and sentences that were untrue on earlier dates.
