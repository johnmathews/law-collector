# Constanto API guides

Constanto collects Dutch and EU law from the official sources, once a day for each
source it has enabled, and serves it through an API: every version of a law, what changed article by article, and where
each text came from. These guides explain the concepts you need to use it well. The
API reference, at `/docs` on the API's host and last in the menu, lists every
endpoint, parameter and response.

Constanto is in an invite-only beta.

## 1. The guides

| Guide | Read it to learn |
| --- | --- |
| [Getting started](getting-started.md) | your first requests, from finding a law to reading it as of a date |
| [Keys and quotas](authentication.md) | how to send your key, the daily quota, the rate-limit headers and the error format |
| [Versions and `as_of`](versions.md) | how a law's versions work, the four kinds of date, and what "today" means |
| [Changes and cursors](changes.md) | how to follow the change feed without missing or repeating an event |
| [Webhooks](webhooks.md) | how to get changes pushed to you, and how to verify each delivery's signature |
| [Provenance](provenance.md) | which official source a text came from, and how to trace it to the original file |
| [Coverage](coverage/index.md) | what is in the collection and how it grows, and each source's licence and attribution text |

## 2. What is covered

| Jurisdiction | Sources |
| --- | --- |
| Netherlands (`NL`) | consolidated legislation (Basiswettenbestand), and the national gazettes and parliamentary papers |
| European Union (`EU`) | legislation, consolidated texts and the Official Journal |

The [coverage pages](coverage/index.md) list the sources Constanto has today, and
`GET /v1/sources/<key>/status` says when each last published.
