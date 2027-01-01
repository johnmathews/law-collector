"""One collecting process for `test_two_processes.py`: fetches `<base>/<name>/<n>` one after
another at the shared pace until it is stopped, or until no request may go out (exit 3). It
says `ready` just before it asks for its first turn."""

import asyncio
import itertools
import sys
from urllib.parse import urlsplit

from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from lawc.blobstore import InMemoryBlobStore
from lawc.db.session import create_session_factory
from lawc.fetch import Fetcher, HostPolicy, shared
from lawc.fetch.errors import FetchStoppedError
from lawc.fetch.pace import RUN_PATIENCE
from lawc.fetch.shared import SharedPace

shared.AFTER_OUTAGE_SECONDS = 1.0  # the tests do not wait that long


async def collect(name: str, base: str, database: str, policy: str) -> int:
    hosts = {urlsplit(base).hostname or "": HostPolicy.model_validate_json(policy)}
    sessions = create_session_factory(create_async_engine(database, poolclass=NullPool))
    pace = SharedPace(sessions, who=name, patience=RUN_PATIENCE)
    async with Fetcher(hosts, InMemoryBlobStore(), pace=pace) as fetcher:
        print("ready", flush=True)
        for n in itertools.count():
            try:
                await fetcher.fetch(f"{base}/{name}/{n}")
            except FetchStoppedError as error:
                print(f"{type(error).__name__}: {error}", flush=True)
                return 3
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(collect(*sys.argv[1:5])))
