# W70: only a gate may use Docker

The repair agent needs containers, and in production nothing could start them. Whoever may use Docker's
socket is as good as root on the server, so the worker should not have it.

## Decided with the owner

- **A gate of our own, "option C".** The worker asks for `repair` or `replay`, and the gate decides the rest
  ([ADR-0021](../docs/adr/0021-agent-gate.md)). Docker stays; gVisor can come later.
- **The gate keeps its own count of the month's $50,** so that a changed database buys nothing.
- **A monthly limit on the key too,** in the Anthropic Console.

## What was found on the way

- **A change to `compose.prod.yml` stops the server's deploys** until the home server's copy is updated: its
  deploy script compares the two. So the gate is in a second file, and merging it changes nothing there.
- **That script reads the files from the public repository.** Once the repository is private it needs another
  way, or every deploy stops.
- **An open hold could become $0.** When the cost of a session could not be written down, a second request with
  the same key ran nothing and settled the hold at $0. An automated review of the first commit pointed at it,
  and a test showed it. Only the request that set the money aside may count it now, and nothing starts until the
  count is right.
- **A container that printed without end could hang the gate.** Python sees the end of a process only once its
  output is read. The rest is read and thrown away now.
- **The gate's socket gave other files its rights.** The file mode was changed for the whole process while it waited
  for the socket. The full test run showed it; nothing can run in between now.
- **A replay that took too long kept running.** Only the `docker` command was stopped, not its container.
- **An incident could lose its pull request.** When the database failed at the moment that the pull request was
  open, the incident said "unhealed" without its number. It is tried again now, and the number stays.

## What the review found (30 December)

- **The gate could count less than was spent.** With a full disk Docker drops log lines and reports no error, so
  the last line can say $0.01 after $4.80. The proxy now writes a last line of its own when it is stopped.
  Without it, or while a container may still run, the whole $5 counts, in the gate and in the worker.
- **An old proxy image would then cost $5 a session** in both counts. So the gate asks for a proxy that knows the
  last line, and otherwise starts nothing, at no cost. At first that used up one of the incident's two attempts,
  as did a missing image: two deploys later nobody would have repaired it. Whatever fails before the runner starts
  is a refusal now, and the attempt is given back.
- **Files and folders cost memory, also empty ones.** 3,800 empty files in deep folders ended the gate, and so did 14,000
  small files on a server without swap, as ours is. A limit on their size did not help enough: 690 files in 16,000
  folders still ended it once in four times. So there is one limit now: 2,000 files and folders together. A real
  bundle has about 300.
- **A client that never reads kept its connection.** It is cut off after 2 seconds.
- **A stop during a start could leave a container.** The gate now waits until Docker has made it.
- **"Off" by hand does not last** on the home server: its role writes the files again at the next run. The
  operations guide says so now.

## How it was checked

On a Linux Docker of its own, with the production files, the real image and no request to a model: 17 attempts
from inside the worker's container, the worker killed, the gate killed, a deploy during a session, switched off,
the gate gone, and a deploy that forgets the second file. Nothing was left after a second, and the worker stayed
healthy each time. After the review also: a server with a full disk (the whole $5 counted, twice), and an old
proxy image (refused, $0).

Not measured yet: a real session, 30 minutes long, on the server's own processor.
