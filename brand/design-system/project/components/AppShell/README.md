The app shell: a quiet side nav on `canvas` (the product name, the three sections, links out to the guides and the API reference, then who is signed in, the LanguageSwitch and Sign out) beside the page, stacking above it on a phone.

## Use

- **Side nav,** 232px, `canvas` like the page, divided from it by a 1px `line`. No fill of its own: the page and the nav are one sheet of paper.
- **Product name** at the top in the sans at 17px 700. It is the brand string, set in plain type: there is no logo.
- **Sections:** "API keys", "Usage", "Watches" / "API-sleutels", "Gebruik", "Volgopdrachten". Items are 40px tall, `radius-md`, `ink-secondary`. The current one has `aria-current="page"`, a `tile` fill, `ink` and 600. Hover gives the `tile` fill.
- **Links out,** under a `line` rule: "Guides" and "API reference", each with the external icon. In Dutch they say "(Engels)" because those pages are in English.
- **Foot:** "Signed in as demo@example.com" in `type-caption` `ink-secondary`, then the LanguageSwitch and a compact quiet "Sign out". Sign out ends the session (`DELETE /app/api/session`) and returns to SignIn. It needs no confirmation: nothing is lost.
- **Main area:** `space-10` by `space-12` padding on desktop. The page header holds the title in `type-title-1`, one `type-body-large` sentence in `ink-secondary` that says what the page is for, and the page's one primary action at the right. Cards follow, `space-6` apart, at most 960px wide.
- **Below 640px:** the nav stacks above the page. The name, then the sections as a wrapping row of items, then the links out, then the foot on one line (who, then the switch and Sign out at the right). Main padding drops to `space-6` by `space-4` and the title to 26px. Nothing scrolls sideways.
- Landmarks: `<nav aria-label="Main">` ("Hoofdmenu") and one `<main>`. A skip link "Skip to content" / "Naar de inhoud" comes first in the page.

## You provide

The current section, the signed-in email, the current language and its handler, the sign-out handler, and the page content.
