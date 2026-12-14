"""Runs: executing a source's collector, recording the run, scheduling and replaying it.

- `lawc.runs.service`: `run_source`, one run of one source, written to the `run` table.
- `lawc.runs.locking`: the per-source lock that keeps two runs of a source apart.
- `lawc.runs.jobs`: the procrastinate app, the run task and one periodic job per source.
- `lawc.runs.replay`: the golden replay harness (`lawc replay`, the generic test suite).

docs/collectors.md describes them.
"""
