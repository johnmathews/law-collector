# The daily email

**Status:** active. **Last updated:** 2027-01-02. **Last verified:** 2027-01-02 ([its tests](../tests/digest/), against Postgres 17. The layout of 2027-01-02 was looked at on a sample made by hand, at two widths, and no email with it was sent yet). **Covers:** `src/lawc/digest/**`. **Supersedes:** none.

> Purpose
>
> What the daily email to the owner says, where each line comes from, when a problem counts
> as resolved, how the email is sent and what happens when that fails. Read it to set the
> email up, to find out why it did not come, or before changing what it says.

## 1. In one paragraph

Every day at 11:00 in Amsterdam the worker sends the owner one email about the time since the last one: every
problem with a run, a document, an incident or an alert, once. A problem that is still open stays in until it is
solved, and says what is wrong, whose fault it is, what happens now and what the owner does. The subject counts
them: `[Constanto] Tue 29 Dec: 3 problems open, nothing for you to do`. The alerts of
[health §8](health.md#8-grafana-dashboard-and-alert-rules) still go to the phone at once.

## 2. What it looks like

The owner picked the board from two mockups on 2026-12-31, and the headline and the four answers on 2027-01-02.
The text is at most 900 pixels wide (`WIDTH` in `render.py`), and a phone uses its whole width. From top to bottom:

1. **The headline,** which is the subject too. It always says how many problems are open, so it never reads as if
   there were none:

   | The headline | When |
   | --- | --- |
   | "No open problems" | none is open |
   | "3 problems open, nothing for you to do" | some are open, and none needs the owner |
   | "2 problems open, 1 needs you", "1 problem needs you" | the owner has to act |
   | "Could not check everything" | Grafana gave no good answer, and nothing known needs the owner |

   Above it is the period, with its time zone, and which days had no email.
2. **A board** with a line for each source and one for the server. Green is good, grey is waiting or not
   daily yet, red needs the owner. Red lines are last. A line says what became of today's run and how many
   problems are open: "Published 07:47. 1 problem open". When the run was not published, a red line names the
   oldest problem. A source that only keeps daily copies reads "Copied, not published (06:36)".
3. **For you to do:** at most three problems, each with a command or a link. The commands are typed on
   the server, in the app's folder, and are whole: short ones run in the worker, and long collections in a
   container of their own, as in [operations §2](operations.md#2-deploying-and-upgrading). That container has no
   name, so a second try works too. They are made in `src/lawc/digest/commands.py`. Where the work may not be
   needed, a second command closes the run: "If nobody needs it:". Any others are in the next list, in red.
4. **Open problems** (or "Also open"): the rest that is open.
5. **Solved:** what ended since the last email, with what was wrong and how it was solved.

### 2.1 The four answers

Each open problem answers the same four questions, in the same order (`Problem` in `problems.py`):

| Question | The answer |
| --- | --- |
| What is wrong | One sentence. More than one part is a numbered list, in which the same line is there once: "102 of 2,337 documents are missing:" and then why, per number. A document is counted once |
| Whose fault | "Our software.", "The home server.", "The portal.", "Nobody." or "Not clear yet.", and the reason in a sentence. It names a side only when the tables show it |
| What happens now | What comes by itself, or "Nothing by itself" |
| Needed from you | "Nothing.", or what to do, with its command. Green when it is nothing, red when it is not |

**"Needed from you" decides what needs the owner,** for the headline, the board and the colour. So they cannot
contradict each other, and a command is there only when there is something to do. The rules:

- **A fault of ours that nobody works on needs the owner,** who decides whether it is repaired. A
  [note](#23-who-repairs-it-and-when) says that somebody does.
- **A daily run or copy that failed through the portal, or was cut off, needs nobody at first:** the next one tries
  again. A copy needs the owner from the second day, since what the portal changes in between is lost.
- **A fault that is not clear needs the owner,** as the next run can fail in the same way.
- **A run that was stopped halfway** says that our server restarted or that somebody stopped it: nothing records which.
  One that was started by hand needs the owner, who closes it. But not while another run of its source goes on: that
  one often does its work, and until it ends this one cannot be closed.

### 2.2 The plain text, and the names of documents

The email has a plain text copy that says the same. It loads nothing from anywhere.

**A missing document has the name that a person knows:** "Regulation (EC) No 396/2005 (32005R0396)" or
"Staatscourant 2026, 46054". The name is a link to the portal's own page about it, since we have no page of our
own. A law is one line, however many versions and languages of it are missing. The line says:

- which version, and in how many languages, when the day of each is known;
- "The newest version that we have is of ...", when that is the same day in every language.

Documents that are missing for another reason are another problem, as the other answers differ.

**A sentence is there only when it is true for all documents on the line.** Otherwise the line is shorter.

| The title | When |
| --- | --- |
| "A newer version of 1 document is missing" | We have an older version. It is right before and after the day that the version starts on |
| "1 document missing" | We have no older version, or do not know which of the two is newer |
| "1 document may have changed" | We have the document itself, and could not download or read it again. Each run lists the last two days once more, so this says nothing about its text |

| Why it is missing | Whose fault | What happens now |
| --- | --- | --- |
| The file is too large or cannot be read | our software | what the [note](#23-who-repairs-it-and-when) says, or "No repair is planned yet", which needs the owner |
| The file marks removed or new passages, and came before the reader took such files (W87) | our software | what the note about it says, or "Our reader can show them now. The document comes in when we collect it again." |
| The portal did not send the file, or listed the document once and not since | the portal | "The next daily run asks for it again", or "It comes in when the portal lists it again" |
| Anything else | not clear yet | "The next daily run asks for it again", or it needs the owner |

"The next daily run asks for it again" needs proof (`_Next` in `collect.py`). Either it failed for the first time in
the last run, and the next one starts from before that. Or it changed on a day that the next look-back reads (14
days, for the EU only), the last look-back was complete, and no run refused it. A run that took another route, got
too little or was started from a later day proves nothing. Nor is it known for a document that we have.

No UUID can be read anywhere in the email. An EU act without a number is called that, and its id is only in the
address behind the link, which the plain text leaves out. A command that needs such ids has `ID` in their place,
and the line says where they are. The names are made in `src/lawc/digest/names.py`.

### 2.3 Who repairs it, and when

No table shows who works on a repair. So a person or a session says it in a note (`repair_note`,
`src/lawc/digest/notes.py`), and the email then reads:

> Needed from you: Nothing. Session X works on the repair. Go-live planned: today, 13:00 CET.

| Command | What it does |
| --- | --- |
| `lawc notes add <source> <about> --who NAME --what TEXT [--live TIME] [--dry-run]` | writes the note, in place of an older one about the same, and prints the problem in the words of the email. With `--dry-run` it only prints |
| `lawc notes list` | every note, and whether the email shows it now |
| `lawc notes remove <source> <about>` | takes a note away |

On the server, put `docker compose -f compose.prod.yml exec worker` before it.

- **What it is about** is one of these:
  - the id or the public number of a law or document that is missing, such as `32005R0396`;
  - `too_large` or `removed`: all that the source misses for that cause, also what fails later;
  - `daily`: the source's daily run or copy.
- **When it goes live** is a time with its zone (`2027-01-03T13:00+01:00`) or a day. Without one the email says "No
  go-live is planned yet."
- **A note that the email would not show is refused.** So is an unknown source, a document that is not missing (the
  answer lists those that are), a time without a zone and a time that is over.
- **When the time is over** and the problem is still there, the email says so. A day later the owner has to ask why.
- **A note ends with its problem.** A new failure of the same document needs a new note. One about a cause stays until
  somebody removes it, but says nothing of what fails after its go-live.
- **A note never hides what only the owner can do:** a run that waits for a release, a closed portal, a pull request.

Names and times are only in the database, never in the code.

## 3. The alerts, from Grafana

The worker asks Grafana for two things: the changes of state of the last 14 days, and what fires now. An alert
is ours when its rule is in the folder `law-collector` or its `hostname` is `law-collector`.

**A quiet answer must be a real one.** The email says "Could not check everything", and names the reason,
when:

- Grafana's address is not set, or Grafana does not answer three times;
- its address has a user name in it: then it is not asked, since the password would be in the setting;
- its answer has another shape, is over 8 MB, or was cut off;
- it has none of our rules, or it could not check one of them (Prometheus is away).

**An alert that fires now always has a line that is open.** An alert about something that is already in
the email, such as "run held for review", adds no second line. But it never joins a line under Solved, nor
one about something else (`_about` in `problems.py`): then it has a line of its own. So the same thing can be
there twice for a while, for example when a run was released minutes ago.

**Two alerts also ask the tables:** "text differs from its file" and "texts could not be compared". Such an alert
looks back ten minutes, so after the last text is settled it still fires for about twelve. So the email reads the
figure that the worker gives to Prometheus (`open_text_figures` in `source_metrics.py`):

| The figure | The alert | The email says |
| --- | --- | --- |
| 0 | still fires | under Solved |
| above 0 | does not fire yet | that it is open, since the time of the email |
| above 0 | not known: Grafana did not answer | that alerts are missing, as always |
| cannot be read | any | what the alert says; the worker's log has the error |

An email about a day long ago leaves the alerts as they are, since the tables know only now.

## 4. What counts, and when it is resolved

Everything else is read from Postgres in one read-only transaction. When that fails, the email is tried again. Two
parts may fail alone, and the worker's log then has the error:

- the figures of the two alerts in section 3;
- the missing documents: the email goes without them, and says "the missing documents could not be read" as a
  problem that needs the owner.

**One rule holds for all: a problem is resolved only when the tables show that its own work is done and
published.** Without that proof it stays in, sometimes longer than needed. A line takes in another problem only
when it tells that one too.

| Problem | Resolved when | Needs the owner |
| --- | --- | --- |
| Any run below that was not published | also when the owner closes it: "You closed it", with the reason, in the next email only. A second reading of its files that is still open keeps a line of its own | no |
| A held run | it is released, or a later run published the same days | yes |
| A rejected or failed daily run, or run by hand | a later one is published | when the fault is ours or not clear. Not while another daily run is going on |
| A daily run that was cancelled | one was published that day or later | no |
| A one-time collection (a backfill) that was refused, rejected or cut off | a later one that did the same work is published, or all its files are read again (`lawc reparse --all`) and published | yes |
| A second reading of stored files (`lawc reparse --run`) that was not published | the run that it reads is resolved: both are one line. When that run was published itself: a later second reading of it is published | yes |
| A correction that was held or rejected | it is released | yes |
| A portal that refused a daily run | a later daily run is published | while the portal is closed |
| A daily run that did not start within 30 minutes | a later one is published, or its copy is complete | yes |
| A daily copy of a source that only keeps copies: not complete (with the first three documents that failed, each by its name and, where the address of its page is known, a link), failed, cut off or cancelled | a later copy is complete, or a later daily run is published | when the fault is ours or not clear, or from the second day. Not while another daily run is going on, nor when the source is not collected daily |
| A document, or a newer version of one, that a published run could not collect | we have it: downloaded after it failed, or its file read again. A correction reads the version we had, so it does not count | when the fault is ours and no repair is planned, or is not clear |
| An incident | it is healed | when the repair agent proposed a fix, gave up or is off |
| Any other alert | it stops | as its rule says (`RULES` in `problems.py`) |

- **A daily run is resolved only by one that read all its days:** the later run started from the same day or an
  earlier one (`stats.since`), and was not started by hand from a later day (`lawc run --since`). When runs since
  then read fewer days, the email has the command that reads them, and the one that closes the run.
- **"The same work"** is what the tables can show: the later run took the same route over at least the same days or
  documents. A run without `--route` has the source's daily route in its row; it counts as the only route that
  backfills, where a source has one. The routes that read everything in force always count, since
  they ignore the days.
- **A one-time collection that was killed** stores nothing about its work, so it stays until the owner closes it.
  The email has the command and what there is to compare with. After a rerun with `--reuse-run` that is how many
  of its files the rerun met; else the three largest one-time collections published since. While another run of
  the source is going on, `lawc runs cancel` is refused, so the email says to wait.
- **A new source over its first batch** has a held run. The line says how many documents would be public and how many may be,
  and the advice links to the checklist ([operations §2.5](operations.md#25-the-first-batch-of-a-new-source)). Once the
  owner has released the batch, the advice gives `lawc release` for the run instead.
- **A correction** is not resolved by a later one: the tables do not keep which documents each was about. Held
  corrections of one source are one line, with the commands in the order in which they can be released.
- **What nobody needs** the owner closes with `lawc runs close`. The email has that command, except while a run
  of the source is going on, since the command is then refused. The alerts "run held for review",
  "run quarantined" and "source blocked" do not see it: such an alert has a line that says so until a later run is
  judged, and that line needs nobody.
- **An incident** takes in the daily runs that it is about. A one-time collection keeps its own line and command.
- **"Nothing published for 36 hours"** is told by another line only when that one is about a daily run since
  which nothing was published.
- **A one-time collection that is going on** resolves nothing yet: what it collects is stored when it ends. The
  command to start another is there, to use when that one has ended.
- **A source that only keeps daily copies** ([collectors §6.6](collectors.md#66-keeping-daily-copies-without-publishing-collect_only))
  publishes nothing, so a complete copy has no line. All runs since the last complete copy are one line: why the newest
  is not complete, and the command that goes on from it. Before the first complete copy that command has a container of
  its own, as a first copy can take days. A run that fails on a day that has its copy already has no line. Reading a copy
  later is a one-time collection, and `lawc read-copies` does it again. One that read a part of a copy is done by a later
  reading of at least that part.
- **A source that is not collected daily** never needs the owner for a daily run or a copy that failed: it is
  still being set up, and the email says so.
- **A source that is switched off** has its open runs in the email of the next day only, also one that is held.
- **Every missing document stays in** until it arrives. Those of a source that are missing for one reason are one
  problem, with a line for each of ten laws and the number of the others. Laws of which we have an older version are a problem of their own,
  and so are those that we have and could not get again. There is no limit in days.
- **What a backfill could not collect is not in the email.** It reads years at once. The API says for each law
  which versions are missing ([data model](data-model.md)).
- **The period starts where the last email that was sent ended,** at least a day ago and at most seven. So a
  problem that came and went on a day without an email is still told. When no sent email is known, it is a day.
  The board always looks at the last day only.
- **The email is as of 11:00.** What happens later is in the next one, also when this one is sent late.
- **A release has no time of its own** in the tables. The email uses the time that its changes carry, which is
  when publishing started. So it can be earlier than the end of the alert. When a release may still have been
  going on at the last email, the next one tells it. That is an estimate from its number of documents, so a large
  release of the hours before 11:00 can be told twice. Two kinds can be missed as resolved: one that was slower
  than the estimate, and one that changed nothing, which has only the time of its run. The line of the open
  problem is gone all the same.

## 5. How it is sent

Two jobs on a queue of their own, `digest`, so a run never waits for the email and the email never for a run:

- `lawc.digest.due` looks every 15 minutes from 11:00 to 14:45. It queues the email of the day unless one was
  sent, is being sent or waits.
- `lawc.digest.send` makes the email and hands it to [Resend](https://resend.com/docs/api-reference/emails/send-email).

**A failure** costs 15 minutes: the job fails and the next look queues another. After 14:45 the day has no
email, and the next one covers that day too and says so. There is one exception: when the worker dies while it
sends, its job is started again when a worker is back, also after 14:45, and that day's email is sent then.

**Twice is possible, but rare.** Each email carries a key made of its day and its content. When Resend took an
email and its answer was lost, the next try has the same key, and Resend sends nothing new. When the content
changed in between, a second email comes.

**The log** has the status and the name of an error, never its message: that can hold an address.

## 6. When it does not come

- **Metrics:** `lawc_digest_sends_total{result}` counts the tries. `lawc_digest_last_sent_timestamp_seconds` is
  the time of the last email. A worker that starts reads it from the job table; it is 0 when none is known.
- **Alert "daily email not sent":** no email for 26 hours, or no worker for an hour. It goes to the phone, so it
  does not depend on the email. When the email is switched off (its settings are taken away), the rule fires
  until somebody pauses it in Grafana.
- **Deleting finished jobs** removes that memory. Nothing deletes them today. A worker that starts after such
  a clean-up shows 0, so the alert fires until the next email, and that email covers one day. A clean-up
  between 11:00 and 14:45 also makes the worker send the day's email again, under the same key. So keep the jobs
  of `lawc.digest.send` for eight days.

To find the cause: the worker's log has `no daily email is sent: … not set` at its start when a setting is
missing (a warning when only some are set), and `the mail service refused the email: HTTP …` for each failed try.

## 7. Set it up

The owner does this once:

1. **Resend:** verify a domain to send from, and make a key with sending access for that domain only.
2. **The vault:** put the key there yourself, by hand, as the value for `LAWC_DIGEST_RESEND_API_KEY`. It passes
   through no chat, log or commit, and nobody else types it.
3. **Four variables in `.env`**, beside the Compose file. Not in `lawc.env`: the Compose file sets all four for
   the worker, and an empty value there wins.

   | Variable | Holds |
   | --- | --- |
   | `LAWC_DIGEST_RESEND_API_KEY` | the key |
   | `LAWC_DIGEST_FROM` | the sender, such as `Constanto <daily@mail.example.org>`, in the verified domain |
   | `LAWC_DIGEST_TO` | one address |
   | `LAWC_DIGEST_GRAFANA_URL` | Grafana's address as the server reaches it, with its port and without a path: `http://grafana.example.lan:3000`. It must answer without a sign-in, and the server's firewall must let the request out ([operations §8](operations.md#8-owner-steps)) |

   **On the home server the `law_collector_vm` role writes `.env`,** and writes it again each time it runs. So
   the role's template needs these four lines, the first from the vault, and its copy of
   `compose.prod.yml` must be of this version or later.
4. **Deploy:** run the role. By hand it is `docker compose -f compose.prod.yml up --detach --wait worker`, with
   `-f compose.agent-gate.yml` too where that file is used. A restart alone does not read `.env` again.
5. **Check:** `docker compose -f compose.prod.yml logs worker` has no line `no daily email is sent`, and
   in [the preview](#8-see-one-without-sending-it) the line "Server" says "No alerts" on a quiet day. When it
   says "Not known", Grafana was not read: the reason is behind it.
6. **After the first email, the alert rule:** load `deploy/grafana/alerts/health.json` into Grafana again, as
   for any rule ([operations §8](operations.md#8-owner-steps)). Before the first email the rule fires.

The first email goes out at the next look between 11:00 and 14:45. With a setting missing there is no email
and a line in the log; the worker collects all the same.

## 8. See one without sending it

```bash
lawc digest preview --at 2026-12-29 --out /tmp/digest
```

On the server, put `docker compose -f compose.prod.yml exec worker` before it, and then
`... exec worker cat /tmp/digest/digest.txt` shows it.

It writes `digest.html` and `digest.txt` and sends nothing. It never writes over a file, so name a new folder
each time. `--at` takes a day (its 11:00) or a time; without
it, now. For a time more than six hours ago it cannot know which portals were closed, so an old refusal says
that it needs the owner. Grafana's part goes back as far as its history.

## 9. Verification

- `uv run pytest tests/digest --no-cov -q` needs the local stack's Postgres (`make up`).
- One test checks that every open problem has its four answers, and that only one with something to do has a command.
- `test_digest_notes.py` has the words of a note before, on and after its go-live, and each note that is refused.
- One test lets each alert fire in thousands of made-up days and checks that it is never hidden.
- One test gives every command to the parser of `lawc`, and compares their shapes with operations §2.
- One test asks for a name and a link for every source that we collect: a new source needs them in `names.py`.
- One test compares `RULES` with the files in `deploy/grafana/alerts/`: a new alert rule needs words here.
- No test can tell whether the email is still clear. So a new source, or a feature that can go wrong in a new
  way, comes with a look at [the preview](#8-see-one-without-sending-it) of a day that has it.
