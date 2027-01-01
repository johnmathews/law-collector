"""An agent gate in a process of its own, for `test_gate.py`, which kills it in the middle.

The containers are the real ones, but the runner only sleeps. Arguments: the folder, the two
images, the key file and the prefix of the containers' names.
"""

import asyncio
import signal
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any

from lawc.healer.containers import ContainerConfig, Containers, SessionNames
from lawc.healer.gate import Gate
from lawc.healer.ledger import Ledger


class Sleeping(Containers):
    def runner_args(self, names: SessionNames, bundle_dir: Path, *_: Any) -> list[str]:
        return super().runner_args(names, bundle_dir, ("sleep", "600"))


async def main(folder: Path, runner: str, proxy: str, key: str, prefix: str) -> None:
    config = ContainerConfig(
        runner_image=runner,
        proxy_image=proxy,
        api_key_file=Path(key),
        model="claude-opus-5-5",
        session_cap_usd=Decimal(5),
        timeout_seconds=600,
        name_prefix=prefix,
    )
    money = Ledger(folder / "money.json", monthly_cap_usd=Decimal(50), session_cap_usd=Decimal(5))
    stop = asyncio.Event()
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stop.set)
    gate = Gate(Sleeping(config), money, folder, enabled=True)
    await gate.serve(folder / "gate.sock", stop)


if __name__ == "__main__":
    asyncio.run(main(Path(sys.argv[1]), *sys.argv[2:6]))
