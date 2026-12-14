"""A TCP relay on 127.0.0.1:8080 to the egress proxy's unix socket.

The runner has no network interface but loopback. The Claude Code program talks HTTP to
`ANTHROPIC_BASE_URL=http://127.0.0.1:8080`; this relay copies each connection, byte for
byte, to the proxy's socket on the session volume. It reads nothing and adds nothing:
the proxy does every check.
"""

import asyncio
import contextlib
from collections.abc import Awaitable, Callable

PROXY_SOCKET = "/run/egress/proxy.sock"
HOST = "127.0.0.1"
PORT = 8080


async def _copy(
    source: asyncio.StreamReader, target: asyncio.StreamWriter, *, half_close: bool
) -> None:
    with contextlib.suppress(ConnectionError, OSError):
        while data := await source.read(65536):
            target.write(data)
            await target.drain()
        if half_close and target.can_write_eof():
            target.write_eof()


def handler(
    socket_path: str,
) -> Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]]:
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            up_reader, up_writer = await asyncio.open_unix_connection(socket_path)
        except OSError:
            writer.close()
            return
        upload = asyncio.create_task(_copy(reader, up_writer, half_close=True))
        try:
            await _copy(up_reader, writer, half_close=False)
        finally:
            upload.cancel()
            await asyncio.gather(upload, return_exceptions=True)
            for stream in (writer, up_writer):
                stream.close()
                with contextlib.suppress(ConnectionError, OSError):
                    await stream.wait_closed()

    return handle


async def start(
    socket_path: str = PROXY_SOCKET, host: str = HOST, port: int = PORT
) -> asyncio.Server:
    return await asyncio.start_server(handler(socket_path), host, port)
