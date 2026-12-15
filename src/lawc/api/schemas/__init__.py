"""Response models of the law endpoints (docs/api.md §7), shared by their routes.

- `common`: the objects every endpoint uses (a work, a version, an unapplied effect),
  the opaque cursor, and the `invalid-request` problem for a bad parameter.
- `works`, `diff`, `changes`, `publications`, `search`: each endpoint's own documents.

`changes.ChangeEvent` is the change feed's event; webhook payloads (W15) reuse it, so a
client parses one shape wherever an event reaches it.
"""
