The dialog: a modal `panel` that asks one question before something that can't be undone (revoking a key, deleting a watch), says exactly what changes and what stays, and repeats the question's verb on its danger button.

## Use

- **Title** in `type-title-2`, a question with its verb and the thing's name: "Revoke Compliance dashboard?", "Volgopdracht Huurrecht verwijderen?".
- **Body** in `type-body-large` `ink-secondary`: what stops, what stays, and whether it can be undone. "Code that uses this key stops working at once, and its 2 watches stop too. You can't undo this. Your other keys keep working."
- **Buttons:** Cancel (quiet) first in the reading order, then the danger button with the title's verb and object: "Revoke key", "Delete watch". Right-aligned on desktop. Below 640px they stack full width, the danger button on top.
- `panel`, `radius-lg`, `shadow-pop`, at most 480px wide, `space-6` padding (`space-5` on a phone), over a scrim of the dark canvas at 45%.
- Use a dialog only to confirm. Forms (a new key, a new watch) open in the page, not in a dialog.

## States

- Opens with focus on Cancel, so Enter never revokes by accident. Focus stays inside until it closes. Escape and Cancel close it and return focus to the button that opened it.
- **Working:** the danger button keeps full colour and reads "Revoking…" with `aria-busy="true"`. Cancel is `aria-disabled` meanwhile.
- **Failed:** the dialog stays open with a Notice (error) under the body: "We couldn't revoke the key. Try again in a minute."

## You provide

The title, body and both labels in both languages, and the confirm handler. Build it on Reka UI's `AlertDialog` (`role="alertdialog"`, `aria-modal`, focus trap and return).
