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
