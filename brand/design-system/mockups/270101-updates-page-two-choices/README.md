# Two choices for the updates page

**Question:** how does `/updates` show a portal that is switched off (#178), and where do the documents chart's axis numbers go on a phone (#179)? The rest of the page stays as it is.

**Status:** decided

**Link:** https://claude.ai/artifact/ENvp5Zyu1Gvn34Q6R4J7qJ

## Options

The example for question 1: the Dutch gazettes are switched off on 5 March 2027 and the page is counted on 1 April. Their documents stay in the documents chart in every option.

- **1A. The staircase steps down.** (Recommended: the title stays true and the history stays visible.) The line drops on the day of the stop, and the portal's label gives both days. "planned" moves above the line, so it never meets the staircase.
- **1B. The portal keeps its step, drawn lighter.** The line stays at 3 and the chart's title changes, because it counts a portal that is no longer collected.
- **1C. The portal leaves the staircase.** Only the portals collected now are drawn.

For question 2, each at 375px, today and after 90 more days with the same figures:

- **2A. Numbers beside the chart, in full.** (Recommended: the same as on a wide screen.) 56px of room at the left.
- **2B. Numbers beside the chart, short ("150k").** 38px of room. `voice.md` forbids "1k", so it needs an exception.
- **2C. Numbers inside on a `panel` background, pins in a row above.** Full width, but the numbers cover the first days.

## Decision

**1 January 2027, 23:05 CET, the owner:**

- **Question 1: none of the three.** "Just remove it and don't talk about a switched off portal. This is promotional, not record keeping." Built as 1C without the words "until 5 March": the portal has no step, no pin and no place in the number of portals. Its documents are still served, so they stay in the chart and the totals. None of the new words are used.
- **Question 2: 2A**, numbers beside the chart, in full. Built with the same 56px, and the numbers 2px closer to the chart, so the longest one starts in line with the card's text.
- **A short stop:** the page leaves a portal out only when it is still off at a count, and shows it again at the next count after it is back.

## Rounds

- **1, 1 January 2027:** the first options, and the new words in English and Dutch. Fixed before showing: "planned" on the staircase's line at phone width in 1A, and pin lines across the numbers in 2C.
