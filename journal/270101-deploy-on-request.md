# A merge no longer deploys

The owner asked to merge pull requests without redeploying, because each deploy restarts the worker and
the backfills in it. Decision: [ADR-0023](../docs/adr/0023-deploy-on-request.md).

- **The switch** is the repository variable `AUTO_DEPLOY`. The owner chose `false` for the time of the
  ramp-up and the backfills, with deploys by hand between long jobs. It was set on 2027-01-01 at 19:56 CET,
  before the change merged, so that the merge itself deploys nothing.
- **A missing variable counts as `false`.** Forgetting it costs a deploy by hand. The other way round it
  could cost days of a backfill.
- **All three images move together.** `release.yml` builds them in parallel jobs, so their `main` tags can
  name different commits for a few minutes. The deploy reads the commit from the app's image and uses
  that commit's `sha-` tag for each.
- **Not every commit has a build.** Docs-only merges build nothing, and GitHub cancels a waiting release
  when a third merge arrives: two were cancelled on 2027-01-01. So a deploy takes the newest build unless a
  commit is named.
- **Checked:** the script's dry run against the real registry, and with a throwaway local registry that
  moving a tag keeps the image's digest.
- **Who may deploy.** The owner decided the same evening that the coordinating session may start deploys:
  planned changes that passed every check, never during a long run, and telling the owner each time. Any
  other session asks first. The rule is in `CLAUDE.md`, "Shipping".

## Seen the same evening

- **Merges deploy nothing (confirmed).** Between 20:48 and 21:24 CET six merges built images. What's Up
  Docker's log on the home server shows no deploy after 20:44 CET.
- **A deploy can be refused (confirmed).** The one of 74d6a22 stopped at 20:41 CET: #166 had changed
  `deploy/compose.prod.yml`, and the home server's copy was still the old one. Nothing restarted. The new
  image went live at 20:43 CET, once the copy was changed. `docs/operations.md` §2 did not say that the
  copy comes first; now it does.
- **An audit of the docs against the workflows** found that gap, and five places that still read as if a
  merge goes live or as if every push builds an image. They are mended.

## What is deliberately not done

- `deploy.yml` does not warn when a deploy file has changed: #193.
