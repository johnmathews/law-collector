# ADR-0023: Merging to main builds the images, and a deploy is a step of its own

**Status:** Accepted. **Date:** 2027-01-01. **Deciders:** the owner.

> Purpose
>
> Records why a merge to `main` no longer deploys by itself, and how a deploy starts. How to do it
> is in [operations §2](../operations.md#2-deploying-and-upgrading).

## 1. Context

`release.yml` moved the `latest` tag on every merge that changed code, and the home server's What's Up
Docker deploys `latest` within minutes. So every merge restarted the worker.

A run inside the worker starts again after a restart. While sources are added and their history is
collected, runs take hours or days, and several pull requests merge each day. Work had to wait
unmerged, or a backfill lost its progress.

## 2. Decision

**A merge publishes the images as `main` and `sha-<short sha>`. Only a deploy moves `latest`.**

- **The repository variable `AUTO_DEPLOY` is the switch.** Only the value `true` lets a merge move
  `latest`. It is `false` from 2027-01-01, while the large backfills run, and the owner decides when it
  goes back.
- **`deploy.yml` deploys on request:** the newest build of `main`, or one commit's. It moves all
  three images to the same commit, or none.
- **What's Up Docker stays the only deployer.** Its script still checks Garage and the deploy files, and
  runs the migration first. Nothing changes on the home server.

The owner's usual rule is that a merge deploys (Golden Path DO-07, 2027-01-01), except where the owner
wants to start each deploy. That exception applies here for now.

## 3. Alternatives

| Alternative | Why not |
| --- | --- |
| Pause What's Up Docker for each backfill | an Ansible run on the home server to pause, and one to resume |
| `[skip ci]` in the merge commit | skips the checks on `main` too, and the next merge deploys the change anyway |
| Deploy on a version tag | a version to choose for each deploy, and no way back to automatic deploys |
| Run every backfill in a container of its own | already possible, and still advised for the longest. Scheduled runs would still restart |

## 4. Consequences

- A merged fix is not live until someone deploys, the repair agent's fixes included.
- One deploy can carry several merges and their migrations, so a failure takes longer to trace. The
  deploy's summary links to the changes it carries.
- "Merged" no longer means "live". A status report has to check both.
