# 2027-01-01: a switched-off portal, and the chart's numbers on a phone

**Why:** two things on `/updates` were right that day and would have gone wrong later. A
portal that is switched off would still be called live (#178). On a phone, the growing chart
would cover its own axis numbers after about 33 days (#179).

**Decisions**

- The mockup offered three ways to show a stop: a step down, a lighter step, or no step. The
  owner wanted none of it told: "this is promotional, not record keeping". So the portal
  leaves the staircase, the pins and the number of portals, and no text mentions it.
- Its documents stay in the chart and the totals. The API still serves them, and a total that
  fell by half on that day would be untrue.
- The figures file lists the portals that are off at the count (`off`) and keeps each one's first
  day. So `--check` still agrees with git after a stop, and a portal that returns needs no
  repair by hand.
- On a phone the axis numbers stand beside the chart, as on a wide screen. Short numbers
  ("150k") would save 18px and break the rule that numbers are written in full.

**Learned:** a chart whose time axis stretches moves everything old to its left edge. Labels
drawn inside that edge are free on the first day and covered later, so look at such a chart
with months of extra days before it ships.
