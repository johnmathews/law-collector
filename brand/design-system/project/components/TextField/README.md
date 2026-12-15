The text field: a visible label, an optional one-sentence hint, the input, and, when something is wrong, an error in `error-ink` with an icon and words that say what to enter.

## Use

- **Label** above the input in `type-label`, a noun phrase with no colon and no "Please": "Key name", "Webhook URL", "E-mailadres".
- **Hint** under the label in `type-caption` `ink-secondary`, one sentence that says what the value does or what format it takes: "We send each change to this address as a signed POST." Linked with `aria-describedby`.
- **Input:** 44px tall, 16px text on every screen (iOS zooms into anything smaller), `panel` fill, 1px `control-border`, `radius-md`. A placeholder shows an example or a format (`https://hooks.example.com/law`), never the label.
- Values a machine reads (URLs, key prefixes) are set in the mono family (`type-code` at 15px inside the input).
- A select (the WatchForm's filters) is the same box with a chevron at the right, and the same label, hint and error rules.

## States

- **Focus:** the 2px `focus` ring at a 2px offset around the input. The border does not change colour.
- **Error:** the message sits between the label (and hint) and the input, so a screen reader hears it before the value. It starts with the error icon, keeps `error-ink` at 14px 600, and carries a hidden "Error: " / "Fout: " prefix. The input takes a 2px `error-ink` border and `aria-invalid="true"`. The message says what to enter, not what went wrong in the abstract: "Enter an email address, like name@example.com.", never "Invalid email".
- **Errors from the API** map onto fields by the problem's `errors` member (`body.url` → Webhook URL). The words come from the web app's own i18n strings for that rule, in the reader's language. The API's English `detail` is the fallback only.
- A form with errors also shows a Notice (error) at its top that lists them as links to the fields, and moves focus to it.

## You provide

The label, the hint and every error message in English and Dutch, the input's `id`, `name`, `type` and `autocomplete`, and the error state.
