The notice: a block of one or two sentences with an icon and a short heading, in three kinds (info, error and done), told apart by icon and words as well as by their edge.

## Use

- **Info:** `tile` fill, the info icon, `ink` text. A fact the reader should know before acting: the quota's reset time, that watches are switched off on this server.
- **Error:** `panel` fill with a 2px `error-ink` edge all round, the error icon and heading in `error-ink`, the body in `ink`. A form's error summary (each error a link to its field) or a failed action ("We couldn't revoke the key. Try again in a minute."). Gets `role="alert"` and focus when it appears.
- **Done:** `tile` fill, the check icon, `ink` text. What changed and what happens next: "Watch created. We send the next matching change to hooks.example.com." There is no green: success is quiet, and green would be a second meaning colour beside the marker.
- The heading is the point in under eight words. The body is one or two sentences: what happened, then what to do or what happens next.
- `radius-md`, `space-4` padding. Never a coloured stripe on one side.

## States

- Info and done: `role="status"`, so a screen reader announces them without moving focus. Error: `role="alert"`.
- A notice stays until the reader leaves the page or the condition passes. Nothing important lives only in a toast.

## You provide

The kind, the heading and body in both languages, and for an error summary the list of field errors with their field ids.
