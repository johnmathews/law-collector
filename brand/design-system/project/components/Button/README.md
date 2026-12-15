The button: an `ink`-filled primary for the one action that matters on a screen, a secondary with a `control-border` edge for the rest, a quiet button for low-stakes actions, a text link for navigation, and a danger button that appears only inside a confirm dialog.

## Use

- **Primary:** `ink` fill, `on-ink` text, `radius-md`, 44px tall, `type-label` at 15px. One per screen or dialog: "Create a key", "Create watch", "Sign in".
- **Secondary:** `panel` fill, 1px `control-border`, `ink` text. Every other action beside a primary: "Copy key", "Download as CSV".
- **Quiet:** no fill or edge, `ink` text. "Cancel" in a dialog, and row actions such as "Revoke" and "Delete" in the compact size (36px). A row action never goes red: the red is saved for the dialog that confirms it.
- **Link:** an `<a>` in `link`, underlined, for going somewhere: "See the whole article", "Read the guide to watches". A button changes something; a link goes somewhere. Never swap them.
- **Danger:** `error-ink` fill, `on-ink` text. Only as the confirm button of a Dialog that revokes or deletes, and its label repeats the dialog title's verb: "Revoke key", "Delete watch".
- Labels are a verb and its object, in sentence case: "Create a key", "Sleutel maken". Never "OK", "Submit", "Yes" or "Confirm".
- An icon sits left of the label at 18px, only where it helps scanning (Copy). An icon-only button carries an `aria-label` with the words a text button would show, plus context: "Copy key Compliance dashboard".

## States

- **Hover:** secondary and quiet take a `tile` fill. The primary's fill moves to `ink-secondary`, which still holds `on-ink` at 6.6:1 (light) and 7.7:1 (dark).
- **Focus:** the 2px `focus` ring at a 2px offset. The offset puts the ring on the surface around the button, so it shows around the ink-filled primary in both themes.
- **Working:** full colour, `aria-busy="true"`, and a label that says what is happening with the ellipsis character: "Creating key…", "Sleutel maken…". Never fade a working button.
- **Unavailable:** `aria-disabled="true"` at 40% opacity, with the reason in text nearby ("You have 10 keys, the most an account can have."). Not the `disabled` attribute, which takes the button out of the tab order and hides the reason from keyboard users.

## You provide

The label in both languages and the action. Dutch labels run longer: "Sleutel kopiëren" must fit at 375px without wrapping, so a row of buttons wraps as a whole (`flex-wrap`), never inside a label.
