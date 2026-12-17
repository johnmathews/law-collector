The language switch: two pressed-or-not buttons, EN and NL, that change the interface language at once and remember the choice in this browser.

## Use

- One switch per screen: at the foot of the AppShell's side nav, and at the top right of the SignIn page. The Landing page draws it as two links (`/?lang=en`, `/?lang=nl`) with `aria-current` on the current one, so it works without scripts; there the server picks the language and no choice is stored.
- A pill track (`radius-full`) with a 1px `control-border` edge on `panel`. The chosen language is an `ink` fill with `on-ink` text; the other is `ink-secondary` and takes a `tile` fill on hover.
- Each button shows the two-letter code and carries the language's own name for screen readers, in that language: "English", "Nederlands", each with its `lang` attribute. The group's label is in the current language: "Language" or "Taal".
- The first visit follows the browser: Dutch when its preferred language starts with `nl`, English otherwise. After a choice, the choice wins.
- The switch changes the interface only. Law text stays in the language it was published in: a Dutch article is never shown translated, and an EU act shows the language version the API returned.

## States

- Chosen: `aria-pressed="true"`. Hover: `tile` fill. Focus: the 2px `focus` ring at a 2px offset, on the button.
- The switch applies at once, so there is no Save button. Where the switch has room (the sign-in page), one caption says where the choice is kept: "Your choice is saved in this browser."

## You provide

The current language and the handler that switches the i18n locale and sets `<html lang>`. Store the choice in `localStorage` (the app's CSP allows no third-party script, and the choice is not personal data worth a cookie).
