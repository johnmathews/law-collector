The change highlight: the marker, a `changed-surface` fill with a 2px `changed-edge` underline behind the words of a law that changed, set in Literata (`type-law-text`), and the only place the marker colour appears.

## Use

- **The law text** in `type-law-text` (Literata 17px/28px), in `ink`, at most 68 characters a line, with `lang` set to the text's own language. Law text is never translated: a Dutch article shows in Dutch on the English interface too.
- **The marker:** a `<mark>` with `changed-surface` fill, `ink` text, `radius-sm` corners, 1px by 3px padding, a 2px `changed-edge` bottom border, and `box-decoration-break: clone` so a marker that wraps keeps its shape on each line. The edge makes the change visible without colour (WCAG 1.4.1). Inside, hidden text tells a screen reader where the change starts and ends: "Changed: … (end of change)" / "Gewijzigd: … (einde wijziging)".
- **Above the text:** the act, the article and the date it applies from, in `type-caption` `ink-secondary`: "Arbeidstijdenwet · article 5:7 · in force 1 January 2027". The act's name is never translated.
- **Below the text:** what the words were, when the change replaced words: "Before this change: 'ten minste 10 uren'" in `ink-secondary`, the old words in Literata. Words that were removed outright show the same way. Removed text is never struck through inside the article, where it would be read as if it were still law.
- **A link** to the whole article or the full diff on the API ("See the whole article").
- The marker means one thing: these words changed. It never marks search hits, selection, warnings, new features or anything on the cover. Links inside changed text keep `ink` and their underline, because `link` does not reach 4.5:1 on the marker in dark.

## States

One change, several changes in one article (each its own `<mark>`), and a whole new article (no marker: a caption "New article" says so instead, because a fully highlighted article reads as noise).

## You provide

The article text split into unchanged and changed runs (from the API's diff), the old words for each replaced run, the act's name, the article number, the in-force date, and the link target. The example text in the preview is illustrative, not a real amendment.
