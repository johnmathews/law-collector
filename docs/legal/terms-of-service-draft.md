# Terms of service (draft for legal review)

**Status:** draft for legal review, not in force. **Last updated:** 2026-12-15. **Last verified:** 2026-12-24 (re-read against W43's diff, which changes nl_op's `schema_versions` and adds `refused_schema_versions` only; licence tables unchanged; [the sources' licence tables](../../src/lawc/collectors/nl_bwb/source.toml)), the legal wording unreviewed. **Covers:** `src/lawc/collectors/*/source.toml`. **Supersedes:** none.

> Purpose
>
> A first draft of the terms a client accepts to use the law-collector API. It exists so
> a lawyer has something concrete to review before the public launch (plan W16). It is
> **not in force**, and no client has accepted it. Every point a lawyer must decide is
> marked **[Q*n*]** and listed in section 14.

## 1. Who and what

- **The operator** runs law-collector (working name). **[Q1]** names the legal entity.
- **You** are the organisation that holds an API key.
- **The service** is the law-collector API: copies of laws and official publications
  that law-collector collects from official public sources, with their versions,
  changes, metadata and provenance, and change notifications by webhook.

## 2. Not an official source

law-collector is not an official publisher of law, and its copy of a text is never the
authentic version.

- The authentic version is the one in the official publication: for the Netherlands the
  Staatsblad, Staatscourant and Tractatenblad, and for the EU the Official Journal of the
  European Union. Each response's `provenance.authentic_url` links to it where one
  exists.
- Consolidated texts (the Dutch Basiswettenbestand, EU consolidated legislation) are
  published by their sources for information only. They have no legal force.
- law-collector's copy can lag the source, can contain errors made while converting it,
  and can miss amendments the source has not yet applied (`unapplied_effects`).
- Before you rely on a text for a legal decision, check it against the authentic
  version.

## 3. No warranty

The service and its data are provided "as is" and "as available". The operator gives no
warranty, express or implied, that the data is accurate, complete, current or fit for a
particular purpose, or that the service is uninterrupted or free of errors. Nothing in
the service is legal advice. **[Q2]** confirms that this exclusion holds under the
governing law and for which kinds of client.

## 4. Limitation of liability

- The operator's total liability to you, for all claims arising from the service in any
  twelve months, is limited to **[Q3: the cap]**.
- The operator is not liable for indirect or consequential loss, including lost profit,
  lost data, or loss caused by relying on a text that differs from the authentic
  version.
- These limits do not apply where the governing law forbids limiting liability. **[Q4]**
  lists those cases (for example intent or gross negligence).

## 5. Attribution and the sources' licences

Each source publishes its data under a licence. You must meet that licence's terms
whenever you show, store or pass on data from the service.

- **Show the attribution.** Each response gives the text to show in
  `provenance.attribution`, and the licence in `provenance.licence`. Show that text
  wherever you show the data, to your own users included.
- **Say it is not official.** When you pass a text on, say that it is a copy and that
  the authentic version is the official publication (section 2).
- **Do not imply endorsement** by a source's owner, such as the Dutch government or the
  Publications Office of the European Union.
- **Honour withdrawals.** A source can withdraw a text, where it signals withdrawals, and
  the operator can take one down. The change feed and webhooks then send a `withdrawn` event. Delete or stop
  showing your copy within **[Q5: a period]** of that event.

The licences and attribution texts of the M1 sources (each built; none collects for
clients until it is enabled, and each source's coverage page in the guides says which
are):

| Source | Licence | Attribution to show |
| --- | --- | --- |
| `nl_bwb`, Dutch consolidated legislation | CC0 1.0 Universal (legislation carries no copyright: Auteurswet article 11) | Bron: Basiswettenbestand, wetten.overheid.nl |
| `nl_op`, Dutch national gazettes and parliamentary papers | CC0 1.0 Universal (official publications carry no copyright: Auteurswet article 11) | Bron: officielebekendmakingen.nl |
| `eu_cellar`, EU legislation and the Official Journal | Commission Decision 2011/833/EU on the reuse of Commission documents | © European Union, https://eur-lex.europa.eu (source: Publications Office of the European Union, CELLAR) |

The coverage pages of the API guides and `GET /v1/sources` list the current values. They
are read from each source's configuration, so they win over this table. **[Q6]** covers
the open licence points (section 14).

## 6. API keys

- The operator issues keys during the invite-only beta. A key belongs to you and is
  shown to you once.
- Keep your key secret. Send it only in the `Authorization` header to the service. If
  it leaks, tell the operator at once, and the operator will revoke it and issue
  another.
- You are responsible for requests made with your key.
- The operator may revoke a key that breaks these terms, or that appears to have leaked.

## 7. Quotas

- Each key has a daily quota of requests, counted per UTC day. The response headers and
  `GET /v1/usage` show it. Requests over the quota are refused with a 429 and are not
  counted.
- Do not use several keys, or several accounts, to get past a quota.
- The operator may change a quota with **[Q7: notice period]** notice.

## 8. Acceptable use

You must not:

- try to get around authentication, quotas or the webhook address checks, or probe the
  service for weaknesses without the operator's written permission
- send traffic meant to slow or stop the service
- present data from the service as an official or authentic publication
- point a webhook at an address you do not control
- use the service for anything unlawful

## 9. Personal data

Official publications can name people, such as appointments and decisions in the
Staatscourant. You are responsible for your own processing of such data. The operator
processes the name or email address of each key's holder, and request logs, to run the
service. **[Q8]** decides whether a privacy notice or a data processing agreement is
needed.

## 10. Availability and changes

- The service is in beta. There is no service level and no guaranteed uptime.
- The `/v1` interface changes only in ways that keep existing clients working. A change
  that breaks clients comes as a new version (`/v2`), with **[Q7]** notice before `/v1`
  is withdrawn.
- The operator may change these terms with **[Q7]** notice. Using the service after a
  change takes effect means you accept it.

## 11. Fees

The beta is free. **[Q9]** sets the fees, billing and payment terms before paid use
starts.

## 12. Suspension and ending

- The operator may suspend or end your access if you break these terms, at once where
  the breach harms the service or another client.
- You may stop using the service at any time.
- After access ends, sections 2 to 5, 9 and 13 continue to apply to data you already
  hold.

## 13. Governing law

**[Q10]** sets the governing law and the courts that decide disputes.

## 14. Open questions for the lawyer

1. **Q1.** The operator's legal entity, address and contact for notices.
2. **Q2.** Whether the no-warranty clause holds as written, for business clients and
   for any consumer who gets a key.
3. **Q3.** The liability cap: a fixed amount, the fees paid in the last twelve months,
   or another basis. During the free beta the fees are zero.
4. **Q4.** Which exclusions of liability the governing law forbids.
5. **Q5.** How quickly a client must act on a `withdrawn` event.
6. **Q6.** The EU source's terms. Whether the Publications Office's reuse terms allow
   reselling CELLAR content commercially is unconfirmed (discovery finding F11, plan
   W19), and so are EUR-Lex's exceptions to Decision 2011/833/EU. The Dutch sources'
   operator, Logius, has not yet confirmed that daily commercial harvesting is
   acceptable (plan W19). The answers may change section 5.
7. **Q7.** The notice periods for quota changes, a new API version, and changes to
   these terms.
8. **Q8.** The privacy notice, and whether clients need a data processing agreement.
9. **Q9.** Fees, invoicing, taxes and payment terms.
10. **Q10.** Governing law and jurisdiction.
