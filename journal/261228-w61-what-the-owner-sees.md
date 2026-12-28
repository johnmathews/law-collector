# 2026-12-28: what the owner sees and does about a portal's pace (W61, second part)

**Why:** the first part ([entry](261228-w61-one-pace-per-portal.md)) made the pace shared and safe. To
decide about a next step, the owner also needs the evidence at hand and a message when something ends.

**Built:** `lawc rates show`, `lawc rates resume`, metrics of each portal's pace, and two messages: a
trial finished, and a portal asked for a long pause. The checklist for a new portal has the steps for
its rate.

**Decided by the owner:** a person can end a pause early, and a pause longer than a run waits sends a
message. Both came up while the first part was built.

**Choices while building:**

- **Only the command ends a pause.** A test reads the package and fails when anything else calls it. The
  rate, a running trial and a closed portal stay as they are.
- **The words of a message are made in the worker,** as a label of a metric. Grafana's own templates
  cannot compare two rates or name the next step, and no test could read the result.
- **The result of a trial shows for three hours.** That is longer than a deploy, and shorter than
  Grafana's first reminder. A second message, "resolved", follows and means nothing more.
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
