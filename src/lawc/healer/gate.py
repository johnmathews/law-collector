"""The agent gate: the only process with access to Docker (ADR-0021).

It runs as `python -m lawc.healer.gate`, in a container without a network, and listens on a
unix socket that it shares with the worker. The worker can ask for two things:

- `repair`: start a session's egress proxy and runner with the files that follow, and pass the
  lines between the runner and the worker;
- `replay`: parse a source's fixtures with the files that follow, and pass the output.

Images, rights, network, folders, limits, the model and the caps come from the gate's own code
and settings; a request cannot name any of them. The gate runs one request at a time, counts
the month's money itself (`lawc.healer.ledger`) and removes every container at the end: when
the session is over, when its time is up, when the worker is gone and when the gate stops. At
its start, and every minute that it has nothing to do, it removes what an earlier one left.

It passes on what the agent writes and does not read it. Whoever controls this process
controls the machine, so it stays small: no database, no HTTP client, no collector code.
"""

import asyncio
import contextlib
import fcntl
import logging
import os
import shutil
import signal
import socket as socketlib
import sys
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from lawc.config import GateSettings
from lawc.healer import wire
from lawc.healer.containers import (
    NONCE,
    SESSION_KEY,
    SOURCE_KEY,
    ContainerConfig,
    Containers,
    SandboxConfigError,
    SandboxError,
    SessionNames,
    end,
    pipes,
    surely,
    tail,
)
from lawc.healer.ledger import Ledger, LedgerError, MonthSpentError
from lawc.logging import configure_logging

log = logging.getLogger(__name__)

MAX_CONNECTIONS = 16
ASK_SECONDS = 10.0  # for the request itself
FILES_SECONDS = 120.0
REPLAY_SECONDS = 600.0
SWEEP_SECONDS = 60.0
CLOSE_SECONDS = 2.0  # for what a connection has not read yet


class RefusedError(RuntimeError):
    """The gate does not do what was asked. Its text goes to the worker."""


@dataclass(frozen=True)
class Ask:
    """A request that passed the checks."""

    what: str
    key: str
    source_key: str = ""
    nonce: str = ""


def read_ask(message: tuple[bytes, bytes]) -> Ask:
    """The request, or RefusedError: exactly the fields it needs, each in its own form."""
    kind, payload = message
    if kind != wire.REQUEST:
        msg = "the first message is not a request"
        raise RefusedError(msg)
    asked = wire.as_object(payload)
    forms = {
        "repair": {"session_key": SESSION_KEY},
        "replay": {"session_key": SESSION_KEY, "source_key": SOURCE_KEY, "nonce": NONCE},
    }
    what = asked.pop("ask", None)
    form = forms.get(what) if isinstance(what, str) else None
    if not isinstance(what, str) or form is None:
        msg = f"the gate only does repair and replay, not {str(what)[:40]!r}"
        raise RefusedError(msg)
    if set(asked) != set(form):
        msg = f"{what} takes {', '.join(form)} and nothing else"
        raise RefusedError(msg)
    for name, pattern in form.items():
        if not isinstance(asked[name], str) or not pattern.fullmatch(asked[name]):
            msg = f"{what}: {name} is not valid"
            raise RefusedError(msg)
    return Ask(what, asked["session_key"], asked.get("source_key", ""), asked.get("nonce", ""))


@dataclass(frozen=True)
class Outcome:
    """How a container's run ended."""

    exit_code: int | None = None
    stderr: str = ""
    timed_out: bool = False
    error: str | None = None


