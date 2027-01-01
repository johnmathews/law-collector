#!/usr/bin/env python3
"""Deploy a published build: point `latest` of the three images at one commit's build.

`.github/workflows/deploy.yml` runs this. The home server's What's Up Docker watches the
app image's `latest`, so moving that tag is the deploy (docs/operations.md section 2).

- Without `--sha`, the commit is the one the app image's `main` tag was built from.
- The commit must be on `main`: a build of a branch is never deployed.
- All three images must have that commit's `sha-<short sha>` tag, and say in their labels that
  they were built from it, before any tag moves. So the app never goes out beside another
  commit's repair agent. The tags then move to the digests that were checked.
- The app image moves last, because that is the one the home server watches.

Usage:

    python3 scripts/move_latest.py [--sha SHA] [--dry-run]

It needs `docker buildx`, a clone with the full history of `origin/main` and, unless `--dry-run`,
a login to ghcr.io that may write. It runs on the runner's own Python, so it uses the standard
library only.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections.abc import Sequence

APP = "ghcr.io/johnmathews/law-collector"
# In the order their tags move.
IMAGES = (f"{APP}-egress-proxy", f"{APP}-agent-runner", APP)
COMPARE = "https://github.com/johnmathews/law-collector/compare"
MAIN = "origin/main"
REVISION = "org.opencontainers.image.revision"

_SHA = re.compile(r"[0-9a-f]{7,40}")
_SHORT = 7  # the length release.yml's `type=sha,format=short` gives


class DeployError(Exception):
    """Why nothing (or not everything) was deployed, in words for the person who asked."""


def _imagetools(*args: str) -> str:
    done = subprocess.run(  # noqa: S603  (a fixed command; the tags are built from a checked sha)
        ["docker", "buildx", "imagetools", *args],  # noqa: S607  (docker from PATH)
        capture_output=True,
        text=True,
    )
    if done.returncode != 0:
        raise DeployError(done.stderr.strip() or f"docker exited with {done.returncode}")
    return done.stdout


def _git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603  (fixed git subcommands; the sha is checked first)
        ["git", *args],  # noqa: S607  (git from PATH)
        capture_output=True,
        text=True,
    )


def commit_on_main(sha: str) -> str:
    """The full sha of a commit, which must be on `main`."""
    found = _git("rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}")
    full = found.stdout.strip()
    if found.returncode != 0 or _git("merge-base", "--is-ancestor", full, MAIN).returncode != 0:
        raise DeployError(f"{sha} is not one commit on main, so it was not deployed")
    return full


def digest(ref: str) -> str:
    """The digest a tag points to."""
    return str(json.loads(_imagetools("inspect", ref, "--format", "{{json .Manifest}}"))["digest"])


def revision(ref: str) -> str:
    """The commit an image was built from, which release.yml writes in its labels."""
    platforms = json.loads(_imagetools("inspect", ref, "--format", "{{json .Image}}"))
    found = str((platforms["linux/amd64"]["config"].get("Labels") or {}).get(REVISION, ""))
    if not _SHA.fullmatch(found):
        raise DeployError(f"{ref} does not say which commit it was built from")
    return found


def deploy(sha: str, *, dry_run: bool) -> list[str]:
    """Move `latest` to `sha`'s build, or to the newest one; returns the lines to report."""
    sha = sha.strip().lower()
    if sha and not _SHA.fullmatch(sha):
        raise DeployError(f"{sha!r} is not a commit: give 7 to 40 characters of its sha")
    commit = commit_on_main(sha or revision(f"{APP}:main"))
    short = commit[:_SHORT]

    builds: dict[str, str] = {}
    for image in IMAGES:
        try:
            builds[image] = digest(f"{image}:sha-{short}")
            built_from = revision(f"{image}@{builds[image]}")
        except DeployError as error:
            raise DeployError(
                f"no usable build of {short} for {image}, so nothing was deployed. Its release "
                "may still be running; a docs-only commit, or one whose release was cancelled, "
                f"has no build. Docker said: {error}"
            ) from error
        if built_from != commit:
            raise DeployError(f"{image}:sha-{short} was built from {built_from}, not {commit}")

    before = revision(f"{APP}:latest")[:_SHORT]
    unchanged = digest(f"{APP}:latest") == builds[APP]
    if not dry_run:
        for image in IMAGES:
            _imagetools("create", "--tag", f"{image}:latest", f"{image}@{builds[image]}")
            if digest(f"{image}:latest") != builds[image]:
                raise DeployError(f"{image}:latest does not point to {short}; run this again")

    if unchanged:
        return [f"`latest` was already {short}: the home server has nothing new to deploy."]
    verb = "would move" if dry_run else "moved"
    return [
        f"`latest` {verb} from {before} to {short}.",
        "",
        f"What changed: {COMPARE}/{before}...{short}",
        "",
        "The home server deploys it within a few minutes and reports the outcome on Pushover.",
    ]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--sha", default="", help="the commit to deploy; empty for the newest")
    parser.add_argument("--dry-run", action="store_true", help="check and report, move nothing")
    args = parser.parse_args(argv)
    try:
        lines = deploy(args.sha, dry_run=args.dry_run)
    except DeployError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
