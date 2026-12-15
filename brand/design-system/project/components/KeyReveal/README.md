The key reveal: the whole new API key, shown this once in mono on a `tile` box with a Copy button, and a plain warning that the subscriber won't see it again.

## Use

- Shown in place of the create form (a Card, or the create Dialog's second step) right after `POST /app/api/keys` answers 201. It is the only place the secret ever appears.
- **Title** in `type-title-2`: "Copy your new key now". Then one sentence naming the key and how to send it (`Authorization: Bearer <your key>`).
- **The key** in an `<output>` in the mono family at 15px, `overflow-wrap: anywhere` so the 61 characters wrap at 375px instead of scrolling, `user-select: all` so one click selects all of it. `tile` fill, `radius-md`.
- **Copy key** (secondary) writes the key to the clipboard. On success a `role="status"` line appears under the box: "Copied to the clipboard." with a check, in `ink`. When the clipboard is refused, the line says "Select the key and copy it yourself." and the key is selected.
- **The warning** in `ink` at 600 with the info icon: "You won't see this key again. Keep it somewhere safe, like a password manager." Not in `error-ink`: nothing is wrong.
- **Back to your keys** (primary) closes the reveal and forgets the key: it is dropped from the component's state and never stored in the browser.

## States

Before copy, after copy, clipboard refused. The reveal has no timer: it stays until the subscriber leaves it.

## You provide

The `key` and `label` from the 201 response and the handler for "Back to your keys". Never log the key, never put it in a URL, never keep it after the reveal closes.
