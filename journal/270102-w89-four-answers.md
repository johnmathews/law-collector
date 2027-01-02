# 2 January 2027: each problem in the email answers four questions

The owner read the email of 2 January and could not follow it. This entry has the comments, the choices and what
changed. What the email says now is in [the daily email §2](../docs/daily-email.md#2-what-it-looks-like).

## What was wrong

| The comment | The cause |
| --- | --- |
| "Nothing needs you" beside three open problems reads as a contradiction | The headline answered only one of two questions |
| How do the open problems get resolved? | No line said it |
| Is the fault in our software or at the portal? | Some lines said it, in passing |
| What do 2, 78 and 24 mean, and are they the same? | The sentence joined the reasons of the run as the run words them. The 2 were two of the 78 |
| "This goes on from it" means nothing to a reader | It assumed that the reader knows how a copy is made |

## What the owner chose

From a mockup with two layouts and three headlines, on 2 January:

1. Each problem is a small table with the same four questions: what is wrong, whose fault, what happens now, what
   you do.
2. The headline counts what is open: "3 problems open, nothing for you to do".
3. A fault of ours that nobody works on needs the owner.

## What changed in the code

- `Problem` keeps the four answers apart. Whether a problem needs the owner is no longer stored: it follows from
  "what you do". So the headline, the board and the text cannot disagree.
- A command is there only when there is something to do.
- Missing documents are one problem per reason, as each reason has its own answers.
- A file that marks a passage as removed has its own words, and a file that is too large shows its size and our limit.
- What was solved has a part of its own, so "Resolved" and "Unresolved" are gone.

## Less for the owner to do

A daily run or a copy that failed through the portal, or that was cut off, needed the owner at once. The next daily
run tries it again, so now it needs nobody on the first day. A copy does from the second day, as what the portal
changes in between is lost.

## A promise that the tables could not prove

The first version said "The next daily run asks for it again" of a document that we already have. That is known only
for one that we do not have, because a look-back leaves the others alone. An older test caught it.

## Repairs that are promised

The first change had two fixed sentences about repairs, and a test that failed once the fault was repaired. The same
day the second change replaced them.

## Who repairs it, and when

The owner asked whether the email can name the session that builds a fix, and the time that it goes live. It can, with
a note in the database (`lawc notes`, migration `0017`). The choices:

- **Notes are in the database and not in the code.** A name or a time changes within hours, and the repository is
  public.
- **A note can have a time, a day or neither.** Often no hour is known.
- **A note can be about a cause.** One repair is for every file that is too large, also for the next one.
- **The command refuses a note that the email would not show,** and prints the email's own words. So a wrong id is
  found when it is typed.
- **A late repair comes back to the owner** a day after its planned go-live. Without that, a forgotten note would keep
  a problem quiet for good.

## What the owner said of the first real email

The first email with both changes went out at 15:10 CET on 2 January. The owner found it much improved and asked for
three things:

- **Wider:** the text was 600 pixels wide, and is now at most 900.
- **Numbered lists** in "What is wrong". One part alone has no number.
- **"Needed from you"** in place of "What you do": green when it is nothing, red when it is not.

Reading it showed four more things, which the same change mends:

| In the email | Now |
| --- | --- |
| A stopped run was red and asked the owner to wait, while another run did its work again | It needs nobody while another run of its source goes on |
| It blamed our software for that run. A person had stopped it | "Our server restarted, or somebody stopped it. We do not know which." |
| It called that run a one-time collection. It was a correction | "run started by hand", as nothing records more |
| The address of one page three times in a sentence, with "unknown type None", and two lines that read the same | Each page and each line once, with a count |
