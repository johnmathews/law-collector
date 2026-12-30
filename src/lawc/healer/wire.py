"""The messages between the worker and the agent gate, on a unix socket (ADR-0021).

A message is one byte that says what it is, four bytes for its length, and that many bytes.
Only plain files can be sent: there is no way to write a link, a device or an owner.
"""

import asyncio
import json
import os
import re
import struct
from collections.abc import Mapping
from pathlib import Path, PurePosixPath
from typing import Any

# From the worker.
REQUEST = b"Q"  # JSON: what it asks for, first
FILE = b"F"  # JSON: a file's path and size; its bytes follow
DATA = b"D"  # bytes of that file
FILES_END = b"Z"
INPUT = b"I"  # bytes for the runner's standard input
STOP = b"X"  # end the session now, and say what it cost
# From the gate.
EVENT = b"J"  # JSON: accepted, refused, started, ended
OUTPUT = b"O"  # bytes of the container's standard output

MAX_PAYLOAD = 256 * 1024
MAX_FILES_BYTES = 65 * 1024 * 1024  # a bundle holds 64 MiB at most, and its index on top
# Files and folders together; a real bundle has about 300. Each takes some of the kernel's memory,
# also when it is empty, and 14,000 got the gate killed at its 128 MB on a server without swap.
MAX_FILES = 2_000
MAX_PATH = 400
MAX_DEPTH = 24
_HEAD = struct.Struct("!cI")
_PART = re.compile(r"[A-Za-z0-9_.@+=~-][A-Za-z0-9_.@+=~ -]{0,199}")


class WireError(RuntimeError):
    """The other side sent something that is not in the protocol."""


async def send(writer: asyncio.StreamWriter, kind: bytes, payload: bytes = b"") -> None:
    """Send `payload`, in as many messages as it needs, and wait until there is room."""
    view = memoryview(payload)
    while True:
        part = view[:MAX_PAYLOAD]
        writer.write(_HEAD.pack(kind, len(part)))
        writer.write(part)
        await writer.drain()
        view = view[MAX_PAYLOAD:]
        if not view:
            return


async def send_json(writer: asyncio.StreamWriter, kind: bytes, message: Mapping[str, Any]) -> None:
    payload = json.dumps(message).encode()
    if len(payload) > MAX_PAYLOAD:
        msg = f"a message of {len(payload)} bytes is too long"
        raise WireError(msg)
    await send(writer, kind, payload)


async def receive(reader: asyncio.StreamReader) -> tuple[bytes, bytes] | None:
    """The next message, or None when the other side has closed the connection."""
    try:
        head = await reader.readexactly(_HEAD.size)
        kind, length = _HEAD.unpack(head)
        if length > MAX_PAYLOAD:
            msg = f"a message of {length} bytes is too long"
            raise WireError(msg)
        return kind, await reader.readexactly(length)
    except asyncio.IncompleteReadError as cut:
        if cut.partial:
            msg = "the connection ended in the middle of a message"
            raise WireError(msg) from None
        return None
    except ConnectionError:
        return None


def as_object(payload: bytes) -> dict[str, Any]:
    try:
        message = json.loads(payload)
    except (ValueError, RecursionError):
        message = None
    if not isinstance(message, dict):
        msg = "a message is not a JSON object"
        raise WireError(msg)
    return message


# --- files ----------------------------------------------------------------------- #


def safe_path(text: object) -> PurePosixPath:
    """`text` as a path inside a folder, or WireError: no `..`, nothing absolute, no odd
    characters, and not too long or deep."""
    if isinstance(text, str) and 0 < len(text) <= MAX_PATH:
        parts = text.split("/")
        if len(parts) <= MAX_DEPTH and all(
            _PART.fullmatch(part) and part not in {".", ".."} for part in parts
        ):
            return PurePosixPath(*parts)
    msg = f"not a path inside the folder: {str(text)[:80]!r}"
    raise WireError(msg)


async def send_files(writer: asyncio.StreamWriter, root: Path) -> None:
    """Send every file under `root`. A link is an error: none belongs there."""

    def listed() -> list[Path]:
        found = []
        for folder, folders, names in os.walk(root):
            for name in sorted([*folders, *names]):
                path = Path(folder, name)
                if path.is_symlink() or not (path.is_file() or path.is_dir()):
                    msg = f"{path.relative_to(root)} is not a plain file"
                    raise WireError(msg)
                if path.is_file():
                    found.append(path)
        return found

    for path in await asyncio.to_thread(listed):
        data = await asyncio.to_thread(path.read_bytes)
        relative = str(safe_path(path.relative_to(root).as_posix()))
        await send_json(writer, FILE, {"path": relative, "size": len(data)})
        if data:
            await send(writer, DATA, data)
    await send(writer, FILES_END)


async def receive_files(
    reader: asyncio.StreamReader,
    root: Path,
    *,
    max_bytes: int = MAX_FILES_BYTES,
    max_files: int = MAX_FILES,
) -> None:
    """Write the files that come in under `root`, a new folder that only this call writes.

    Every file is created anew, so a repeated name is an error, and so is a file where a
    folder is. Folders are 0755 and files 0644: the containers read them as another user.
    """
    root.mkdir(mode=0o755)
    total = count = 0
    folders = {PurePosixPath(".")}
    while True:
        kind, payload = await _expect(reader, FILE, FILES_END)
        if kind == FILES_END:
            return
        header = as_object(payload)
        path, size = safe_path(header.get("path")), header.get("size")
        if set(header) != {"path", "size"} or type(size) is not int or size < 0:
            msg = "a file without a valid path and size"
            raise WireError(msg)
        new = set(path.parents) - folders
        folders |= new
        count += 1 + len(new)
        if count > max_files:
            msg = f"more than {max_files} files and folders"
            raise WireError(msg)
        total += size
        if total > max_bytes:
            msg = f"the files are larger than {max_bytes} bytes"
            raise WireError(msg)
        target = root / path
        try:
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
            with target.open("xb") as file:
                while size > 0:
                    _, data = await _expect(reader, DATA)
                    size -= len(data)
                    if size < 0 or not data:
                        msg = f"{path} does not have the size that was announced"
                        raise WireError(msg)
                    file.write(data)
            target.chmod(0o644)
        except (FileExistsError, NotADirectoryError):
            msg = f"{path} is there twice"
            raise WireError(msg) from None


async def _expect(reader: asyncio.StreamReader, *kinds: bytes) -> tuple[bytes, bytes]:
    message = await receive(reader)
    if message is None:
        msg = "the connection ended before the last file"
        raise WireError(msg)
    if message[0] not in kinds:
        msg = f"unexpected message {message[0]!r}"
        raise WireError(msg)
    return message
