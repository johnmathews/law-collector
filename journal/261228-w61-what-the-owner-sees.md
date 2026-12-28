# 2026-12-28: what the owner sees and does about a portal's pace (W61, second part)

**Why:** the first part ([entry](261228-w61-one-pace-per-portal.md)) made the pace shared and safe. To
decide about a next step, the owner also needs the evidence at hand and a message when something ends.

**Built:** `lawc rates show`, `lawc rates resume`, metrics of each portal's pace, a row on the dashboard, and two messages: a
trial finished, and a portal asked for a long pause. The checklist for a new portal has the steps for
its rate.

**Decided by the owner:** a person can end a pause early, and a pause longer than a run waits sends a
message. Both came up while the first part was built. For the dashboard the owner chose a table of all
portals with a graph per portal, from two pictures.

**Choices while building:**

- **Only the command ends a pause.** A test reads the package and fails when anything else calls it. The
  rate, a running trial and a closed portal stay as they are.
- **The words of a message are made in the worker,** as a label of a metric. Grafana's own templates
  cannot compare two rates or name the next step, and no test could read the result.
- **The result of a trial shows for three hours.** That is longer than a deploy, and shorter than
  Grafana's first reminder. A second message, "resolved", follows and means nothing more.
- **Problems are counted per day in the database,** with the day as a label. Prometheus cannot give the
  count of a day in Amsterdam: its days begin at midnight UTC, and it knows nothing from before the metric.
- **The dashboard counts the rows of the problems,** not the sums per five minutes. There a 503 that asks
  for a pause is two signs, a server error and a pause, and the first version showed it as two problems.
- **The dashboard was tried in Grafana 13.0.2 with made-up numbers**, not yet with the worker's: all states, a
  portal without problems, and one portal chosen.
- **Going back to migration `0009` keeps an ended pause** as a note, with who, why and when.

**Found on the way:**

- **"Portal closed" would have named the wrong thing.** The home server's Prometheus adds its own
  `host` label and renames the metric's, so all portals became one series with the server's name. It
  was seen on the live metric, just before the rule was loaded. The tests had looked at the rule's
  form only. They now keep every rule off the labels that the scrape adds, and the metrics say
  `portal`.
- **Some messages named a command after a source's own words.** The command now comes first, and the
  source's words follow on one line.
- **A portal closed by hand was reported as a refusal by the source.** The text now names both.
- **A review found a test that proved nothing.** The test for "a waiting run goes on after `resume`" had
  taken the time steps of the test below it, and the pause ended by itself in the same step. It passed
  with a `resume` that did nothing.
- **The message about a trial could change after it went out,** and Grafana sends a changed label as a
  new message. It now waits six minutes, until the five-minute slot in which the trial finished is full.
- **"Before the trial" was the last rate that held.** After weeks at a lower rate that is another rate
  than the one in use, and the message said that nothing was recorded.
- **A read that waits for an answer no longer hides a closed portal.** It stops after ten seconds. A
  database that falls silent in the milliseconds while the session closes can still hold it up.
- **The alerts look at the last ten minutes.** One missed reading, or a deploy, would else end the
  alert and send it again. A deploy had left "portal closed" without data for half a minute.
- **`lawc rates resume` could end a longer pause than the one it names,** when the portal asked for it in
  the moment the command ran. It now refuses, and the record keeps which pause was ended. A pause that
  got longer before the command started is ended as it is.
- **The price of the ten minutes:** a portal that closes again within ten minutes of `lawc rates open`
  sends no new message, because the alert never went away. The command says so.
- **A trial that ends with its portal closed** said that the rate was back to the last one that held. It
  now sends nothing of its own.
- **A refused `lawc rates set` offered the highest rate that held** for opening the portal, also when the
  owner had asked for less.
