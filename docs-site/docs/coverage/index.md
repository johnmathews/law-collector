# Coverage

--8<-- "generated/coverage-totals.md"

Constanto collects every source once a day, keeps every version, and gives all of them the
same fields. This page shows what is in the collection, how it grew, and how each number is
counted.

## 1. What you can read

--8<-- "generated/coverage-holdings.md"

A document is a law, an act or a publication. A text is one version of a document in one
language. Documents that a publisher withdrew are not counted.

## 2. How the collection grows

--8<-- "generated/coverage-chart.html"

--8<-- "generated/coverage-growth.md"

## 3. Sources, licences and attribution

Each source's page names its licence, the attribution text you must show with its data, and
how Constanto learns that the source withdrew a document. The pages are generated from each
source's configuration when the guides are built, so they match what the API serves in
`GET /v1/sources` and in every response's `provenance`.

--8<-- "generated/coverage-table.md"

"Collecting: not yet" marks a source that is built but not yet collecting every day.
`GET /v1/sources/<key>/status` says when a source last published.

How to trace a text to its source, and what to show your users:
[provenance](../provenance.md).
