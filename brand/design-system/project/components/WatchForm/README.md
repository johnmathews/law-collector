The watch form: a Card that creates a watch from a key, a webhook URL, an optional description, and three optional filters (jurisdiction, source and work type).

## Use

- **Title** "New watch" / "Nieuwe volgopdracht" in `type-title-2`, and one sentence of what a watch does: "We send every change that matches to your URL, signed, as it is published."
- **Key:** a select of the account's active keys, each as "Compliance dashboard (lawc_k3v9qz2m8h1t)". With one key, it is preselected. With none, the form is replaced by an EmptyState that leads to "Create a key".
- **Webhook URL:** a TextField in the mono family, `type="url"`. Hint: "An https address on the public internet." The API's checks are the rules: `https://` only, at most 2,048 characters, no user name or password, no `#fragment`, a public host.
- **Description:** optional, labelled "(optional)" / "(niet verplicht)" in `ink-secondary`, at most 200 characters.
- **What to follow:** a `<fieldset>` under a `line` rule, its legend in `type-title-3`, a hint that filters combine with AND, and three selects that start on "Any" / "Alle". They sit side by side where there is room and stack below 640px.
  - Jurisdiction: Netherlands, European Union.
  - Source: Dutch consolidated legislation (BWB), Dutch official publications, EU legislation (CELLAR).
  - Work type: in plain words with the source's own name in brackets, "Acts (wet)", because the API filters on that name.
- **Actions:** "Create watch" (primary) and "Cancel" (quiet). While it works: "Creating watch…".
- After a 201: back to the WatchList with a Notice (done): "Watch created. We send the next matching change to hooks.example.com." The verifying details (`endpoint_id`, `public_key`) show on the watch's own page, in mono, each with a Copy button.

## States

- **Field errors** from a `422 invalid-request` map onto fields by `errors[].loc` (`body.url` → Webhook URL), with the words from the web app's i18n strings, and an error Notice at the top lists them.
- **At the limit** (`409 watch-limit-reached`, 25 watches on a key): a Notice (error) at the top, "This key has 25 watches, the most it can have. Delete one you no longer need, or choose another key."
- **Watches switched off** (`503 webhooks-unavailable`): the form is not offered (WatchList, States).

## You provide

The account's active keys, the filter options in both languages, and the create handler that posts `key_prefix`, `url`, `description`, `jurisdiction`, `source` and `type` to `POST /app/api/watches`.
