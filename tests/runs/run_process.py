"""One run of a source in a process of its own, for `test_two_processes.py`: collects the
source in directory `source` through the database at `database`, and prints how it ended."""

import asyncio
import sys
from pathlib import Path

from lawc.blobstore import InMemoryBlobStore
from lawc.collectors.registry import load_source_package
from lawc.config import Settings
from lawc.db.session import create_engine, create_session_factory
from lawc.runs.service import RunEnvironment, run_source


async def run(source: str, database: str) -> None:
    engine = create_engine(Settings(env="local", database_url=database))
    env = RunEnvironment(engine, create_session_factory(engine), InMemoryBlobStore())
    outcome = await run_source(env, load_source_package(Path(source), check_key=False))
    print(f"{outcome.status}: {outcome.error}", flush=True)


if __name__ == "__main__":
    asyncio.run(run(*sys.argv[1:3]))
