"""Accounts (W17): passwords, sign-in and its throttling, web sessions, and the demo account.

- `passwords`: argon2id hashing and the rules for a new password.
- `service`: create an account, set its password, disable it, list them, and
  `authenticate` a sign-in attempt.
- `sessions`: start, find and end a web session; its CSRF token.
- `demo`: the local demo account, seeded by `lawc accounts demo` only.

The routes are `lawc.api.routes.account`, under `/app/api`; docs/web-app.md explains the
design.
"""
