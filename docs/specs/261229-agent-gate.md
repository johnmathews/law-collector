# The agent gate: how the repair agent gets its containers

**Status:** active; the agent is switched off. **Last updated:** 2026-12-30. **Last verified:** 2026-12-30 ([the gate's tests](../../tests/healer/test_gate.py), [the two files](../../tests/deploy/test_compose_agent_gate.py)). **Covers:** `src/lawc/healer/gate.py`, `src/lawc/healer/containers.py`, `src/lawc/healer/ledger.py`, `src/lawc/healer/wire.py`, `deploy/compose.agent-gate.yml`. **Supersedes:** none.

> Purpose
>
> The design behind [ADR-0021](../adr/0021-agent-gate.md): how a repair session starts containers on
> the server without giving the worker access to Docker, what the gate decides by itself, and what happens when something fails. How a session works
> inside its containers is in [the repair agent](../repair-agent.md).

## 1. The idea

The **agent gate** is a small service, and the only one with access to Docker. The worker can ask it
for two things.

```text
worker -- "repair", "replay" --> agent gate -- fixed commands --> Docker --> runner + egress proxy
          (a socket file)
```

| The worker asks | It sends | The gate |
| --- | --- | --- |
| `repair` | a session key and the files, then the start message | starts the proxy and the runner, passes lines between runner and worker, and removes both at the end |
| `replay` | a session key, a source's name, a random marker and the patched files | runs the patch's replay in a closed container and returns its output |

Closing the connection ends the session. The messages are in `lawc.healer.wire`.

## 2. What the gate decides by itself

- **The containers.** Image, rights, network, limits and folders are in the gate's code and settings
  (`lawc.healer.containers`). A request with any other field is refused.
- **The money.** The cap of a session, the model and the path of the key's file are the gate's
  settings. The gate cannot read that file: only the proxy's user can.
- **The files.** At most 65 MiB, and at most 2,000 files and folders together: a real bundle has about 300, and an
  empty one takes memory too. They are unpacked in a folder of the gate's own. Links and paths that lead out of
  it are refused.
- **One at a time.** A second request is refused, and at most 16 connections may be open. One that does not
  read its answer is cut off after 2 seconds.

## 3. Two counts of the month's money

| Count | Kept in | Who can change it |
| --- | --- | --- |
| the worker's | Postgres, `agent_session` | whoever controls the worker |
| the gate's | `money.json`, in the gate's folder | the gate, and root on the server |

- **The owner sees the worker's count,** in Grafana and in `lawc agent list`.
- **Both must agree to a session,** so the higher count decides. Each sets the session's whole cap
  aside before it starts, and replaces it with what the proxy measured.
- **A cost that is not certain counts as the whole $5,** in both counts. The gate takes the cost only from the
  line that the proxy writes last, when it is stopped. Without that line, or while a container of the session
  may still run, the cost is not certain. A full disk does that: Docker then drops log lines and reports no
  error.
- **When the gate's is higher,** it refuses, and the incident says so: "no session: the agent gate
  refused: the gate's own count says $47 for this month". Grafana still shows the lower amount. That
  happens after a session whose end the gate could not count (it then counts the whole $5), or when
  somebody changed the database.
- **When the worker's is higher,** the worker does not ask. That is the usual difference: a worker that
  lost its connection to the gate does not know the cost, and counts the whole $5.
- **A count the gate cannot read means no session.** A missing file starts at zero, as on the first
  day. Correcting the count is a change to the file by hand, with the gate stopped.

A monthly limit on the key itself, in the Anthropic Console, is the lock behind both.

## 4. How a session ends

The gate kills the runner, stops the proxy, reads the proxy's last line, writes the cost down, and removes
the containers, their volume and the files. A container that is still being started is waited for first.

| What happens | What removes the containers |
| --- | --- |
| the runner ends, 30 minutes pass, or the worker is gone | the gate, at once |
| the gate is stopped, as in a deploy | the gate, before it exits |
| the gate is killed | the gate that Docker starts again, before it listens; about a minute later for a container that Docker was still making |
| the gate is killed and does not come back | the containers themselves: each ends 5 minutes after the session's limit |

The gate also looks every minute for anything left. While a container cannot be removed, or a cost
cannot be written down, it starts no session.

**The two images must match.** A proxy from before 2026-12-30 writes no last line. The gate sees that at the
start and refuses, and also refuses when one of the two images is not there. It then says that the agent's
images must be pulled. That costs nothing, and the incident keeps its attempts.

## 5. When the gate is not there

- **The worker stays healthy** and does everything else. Nothing waits for the gate.
- **`lawc_healer_state` says `no gate`,** which the dashboard shows, and the worker logs a warning once.
- **An incident keeps its two attempts.** It becomes `unhealed` with "the agent gate does not answer",
  and the next failing run of its source asks for a session again.
- **A deploy with `compose.prod.yml` only** recreates the worker without the socket and with the agent
  off. The dashboard then says "switched off". The gate keeps running, and nobody can reach it.

## 6. When something is taken over

| Taken over | What the attacker can do |
| --- | --- |
| the agent's container | no direct network, no key, at most one session's cap |
| the worker | start sessions and read their output, until the gate's own cap for the month |
| the gate | everything on the VM. So it is small, has no network and no secret, and only passes on what the agent writes |

## 7. How it runs

The gate is the law-collector image with another command, `python -m lawc.healer.gate`. It is not a
`lawc` command, so that it loads no database, HTTP or collector code. It has no `/metrics`, because it
has no network: the worker reports on it.

| Process | User | May |
| --- | --- | --- |
| worker | 10001 | connect to the gate's socket |
| gate | 10002, in the worker's group and in Docker's | use Docker; write in its folder |
| runner, proxy, replay | 10003 | nothing outside their container; the proxy reads the key |

It lives in [`deploy/compose.agent-gate.yml`](../../deploy/compose.agent-gate.yml), a second file beside
`compose.prod.yml`, so that the stack without it is unchanged. Measured on a Linux test server
(2026-12-29): 30 MB in use, 89 MB at its peak, with a limit of 128 MB.

## 8. Later

**gVisor**, an extra wall around the agent's container, would be one setting in the gate. To be tested
after the first real sessions.
