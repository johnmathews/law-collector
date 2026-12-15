The key list: one row per API key in a list Card, with the key's name, its prefix in mono, when it was created, when it was last used, and a Revoke action.

## Use

- **Name** in `type-title-3`: the label the subscriber gave it. A key without a label shows its prefix as the name.
- **Prefix** under the name in `type-code` `ink-secondary`, as `lawc_k3v9qz2m8h1t_…`: the 12 lowercase letters and digits that identify the key, then an ellipsis where the secret would be. The secret is never shown again after KeyReveal.
- **Facts** in `type-caption` `ink-secondary`: "Created 2 December 2026", then "Used today", "Last used 9 December 2026" or "Never used". Last use is a UTC day, so it never shows a time.
- **Revoke** is a compact quiet button at the row's end, with an accessible name that includes the key's name ("Revoke key Staging"). It opens the Dialog; nothing is revoked from the row itself.
- **A revoked key** stays in the list, its name in `ink-secondary` at 500, with a `control-border` pill "Revoked 4 December 2026" where the button was.
- Rows divide with `line`, `space-4` by `space-5` padding (`space-4` all round below 640px). Below about 560px the facts wrap under the name, and the button wraps under them, aligned left.
- Order: active keys newest first, then revoked keys.
- Above the list, the page header holds "Create a key" (primary). At 10 active keys it is `aria-disabled`, with the reason beside it: "You have 10 keys, the most an account can have. Revoke one you no longer use to make room."

## States

Empty: no list, an EmptyState in its place. Loading: the card with "Loading your keys…" in `ink-secondary`, full colour.

## You provide

Each key's `prefix`, `label`, `created_at`, `last_used` and `revoked_at` from `GET /app/api/keys`, and the handler that opens the revoke Dialog. Format dates with the locale's long form ("2 December 2026", "2 december 2026").
