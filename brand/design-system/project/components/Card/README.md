The card: a `panel` surface with a 1px `line` edge and `radius-lg` corners that holds one subject, with a title, an optional line of facts, its content and an optional footer.

## Use

- One subject per card: the key list, the usage chart, a watch form, a quota explanation. Cards sit on `canvas`, `space-6` apart.
- **Title** in `type-title-2`. **Facts line** under it in `type-caption` `ink-secondary`: "Per key, per UTC day", "Compliance dashboard · 412 of 1,000 today".
- **Padding** `space-6` on desktop, `space-5` below 640px.
- **Footer**, when there is one, sits under a `line` rule and holds a link or secondary actions. The primary action of a page lives in the page header, not in a card footer.
- No shadow: the card stands off the page by its fill and edge. Never a coloured stripe on one side, never a coloured fill.
- A list card (KeyList, WatchList) has no padding of its own: its rows carry it, divided by `line`.

## You provide

The title, the facts line, the content and the footer, each in both languages. Use `<article>` or `<section>` with `aria-labelledby` pointing at the title.
