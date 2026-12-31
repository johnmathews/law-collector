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
