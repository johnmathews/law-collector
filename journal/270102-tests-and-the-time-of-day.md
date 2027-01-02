# Tests that depended on the time of day, and two that read a real portal

Procrastinate queues a scheduled job up to ten minutes late, when a worker starts. So a test that
starts a worker just after a source's hour gets that source's daily run too.

**04:30 to 04:40 in Amsterdam: the toy source.** On 2027-01-02 a measurement on GitHub's machines
ran the database tests 53 times. All 8 runs that were going on in those minutes went wrong: three
failed, and five waited for a gate that never opens until the job's limit. #212 mended that in
`tests/runs`.

**06:30 to 06:55: the real Dutch sources.** The webhook tests build their worker with the real
`nl_bwb` and `nl_op`, and with the real transport. The same morning two of them failed on `main`
after about 525 seconds each, with 212 deliveries in place of 1: each had made a complete run
against the official repository, from GitHub's machine.

**Two mends**, in `tests/conftest.py` for every test:

1. Procrastinate's schedules are read at a fixed time, 09:03 in Amsterdam, when no source is due. A
   test checks that for every source of the product. This replaces the fixture of #212.
2. No test reaches another machine. An audit hook (`tests/guard/network_guard.py`) refuses each
   connection and name lookup outside this machine, and names the host. The test then fails, also
   when the code under test caught the error, as a run does.

**Proof**, with procrastinate's clock set, without the first mend, and with macOS refusing every
connection to another machine as a second lock:

| Clock in Amsterdam | What the guard caught |
| --- | --- |
| 06:35 and 06:50 | four tests of `tests/webhooks/test_webhook_jobs.py`, all on their way to the repository |
| 07:20 | nothing: no source that a test starts a worker with is due then |

Two of the four would have passed without a word. With both mends the whole suite passes, and the
guard refuses nothing.

**What the guard does not see:** a program that is not Python, a container, a Python started with an
environment of its own, and Postgres's C library, which connects to the local stack.
