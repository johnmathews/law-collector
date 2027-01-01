# A health page that fails when the database hangs

> Purpose: record how `/readyz` answers while the database does not, and what the obvious way got wrong.

## 1. Why

Postgres's disk is on the NAS since today. When the NAS is away, queries wait. `/healthz` never asks the database, so every check stayed green while every request hung.

## 2. What was measured first

A query on a server that had gone silent, with a timeout of 2 seconds around it, came back after 12 seconds. The driver tries to cancel the query, waits 5 seconds twice, then closes the connection. On a hung disk the server's process stays behind, so each check would add one.

## 3. What was decided

- **A thread nobody cancels.** The page waits for it at most 4 seconds.
- **One check at a time, on one connection that stays open.** The connection limit of the login is an hour, because giving up on a login also leaves a process behind.
- **The worker's heartbeat is part of it.** Postgres can answer from memory while its disk hangs. The price: the page is also red while the worker is down, so an alert needs a delay.
- **`/healthz` stays as it was.** Compose restarts what it calls unhealthy, and restarting the API does not mend a disk.

## 4. How it was checked

- The real driver through a proxy that goes silent, and a check that blocks for ever.
- A throwaway Postgres frozen for 40 seconds (`docker pause`), 10 clients: 1,760 answers, all 503, the slowest after 4.01 seconds, one thread, one server session. Ready again at once.
- **The first shutdown test proved nothing.** It passed with an ordinary thread too, because uvicorn ends by raising SIGTERM again. In the image Python is process 1, where the kernel ignores that signal and Python joins its threads. The test imitates that now, and fails with an ordinary thread.
- Not checked: a disk that really hangs under Postgres.
