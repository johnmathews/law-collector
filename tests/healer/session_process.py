"""One repair session with a stub sandbox in a process of its own, for `test_record.py`,
which kills it in the middle: takes two steps, says so, and then waits for ever."""

import asyncio
import sys
from pathlib import Path
from typing import Any, cast

from lawc.config import Settings
from lawc.db.session import create_engine, create_session_factory
from lawc.healer.budget import AgentBudget
from lawc.healer.sandbox import Sandbox, SessionRequest, run_budgeted_session


class Waits:
    """Stands in for the sandbox."""

    class config:  # noqa: N801 - read as an attribute
        model = "claude-opus-5-5"

    async def run(self, request: SessionRequest, tools: Any, *, on_step: Any = None) -> Any:
        on_step({"kind": "text", "text": "I start with the incident file."})
        on_step({"kind": "tool_use", "name": "Read", "input": {"file_path": "/bundle/a.xml"}})
        print("working", flush=True)
        await asyncio.sleep(3600)


async def main(database: str, bundle: str) -> None:
    settings = Settings(_env_file=None, env="local", database_url=database, healer_enabled=True)
    budget = AgentBudget.from_settings(settings, create_session_factory(create_engine(settings)))
    await run_budgeted_session(
        SessionRequest("nl_bwb", Path(bundle), "Fix it.", session_key="killed", attempt=1),
        cast("Any", None),
        settings=settings,
        budget=budget,
        sandbox=cast("Sandbox", Waits()),
    )


if __name__ == "__main__":
    asyncio.run(main(*sys.argv[1:3]))
