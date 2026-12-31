# 2026-12-31: a web page in place of a document is recognised (W80)

**Why.** An EU page's title and dates come from the EU's metadata, so they say nothing about the file.

**Decisions**

- **A page must have a mark of an EU document:** the OJ header, the comment of the EU's converter, a
  consolidation's reference line (in the text or as the title) or an ELI container. The table is in
  [eu-cellar.md §5](../docs/sources/eu-cellar.md#5-from-a-formex-or-xhtml-file-to-a-document).
- **Checked on every stored page first.** All 5,329 have a mark, so the rule refuses none of them.
- **Classes alone are not enough.** 572 pages have only a text editor's classes (`Normal`), and eight
  pages of one decision (32004D0003(02)) have no class at all.
- **Common classes and a bare act number are no marks.** A web page can have both.
- **A page without a mark is a failed document**, not a refusal by the portal. It can be a new format
  of the EU, which somebody must look at.
- **The search for a mark is linear.** Elements inside one another were read once for each level: 60,000 of
  them took 19 seconds.

**In the fetch layer, for every source** ([fetch-layer.md §4.2](../docs/fetch-layer.md#42-a-web-page-in-place-of-a-document))

- **401 and 402 are refusals, as a 403 is.** They were passing errors, so a run asked for hundreds of
  documents behind a login.
- **A login page with status 200 closes the portal too.** A password field is a clear sign, and no stored
  page has one. After a mistake a person looks at the page and opens the portal by hand.
- **Any other web page is a passing error.** A notice of maintenance goes away by itself. A page that asks
  for payment does not, so the run's reason names the page and an alert comes from the first run on.
- **XHTML with a form or an input field is a web page here already,** before a reader sees it. No stored
  XHTML page has either.
- **The page's title stays in the run's own reason.** It is a stranger's text: one line, at most 80
  characters, never in a label or an alert.
- **An address that the repair agent chose** ends only its own session on a 401, a 402 or a login page, as a 403
  did. A real bot check still closes the portal for everyone.
- **The repair agent's pull request no longer quotes the verdict's reason.** It is public, and a reason can now
  hold a page's title. It names the failed checks and the runs.

**After the review**

- **A web page has a failure stage of its own** (`web_page`), whoever recognised it: the fetch layer, or the
  EU's reader. The reader's pages counted as drift before, so a notice of maintenance would have opened an
  incident and started a paid session with nothing to repair.
- **What this costs:** a wholly new format of the EU sends an alert and starts no session by itself. None of the
  5,329 stored pages is such a page.
- **A 404 for one format is no loss when the document comes in another,** or when a web page comes after it.
  The rule for passing failures no longer counts it.
- **The run counts, words do not.** The gauge and the reason read a number in the run's row, so more than 50
  failures hide nothing, and a title that holds our own words raises nothing.
- **XHTML in answer to a request for another format is a web page,** and so is HTML after an XML declaration or
  a comment, or in UTF-16. XML that is sent as `text/html` is none.
- **A form in a comment is no form, but what may not be a comment stays visible.** A `<!--` in a script, a
  title or a tag, or one that never ends, could else hide a real login page and leave the portal open.

**After the second review**

- **A page beside a crash hides nothing.** A failed run was passing when one document had ended in a page, so a
  list with a new layout would have been tried again day after day without an incident.
- **A tag is read as a browser reads it.** A `>` in a quoted value hid a password field, and `data-type="password"`
  closed a portal without cause. One walk over the tags took the place of two searches: pieces of a tag in a
  script, common on login pages, hid the field after them. Compared with html5lib on 150,000 random pages, 20 of
  17,467 fields that a browser shows were missed, all after a stray `</`.
- **XML sent as `text/html` is known by its root,** not by its declaration: 16 of nl_op's files have none.
- **`lawc reparse` reads a stored file again that a reader took for a web page.** After the reader learns a new
  format, nothing is downloaded twice.
- **Of a document only the last answer counts,** so a 404 for one format and a 503 for the other is a passing
  failure. A 406 is none: when every document got a 404 and then a 406, no incident opened. It counts with the
  404s now, also when both formats got a 406, which never opened one before.
