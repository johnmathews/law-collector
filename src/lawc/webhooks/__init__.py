"""Watches and signed webhooks (W15): docs/webhooks.md.

- `lawc.webhooks.watches`: a key's watches in the database (the routes are
  `lawc.api.routes.watches`).
- `lawc.webhooks.dispatch`: published change events become deliveries, by cursor.
- `lawc.webhooks.delivery`: one signed attempt, retries with jitter, disabling.
- `lawc.webhooks.signing`: Standard Webhooks `v2a` (ed25519) signatures and keys.
- `lawc.webhooks.targets`: the guard that keeps requests on the public internet.
- `lawc.webhooks.jobs`: the procrastinate tasks; `lawc.runs.jobs.create_app` registers them.
- `python -m lawc.webhooks keygen`: a new signing key pair.
"""
