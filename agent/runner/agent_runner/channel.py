"""The runner's end of the tool channel: JSON lines on standard input and output.

The host writes the start message and answers calls on the runner's standard input; the
runner writes calls, events and its result on standard output. Everything else the runner
or the Claude Code program would print goes to standard error: `Channel.open` keeps the
real standard output for the protocol and points file descriptor 1 at standard error. The
protocol descriptors are not inherited by child processes.
"""

import asyncio
import itertools
import json
import os
import sys
from typing import Any

MAX_LINE = 8 * 1024 * 1024
CALL_TIMEOUT = 300.0


class ChannelError(RuntimeError):
    """The host broke the protocol or went away."""


class Channel:
    def __init__(self, out_fd: int, reader: asyncio.StreamReader) -> None:
        self._out = out_fd
        self._reader = reader
        self._ids = itertools.count(1)
        self._pending: dict[str, asyncio.Future[tuple[bool, str]]] = {}

    @classmethod
    async def open(cls) -> "Channel":
        sys.stdout.flush()
        out_fd = os.dup(1)  # not inheritable (PEP 446)
        os.dup2(2, 1)
        os.set_inheritable(0, False)
        loop = asyncio.get_running_loop()
        reader = asyncio.StreamReader(limit=MAX_LINE)
        await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
        return cls(out_fd, reader)

    def send(self, message: dict[str, Any]) -> None:
        data = json.dumps(message, ensure_ascii=False).encode("utf-8") + b"\n"
        view = memoryview(data)
        while view:
            written = os.write(self._out, view)
            view = view[written:]

    async def read_message(self) -> dict[str, Any]:
        try:
            line = await self._reader.readuntil(b"\n")
        except asyncio.IncompleteReadError as error:
            raise ChannelError("the host closed the channel") from error
        message = json.loads(line)
        if not isinstance(message, dict):
            raise ChannelError("the host sent a line that is not a JSON object")
        return message

    async def pump(self) -> None:
        """Deliver the host's replies to the calls waiting for them, until it closes."""
        try:
            while True:
                message = await self.read_message()
                if message.get("type") != "reply":
                    continue
                future = self._pending.pop(str(message.get("id")), None)
                if future is not None and not future.done():
                    future.set_result((bool(message.get("ok")), str(message.get("text", ""))))
        except (ChannelError, ValueError) as error:
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(ChannelError(str(error)))

    async def call(self, tool: str, payload: dict[str, Any]) -> tuple[bool, str]:
        """Ask the host to run a tool; returns (ok, text)."""
        call_id = str(next(self._ids))
        future: asyncio.Future[tuple[bool, str]] = asyncio.get_running_loop().create_future()
        self._pending[call_id] = future
        self.send({"type": "call", "id": call_id, "tool": tool, "input": payload})
        try:
            return await asyncio.wait_for(future, CALL_TIMEOUT)
        except TimeoutError:
            return False, f"the host did not answer {tool} within {CALL_TIMEOUT:g} s"
        except ChannelError as error:
            return False, f"the host channel failed: {error}"
        finally:
            self._pending.pop(call_id, None)

    def event(self, event: dict[str, Any]) -> None:
        self.send({"type": "event", "event": event})
