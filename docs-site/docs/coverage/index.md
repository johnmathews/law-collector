# Coverage, licences and attribution

law-collector collects from the official sources below. Each source's page names its
licence, the attribution text you must show with its data, and how law-collector learns
that the source withdrew a document. The pages are generated from each source's
configuration when the guides are built, so they match what the API serves in
`GET /v1/sources` and in every response's `provenance`.

--8<-- "generated/coverage-table.md"

"Collecting: not yet" marks a source that is built but not yet collecting every day.
`GET /v1/sources/<key>/status` says when a source last published.

Why attribution matters, and why law-collector's copy is never the authentic text:
[provenance](../provenance.md).
