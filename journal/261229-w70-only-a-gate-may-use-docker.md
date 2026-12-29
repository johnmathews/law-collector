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

## How it was checked

On a Linux Docker of its own, with the production files, the real image and no request to a model: 17 attempts
from inside the worker's container, the worker killed, the gate killed, a deploy during a session, switched off,
the gate gone, and a deploy that forgets the second file. Nothing was left after a second, and the worker stayed
healthy each time.

Not measured yet: a real session, 30 minutes long, on the server's own processor.
