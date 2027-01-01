# 2027-01-01: public text sells what we deliver

**Why:** the landing page's footer said "Our copy of a text is never the authentic version"
and linked to a provenance guide that opened with "Not an official source". The owner found
it far too negative: we sell reliable access to official documents and their history, and
nobody mistakes Constanto for the government's portal.

**Where it came from:** an early evaluation finding (F17) asked every response to say it was
not an official source, and the voice had the rule "A stated limit earns more trust than a
promise". Each page then repeated the disclaimer. No source's licence asks for it: they ask
for attribution.

**Decisions**

- Public pages, the guides and the API descriptions say where a text comes from and how to
  trace it. The owner reviewed the wording and made it shorter: the footer says only that
  every text comes from an official source, and the provenance guide no longer says that a
  text or an update can in exceptional cases be wrong or late.
- Facts that code depends on stay, worded neutrally: `authoritative`, `authentic_url`,
  `integrity`, `missing_versions`. No field changed.
- The guides no longer ask customers to tell their users that a text is a copy.
- The rule is in the voice ("Limits and disclaimers") and in `CLAUDE.md`, and
  `tests/api/test_product_voice.py` fails when a disclaimer comes back.
- The terms of service draft keeps its legal exclusions, because they belong there. The owner
  decided the same evening that it no longer asks customers to say that a text is a copy
  (§5). Showing the attribution stays, as the sources' licences ask.

**Addresses:** the guides moved from `/guides/provenance.html` to `/guides/provenance/`, and
the old addresses redirect for good (301). This also repaired the web app's link to the
webhooks guide, `/guides/webhooks/`, which was a 404. The redirects name no scheme, because
behind the TLS proxy the app saw `http` and sent readers there first.
