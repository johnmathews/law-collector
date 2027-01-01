"""The real `lawc` command in a process of its own, for `test_two_processes.py`: with the
sources in directory `sources` in place of the real ones, and raw files in memory."""

import sys
from dataclasses import replace
from pathlib import Path

from lawc import cli
from lawc.blobstore import InMemoryBlobStore
from lawc.collectors.registry import Registry
from lawc.config import Settings
from lawc.runs.service import RunEnvironment

if __name__ == "__main__":
    registry = Registry.discover_dir(Path(sys.argv[1]))
    opened = cli.open_environment

    def in_memory(settings: Settings) -> RunEnvironment:
        return replace(opened(settings), blobstore=InMemoryBlobStore())

    setattr(cli, "load_registry", lambda: registry)  # noqa: B010 - mypy: not a plain assignment
    setattr(cli, "open_environment", in_memory)  # noqa: B010
    sys.exit(cli.main(sys.argv[2:]))
