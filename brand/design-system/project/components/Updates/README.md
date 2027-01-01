The updates page at `/updates`: how much Constanto holds and how fast it grows, in charts and figures, in English or Dutch.

## Use

- **Top row, footer, language switch and action:** the same as the Landing card. The top row's "Updates" link carries `aria-current="page"` and a 2px underline. The switch stays on the page.
- **Hero:** a `type-caption` kicker ("Updates"), the headline in `type-display` ("Dutch and EU law, and growing fast") and one `type-body-large` sentence in `ink-secondary` with the document count in `ink`-weight 600.
- **Documents we hold:** a stacked step chart on a `panel` card, one layer per portal from the bottom up in `ink`, `ink-secondary` and `chart-bar`, 2px of `panel` between them. In the dark theme the middle layer is `control-border`, because `ink-secondary` is too close to `chart-bar` there. Each layer is named at its right end (in a legend above the chart below 640px). A numbered `ink` pin marks the day each portal went live, and the line above the chart names the pins. The axis numbers stand beside the chart, in full, at every width: 64px of room, and 56px below 640px.
- **Portals collected every day:** a staircase in `chart-bar` over its own fill at 22%, an `ink` point and a name at each step, and a dashed `ink-secondary` step for the portal that is planned. A plan has no date.
- **Four tiles:** a figure in `type-title-1`, its name, one caption that says where it started, and its trend as a line.
- **Under them:** four totals without cards, the same figures as a table behind "Show as a table", and the day of the count with a link to the coverage guide.

## States

- **Pointing at the documents chart** marks that day with a dashed line and puts its figures in the line above the chart. With scripts off the charts, the figures and the table are all there.
- **A portal that is switched off** is not mentioned. It has no step, no pin and no place in the number of portals. Its documents are still served, so its layer stays.
- **Visitor, signed in, languages, light and dark:** as on the Landing card.

## You provide

The figures: every counted number comes from one file (`docs/landing-page.md` §7); only the number of languages and of formats is in the words. The preview shows those of 1 January 2027. A fourth live portal needs a fourth layer tone here first.