class Gate:
    """Answers the worker's requests, one at a time."""

    def __init__(
        self,
        containers: Containers,
        ledger: Ledger,
        folder: Path,
        *,
        enabled: bool,
        replay_seconds: float = REPLAY_SECONDS,
        sweep_seconds: float = SWEEP_SECONDS,
    ) -> None:
        self.containers = containers
        self.ledger = ledger
        self.files = folder / "files"
        self.enabled = enabled
        self.replay_seconds = replay_seconds
        self.sweep_seconds = sweep_seconds
        self._working = False
        self._trouble: str | None = "the gate has not looked at Docker yet"
        self._docker = asyncio.Lock()
        self._connections: set[asyncio.Task[Any]] = set()

    # --- serving -------------------------------------------------------------------- #

    async def serve(self, socket: Path, stop: asyncio.Event) -> None:
        """Clean up, then answer on `socket` until `stop` is set. A session that runs then is
        ended, counted and removed first."""
        await self._sweep_if_free()
        server = await asyncio.start_unix_server(self._connected, sock=_listen_at(socket))
        log.info("agent gate listening", extra={"enabled": self.enabled})
        sweeping = asyncio.create_task(self._keep_sweeping())
        try:
            await stop.wait()
        finally:
            server.close()
            sweeping.cancel()
            for connection in self._connections:
                connection.cancel()
            await asyncio.gather(sweeping, *self._connections, return_exceptions=True)
            log.info("agent gate stopped")

    async def _connected(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if (task := asyncio.current_task()) is None:
            return  # not possible: asyncio runs this as a task
        if len(self._connections) >= MAX_CONNECTIONS:
            writer.close()  # each may hold a message in memory, and the gate has 128 MB
            return
        self._connections.add(task)
        try:
            await self._answer(reader, writer)
        except ConnectionError:
            log.info("the worker closed its connection to the gate")
        except Exception:
            log.exception("a request to the agent gate failed")
        finally:
            try:
                await _hang_up(writer)
            finally:
                self._connections.discard(task)

    async def _answer(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            async with asyncio.timeout(ASK_SECONDS):
                message = await wire.receive(reader)
            if message is None:
                return  # it only looked whether the gate is there
            ask = read_ask(message)
            self._may(ask)
            self._working = True  # nothing waits between the check and this
        except (RefusedError, wire.WireError, TimeoutError) as error:
            await self._refuse(writer, str(error) or "no request came")
            return
        refused, ended = None, {}
        try:
            async with self._docker:
                ended = await self._work(ask, reader, writer)
        except (RefusedError, wire.WireError) as error:
            refused = str(error)
        finally:
            # `_work` has removed and counted everything. Free before the answer goes out: the
            # worker may ask again at once, and one that does not hang up holds up nobody.
            self._working = False
        if refused is None:
            await self._say(writer, {"event": "ended", **ended})
            return
        await self._refuse(writer, refused)
        # The worker may still be sending: closing now could lose it the answer.
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(ASK_SECONDS):
                while await reader.read(65536):
                    pass

    async def _say(self, writer: asyncio.StreamWriter, message: dict[str, Any]) -> None:
        """Tell the worker; one that does not listen is taken for gone."""
        try:
            async with asyncio.timeout(ASK_SECONDS):
                await wire.send_json(writer, wire.EVENT, message)
        except TimeoutError:
            msg = "the worker does not read"
            raise ConnectionError(msg) from None

    async def _refuse(self, writer: asyncio.StreamWriter, why: str) -> None:
        log.warning("the agent gate refused a request: %s", why[:300])
        await self._say(writer, {"event": "refused", "why": why[:1000]})

    def _may(self, ask: Ask) -> None:
        """RefusedError unless this may start now."""
        why = None
        if not self.enabled:
            why = "the repair agent is switched off (LAWC_HEALER_ENABLED=false)"
        elif self._working:
            why = "another session is running"
        elif self._trouble is not None:
            why = f"the gate cannot start containers: {self._trouble}"
        elif ask.what == "repair":
            try:
                self.ledger.check()
            except (LedgerError, MonthSpentError) as error:
                why = str(error)
        if why is not None:
            raise RefusedError(why)

    # --- one request ---------------------------------------------------------------- #

    async def _work(
        self, ask: Ask, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> dict[str, Any]:
        names = self.containers.names(ask.key)
        extra = {"session_key": ask.key, "ask": ask.what}
        folder = self.files / ask.key
        outcome, held, ran = Outcome(), False, False
        await self._say(writer, {"event": "accepted"})
        try:
            await self._receive(reader, folder)
            log.info("the agent gate starts containers", extra=extra)
            if ask.what == "repair":
                await self.containers.check_images()  # before "started"
                self._hold(ask.key)
                held = True
                await self.containers.start_proxy(names)
                args = self.containers.runner_args(names, folder)
                seconds = self.containers.config.timeout_seconds
            else:
                seconds = self.replay_seconds
                args = self.containers.replay_args(
                    names, ask.source_key, folder, ask.nonce, seconds
                )
            await self._say(writer, {"event": "started"})
            ran = True
            outcome = await self._run(args, reader, writer, seconds)
        except SandboxError as error:
            if not ran:  # nothing was spent, and the incident keeps its attempt
                raise RefusedError(str(error)) from None
            outcome = Outcome(error=str(error)[:2000])
        finally:
            closed = await surely(self._close(names, held=held, ran=ran))
        log.info(
            "the agent gate removed the containers",
            extra={**extra, "exit_code": outcome.exit_code, "timed_out": outcome.timed_out},
        )
        return {
            "exit_code": outcome.exit_code,
            "stderr": outcome.stderr,
            "timed_out": outcome.timed_out,
            "error": outcome.error,
            **closed,
        }

    async def _receive(self, reader: asyncio.StreamReader, folder: Path) -> None:
        try:
            self.files.mkdir(mode=0o700, exist_ok=True)
            async with asyncio.timeout(FILES_SECONDS):
                await wire.receive_files(reader, folder)
        except TimeoutError:
            msg = f"the files did not come within {FILES_SECONDS:g} s"
            raise RefusedError(msg) from None
        except OSError as error:
            msg = f"the gate cannot keep the files: {error.strerror}"
            raise RefusedError(msg) from None

    def _hold(self, key: str) -> None:
        try:
            self.ledger.hold(key)
        except (LedgerError, MonthSpentError) as error:
            raise RefusedError(str(error)) from None

    async def _run(
        self,
        args: list[str],
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        seconds: float,
    ) -> Outcome:
        """Run a container and pass its input and output on, until it ends, `seconds` are
        over, or the worker says stop or is gone."""
        process = await self.containers.docker.start(args)
        errors = asyncio.create_task(tail(process.stderr))
        try:
            await self.containers.made(args, process)
        except BaseException:
            await end(process, process.stdout)
            raise
        running = asyncio.create_task(_output(process, writer))
        asked = asyncio.create_task(_input(process, reader))
        timed_out, error = False, None
        try:
            async with asyncio.timeout(seconds):
                await asyncio.wait({running, asked}, return_when=asyncio.FIRST_COMPLETED)
        except TimeoutError:
            timed_out = True
        finally:
            for task in (running, asked):
                task.cancel()
            results = await asyncio.gather(running, asked, return_exceptions=True)
            code = process.returncode
            await end(process, process.stdout)
        for result in results:
            if isinstance(result, wire.WireError):
                error = str(result)
        try:
            text = await asyncio.wait_for(errors, 5)
        except TimeoutError:
            text = ""
        return Outcome(code, text, timed_out, error)

    async def _close(self, names: SessionNames, *, held: bool, ran: bool) -> dict[str, Any]:
        """End the session's containers, count what it cost, and remove everything of it. Only
        the request that `held` the money may count it: another one with the same key ran
        nothing, and would turn an open hold into $0."""
        spent, use = None, None
        try:
            ended = await self.containers.halt(names)  # first: nothing may be spent after it
            if held:
                spent, use = await self._settle(names, ran=ran, ended=ended)
        finally:
            # Always: the proxy holds the key, and the volume its socket.
            await self.containers.remove(names)
            await asyncio.to_thread(shutil.rmtree, self.files / names.key, True)
        try:
            if names.key in await self.containers.leftovers():
                self._trouble = f"the containers of session {names.key} are still there"
        except SandboxError as error:
            self._trouble = str(error)
        month = None
        with contextlib.suppress(LedgerError):
            month = str(self.ledger.month_usd())
        return {"spent_usd": spent, "use": use, "month_usd": month}

    async def _settle(
        self, names: SessionNames, *, ended: bool, ran: bool = True
    ) -> tuple[str | None, dict[str, int] | None]:
        """Count a session's money, when it held any. The count comes before the log goes.

        Without a runner nothing can have been spent: only the runner reaches the proxy. When
        a container may still run (not `ended`), or the proxy did not say what it cost, the
        whole hold counts, here and in the worker."""
        spent: Decimal | None = None
        use = None
        try:
            if names.key not in self.ledger.held():
                return None, None
            if not ran:
                spent = Decimal(0)
            elif ended:
                spent, use = await self.containers.account(names)
            if spent is None:
                log.error(
                    "the cost of a repair session is not known: all that it held counts",
                    extra={"session_key": names.key, "containers_ended": ended},
                )
            self.ledger.settle(names.key, spent)
        except LedgerError as error:
            # What it held stays on the disk and counts. No session starts until a sweep has
            # counted it in full.
            log.error("the agent gate could not count a session: %s", error)
            self._trouble = str(error)
        return str(spent) if spent is not None else None, use

    # --- what an earlier gate left ---------------------------------------------------- #

    async def sweep(self) -> None:
        """Remove every container and volume of this gate, and count what they cost."""
        for key in await self.containers.leftovers():
            log.warning("the agent gate removes what was left", extra={"session_key": key})
            names = self.containers.names(key)
            ended = await self.containers.halt(names)
            try:
                await self._settle(names, ended=ended)
            finally:
                await self.containers.remove(names)
        try:
            for key in self.ledger.held():  # its containers are gone, and the log with them
                self.ledger.settle(key, None)
        except LedgerError as error:
            log.error("%s", error)
        await asyncio.to_thread(shutil.rmtree, self.files, True)
        if left := await self.containers.leftovers():
            msg = f"the containers of {len(left)} sessions cannot be removed"
            raise SandboxError(msg)

    async def _sweep_if_free(self) -> None:
        if self._working:
            return
        async with self._docker:
            try:
                await self.sweep()
            except SandboxError as error:
                if self._trouble != str(error):
                    log.error("the agent gate cannot use Docker: %s", error)
                self._trouble = str(error)
            else:
                self._trouble = None

    async def _keep_sweeping(self) -> None:
        while True:
            await asyncio.sleep(self.sweep_seconds)
            try:
                await self._sweep_if_free()
            except Exception:
                log.exception("the agent gate could not clean up; it tries again")


def _listen_at(path: Path) -> socketlib.socket:
    """A socket for the gate's user and group only, from its first moment. The umask counts for
    the whole process, so nothing else may run while it is changed: no `await` in here."""
    path.unlink(missing_ok=True)  # an earlier gate's; `run_gate` holds the lock
    sock = socketlib.socket(socketlib.AF_UNIX, socketlib.SOCK_STREAM)
    before = os.umask(0o117)
    try:
        sock.bind(str(path))
    except OSError:
        sock.close()
        raise
    finally:
        os.umask(before)
    return sock


async def _hang_up(writer: asyncio.StreamWriter) -> None:
    """Close a connection. What the other side does not read in time is thrown away: it would
    stay in memory for as long as that side is open."""
    writer.close()
    try:
        async with asyncio.timeout(CLOSE_SECONDS):
            await writer.wait_closed()
    except (TimeoutError, OSError):
        pass
    finally:
        writer.transport.abort()


async def _output(process: asyncio.subprocess.Process, writer: asyncio.StreamWriter) -> None:
    """Pass on what the container prints, and wait until it has ended."""
    _, stdout = pipes(process)
    while chunk := await stdout.read(65536):
        await wire.send(writer, wire.OUTPUT, chunk)
    await process.wait()


async def _input(process: asyncio.subprocess.Process, reader: asyncio.StreamReader) -> None:
    """Pass on what the worker sends, until it says stop or is gone."""
    stdin, _ = pipes(process)
    while (message := await wire.receive(reader)) is not None:
        kind, payload = message
        if kind == wire.STOP:
            return
        if kind != wire.INPUT:
            msg = f"unexpected message {kind!r}"
            raise wire.WireError(msg)
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):  # it has ended
            stdin.write(payload)
            await stdin.drain()


# --- the process --------------------------------------------------------------------- #


def gate_from_settings(settings: GateSettings) -> Gate:
    folder = Path(settings.healer_gate_dir)
    if not settings.healer_gate_dir or not folder.is_absolute() or not folder.is_dir():
        msg = (
            "LAWC_HEALER_GATE_DIR must be a folder of the gate's own, at the same absolute path "
            f"here and on the Docker host; got {settings.healer_gate_dir!r}"
        )
        raise SandboxConfigError(msg)
    return Gate(
        Containers(ContainerConfig.from_settings(settings)),
        Ledger(
            folder / "money.json",
            monthly_cap_usd=settings.healer_monthly_cap_usd,
            session_cap_usd=settings.healer_session_cap_usd,
        ),
        folder,
        enabled=settings.healer_enabled,
    )


async def run_gate(settings: GateSettings) -> None:
    """Serve until SIGTERM or SIGINT."""
    gate = gate_from_settings(settings)
    stop = asyncio.Event()
    with Path(settings.healer_gate_dir, "lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            msg = "another agent gate uses this folder"
            raise SandboxConfigError(msg) from None
        for name in (signal.SIGTERM, signal.SIGINT):
            asyncio.get_running_loop().add_signal_handler(name, stop.set)
        await gate.serve(Path(settings.healer_gate_socket), stop)


def main() -> int:
    settings = GateSettings()
    configure_logging(settings.log_level)
    try:
        asyncio.run(run_gate(settings))
    except (SandboxConfigError, OSError) as error:
        log.error("the agent gate does not start: %s", error)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
