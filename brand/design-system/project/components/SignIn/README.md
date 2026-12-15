The sign-in page: the product name and the LanguageSwitch along the top, a one-line headline of what law-collector is, and a Card with email, password and "Sign in", the only screen a signed-out visitor sees at `/app`.

## Use

- **Top row:** the product name in the sans at 17px 700 (the brand string, never a logo), and the LanguageSwitch at the right.
- **Headline** in `type-display` ("Dutch and EU law, as data" / "Nederlands en Europees recht, als data"), then one `type-body-large` sentence in `ink-secondary` that says what signing in is for. Below 640px the headline drops to `type-title-1` size and the card stacks under it.
- **The card:** title "Sign in" in `type-title-2`, then Email address (`type="email"`, `autocomplete="username"`) and Password (`autocomplete="current-password"`), as TextFields. The primary button spans the card: "Sign in" / "Inloggen".
- **Help line** in `type-caption` `ink-secondary`: accounts are by invitation in the beta, and a forgotten password goes to the person who set up the account. There is no sign-up and no reset link, because there is no such flow yet.

## States

- **Working:** "Signing in…" / "Inloggen…", `aria-busy`.
- **Failed** (`401 sign-in-failed`): an error Notice at the top of the card, "We couldn't sign you in" / "Check your email address and password and try again." It never says which of the two was wrong, as the API doesn't. The password field is cleared, the email kept, and focus moves to the notice.
- **Throttled** (`429 sign-in-throttled`): the same notice, "Too many attempts to sign in" / "Try again in 5 minutes.", with the wait from `Retry-After` rounded up to whole minutes.
- **Signed out by the server** (`401 not-signed-in` on any later call): back to this page with an info Notice, "You've been signed out. Sign in again to carry on."
- **Local stack only:** the demo login (`demo@example.com` / `demo-password`) may be prefilled where `LAWC_ENV=local`. Never anywhere else.

## You provide

The sign-in handler (`POST /app/api/session`), the error from its problem response, and the current language.
