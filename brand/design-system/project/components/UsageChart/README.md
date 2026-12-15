The usage chart: one key's requests per UTC day as 14 to 30 bars in `chart-bar`, a dashed `ink` line at the daily quota, and the same figures as a table one click away.

## Use

- Inside a Card. **Title** "Requests, last 14 days" (or 30). **Facts line**: the key's name, then today's count against the quota: "Compliance dashboard · 412 of 1,000 today". A page with several keys has a key select above the chart, not one chart per key.
- **Bars** in `chart-bar` (3:1 on `panel` in both themes), `radius-sm` tops, 4px apart (3px below 640px), flexing to fill the width, so 30 bars still fit at 375px. The scale runs from 0 to the quota, or to the highest day if a day went over it.
- **Quota line:** 2px dashed `ink` across the plot at the key's `daily_quota`, labelled "Quota 1,000" / "Limiet 1.000" at its right end in `type-caption` 600.
- **Axis:** a 1px `control-border` baseline. Only the first day ("2 Dec") and "Today" are labelled, in `type-caption` `ink-secondary`. The chart shows no gridlines.
- **Accessible name:** the plot is one `role="img"` whose label says the range, the highest day and today's count in a sentence. The figures themselves live in the table.
- **The table** sits in a `<details>` under the chart: "Show as a table" / "Als tabel tonen". Columns Day, Requests, Refused, numbers right-aligned in tabular figures, every day written out ("11 December 2026"). Refused counts the requests turned away with a 429 because the quota was used up. They never count toward the quota.
- Numbers follow the locale: "1,000" in English, "1.000" in Dutch.

## States

- **No requests yet:** the plot shows only the quota line and the axis, and the facts line says "No requests yet. The chart fills in from the first request." The table is not offered.
- **Loading:** the card with "Loading usage…" in `ink-secondary` where the plot goes.
- **A day at or over quota:** its bar reaches the line. No colour changes. The Refused column and the Notice (info) above the card say what happened.

## You provide

The `days` array (`day`, `requests`, `throttled`) and `daily_quota` from `GET /app/api/keys/{prefix}/usage?days=14`, the key's label, and the locale for dates and numbers.
