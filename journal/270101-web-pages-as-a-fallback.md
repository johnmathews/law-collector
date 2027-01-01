# Web pages as a fallback

The owner changed the rule of ADR-0005 while the UK portals were planned: web pages may be read when an
official interface is missing or inconsistent. [ADR-0022](../docs/adr/0022-web-pages-as-a-fallback.md) holds
the decision and its limits.

- Only the rule changed. No code for a page route exists, and no source reads web pages. The checks that the
  first page route needs are [issue #154](https://github.com/johnmathews/law-collector/issues/154).
- The repair agent is still forbidden to add a route that reads web pages.
- The public page still says that nothing is copied from web pages. Another piece of work changes it.
