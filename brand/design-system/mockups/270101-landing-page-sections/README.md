# The landing page with four new sections

**Question:** the order of the landing page at `/`, with four sections of the how-it-works mockup (`../270101-how-it-works-promises/`) added at the bottom. The page as it is today stays: its order, its words and its look.

**Status:** decided and built (`docs/landing-page.md` §2.1)

**Link:** https://claude.ai/artifact/7GPUtyXhzjEMeJ55RXK1F7 (slug `32bcd7c8-309d-4ad3-a019-eb48483a96e2`)

## The arrangement

The owner asked for this order on 2027-01-01: "i like the landing page as it is, and i want to maintain the order of the existing landing page and add some sections from the artifact to the bottom".

1. The top of the page, "Start here", "What you get" and "What we cover", as they are.
2. New: "What you can count on", six promises in one `tile` panel.
3. New: "What the data looks like", four tiles.
4. New: "Who it's for".
5. New: "What a change looks like", one real change.

There is one option, because the owner named the order. What holds each promise is in the README of the how-it-works mockup.

## Decision

The owner on 2027-01-01: "the order and english words are fine", and the how-it-works page: "keep it for now".

For the example he asked: "use an fca change for the english site", with "an add, a removal and a change (green, red strikethrough, and yellow)". This replaces two rules of the ChangeHighlight card: removed text is never struck through, and the marker is the only colour.

## The three colours

| Colour | Light | Dark | Contrast (light, dark) |
| --- | --- | --- | --- |
| Added, surface | `#d5f0dc` | `#1d4a2d` | `ink` on it 13.3:1, 8.3:1 |
| Added, underline | `#2b7a45` | `#5fbf82` | on `panel` 5.3:1, 6.9:1 |
| Removed, surface | `#fbdedb` | `#58241f` | |
| Removed, text and line | `#a3211b` | `#ffb3aa` | on its surface 5.9:1, 7.3:1 |

Yellow keeps `changed-surface` and `changed-edge`. Added words have an underline and removed words a line through them, so the kinds differ without colour too.

The example, the same day: the owner saved the FCA's instrument by hand ("its in ~/Downloads") and wants it live "asap", before the UK. The colours and the Dutch words are right ("yes, though i made 1 comment", which is round 3's).

## Rounds

- **1, 2027-01-01:** the page in English. The words of today's sections are those of pull request #161.
- **2, 2027-01-01:** the example shows words added, removed and changed, on a Dutch rule about bird flu.
- **3, 2027-01-01:** the Dutch page. The words "Added", "Removed" and "Changed" above the example are gone, at the owner's comment: "the meaning is still obvious without them".
- **4, 2027-01-01:** the English page shows an FCA change: Article 11 on contactless payments, replaced by FCA 2025/62. The FCA strikes out the whole old article, so the three colours come from our own comparison of its two texts. The Dutch page keeps the bird flu example.

The built page has one thing that this mockup does not: the official number links to the official page. The owner wants no line that the UK comes next: "the uk will be present soon enough."
