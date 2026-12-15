The watch list: one row per watch in a list Card, saying what the watch follows, the URL it sends signed change events to, the key it belongs to, its state, and a Delete action.

## Use

- **Description** in `type-title-3`: the subscriber's own words ("Rent law"). A watch without one shows its URL's host as the name.
- **URL** in `type-code` `ink-secondary`, wrapping anywhere so a long URL never scrolls the page.
- **Filters** in plain words in `type-caption`: jurisdiction, work type and how many laws, joined with " · ": "Netherlands · acts (wet) · 2 laws". No filter reads "every type" / "alle soorten". The source's own work-type name stays in brackets, because that is what the API filters on.
- **Key** the watch belongs to, by prefix in mono: "Key `lawc_k3v9qz2m8h1t`".
- **State**, in words first:
  - Active: a `control-border` pill "Active", then "Last change sent 14 December 2026" (or "Nothing sent yet").
  - Paused: a pill "Paused", then why and when: "The last requests to this URL failed. We try again at 16:40 CET." Times show in the reader's time zone, with the zone's name.
  - Stopped (disabled): the error icon and "Stopped on 9 December 2026" in `error-ink` 600, then the reason and the way out in `ink-secondary`: "This URL failed every request for three days. Create a new watch to start again." For a 410 answer: "This URL answered 410 Gone, which asks us to stop."
- **Delete** is a compact quiet button with the watch's name in its accessible name. It opens the Dialog.
- Rows divide with `line`. Below about 600px the state wraps under the description and the button under that.

## States

Empty: an EmptyState in place of the list. Loading: "Loading your watches…". Watches unavailable on this server (`503 webhooks-unavailable`): a Notice (info) in place of the list, "Watches are switched off on this server. The change feed still works.", and no Create button.

## You provide

Each watch's `description`, `url`, `jurisdiction`, `source`, `type`, `work_ids`, `key_prefix`, `status`, `paused_until`, `disabled_at`, `disabled_reason` and `last_delivered_at` from `GET /app/api/watches`, and the delete handler.
