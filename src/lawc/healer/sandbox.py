"""The repair agent's sessions, as the worker runs them: through the agent gate.

ADR-0015 records the sandbox and ADR-0021 the gate; docs/repair-agent.md explains both. The
worker has no access to Docker. It asks the gate (`lawc.healer.gate`) for a session on a unix
socket and sends the bundle along; the gate starts the containers, passes the lines between
the runner and the worker, and says at the end what the session cost.

The **tool channel** is the runner's standard input and output: one JSON object per line. The
worker answers `fetch_page` and `propose_patch` calls through a `ToolHandler` and treats every
line as hostile.

`run_budgeted_session` wraps a session in the kill switch and the budget (lawc.healer.budget).
"""

import asyncio
import contextlib
import json
import logging
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from pathlib import Path
from typing import Any, Self
from uuid import uuid4

from lawc.config import Settings
from lawc.db.models.healer import SessionEnd
from lawc.healer import wire
from lawc.healer.budget import AgentBudget, ModelUse, Reservation
from lawc.healer.containers import SESSION_KEY, SOURCE_KEY, SandboxConfigError, SandboxError
from lawc.healer.record import StepLog, saved_in_the_end, storable
from lawc.healer.tools import ToolHandler, ToolReply

__all__ = ["SandboxConfigError", "SandboxError"]  # callers need not know where they live

log = logging.getLogger(__name__)

# The largest line either side of the channel may send: a page or a diff, with room.
MAX_LINE = 8 * 1024 * 1024
MAX_CALLS = 500
MAX_EVENTS = 2000
EVENT_TEXT = 2000
EVENT_DEPTH = 50
# Added to the session's own limit, which the gate keeps: for the files, the start of the
# proxy and the cleaning up. Past it the worker takes the gate for lost.
GATE_MARGIN = 420.0
CONNECT_SECONDS = 10.0
MAX_REPLAY_OUTPUT = 64 * 1024 * 1024


class AgentDisabledError(RuntimeError):
    """The kill switch is off (`LAWC_HEALER_ENABLED=false`)."""


class GateRefusedError(SandboxError):
    """The gate did not start a session: it is not there, or it said no. Nothing was spent."""


class SessionStatus(StrEnum):
    FINISHED = "finished"  # the agent ended its turn and the runner exited cleanly
    FAILED = "failed"  # the runner, the proxy or the channel failed
    TIMEOUT = "timeout"  # the session ran past its timeout and was killed


@dataclass(frozen=True)
class SandboxConfig:
    """What the worker knows of a session. `from_settings` builds it from `LAWC_HEALER_*`. The
    gate has the same model, cap and time limit in its own settings, and those decide."""

    gate_socket: Path
    model: str
    session_cap_usd: Decimal
    max_turns: int
    timeout_seconds: float

    def __post_init__(self) -> None:
        if not self.gate_socket.is_absolute():
            msg = f"LAWC_HEALER_GATE_SOCKET must be an absolute path, got {self.gate_socket}"
            raise SandboxConfigError(msg)

    @classmethod
    def from_settings(cls, settings: Settings) -> Self:
        return cls(
            gate_socket=Path(settings.healer_gate_socket),
            model=settings.healer_model,
            session_cap_usd=settings.healer_session_cap_usd,
            max_turns=settings.healer_max_turns,
            timeout_seconds=float(settings.healer_session_timeout_seconds),
        )


@dataclass(frozen=True)
class SessionRequest:
    """One session: the source, the bundle (a folder of the worker) and the task."""

    source_key: str
    bundle_dir: Path
    prompt: str
    hosts: tuple[str, ...] = ()
    session_key: str = field(default_factory=lambda: uuid4().hex)
    # What it is for, as the record of the session says it (docs/repair-agent.md §7.1).
    incident_key: str | None = None
    attempt: int | None = None

    def __post_init__(self) -> None:
        if not SESSION_KEY.fullmatch(self.session_key):
            msg = f"invalid session key {self.session_key!r}"
            raise ValueError(msg)
        if not SOURCE_KEY.fullmatch(self.source_key):
            msg = f"invalid source key {self.source_key!r}"
            raise ValueError(msg)


@dataclass(frozen=True)
class SessionResult:
    """How a session ended. The proposal, if any, is on the `ToolHandler` (`HostTools`)."""

    session_key: str
    status: SessionStatus
    # What the proxy metered; None when its log could not be read (charge the cap).
    spent_usd: Decimal | None
    detail: str
    exit_code: int | None = None
    result: Mapping[str, Any] = field(default_factory=dict)
    transcript: tuple[Mapping[str, Any], ...] = ()
    # The calls and tokens the proxy counted; None when its log could not be read.
    use: ModelUse | None = None


StepSink = Callable[[Any], None]
"""Takes each step of a session as it comes in. It must not wait and must not fail."""


def _clip(value: Any, depth: int = 0) -> Any:
    """A transcript value with every string cut to EVENT_TEXT characters, and nothing nested
    deeper than EVENT_DEPTH."""
    if depth > EVENT_DEPTH:
        return "[cut]"
    if isinstance(value, str):
        return value if len(value) <= EVENT_TEXT else value[:EVENT_TEXT] + " [cut]"
    if isinstance(value, Mapping):
        return {str(key)[:100]: _clip(item, depth + 1) for key, item in list(value.items())[:50]}
    if isinstance(value, list):
        return [_clip(item, depth + 1) for item in value[:50]]
    if isinstance(value, bool | int | float) or value is None:
        return value
    return str(value)[:EVENT_TEXT]


class LineError(RuntimeError):
    """The runner sent something that is not a whole line of a sensible length."""


async def gate_answers(socket: Path) -> bool:
    """Whether the agent gate listens. This is a look only: the gate takes it for no request."""
    try:
        async with asyncio.timeout(CONNECT_SECONDS):
            _, writer = await asyncio.open_unix_connection(socket)
    except OSError:
        return False
    writer.close()
    return True


class GateCall:
    """One request to the agent gate: what is sent to the container, and what comes back.

    It reads only when it is asked for more, so a container that prints without end fills no
    memory here.
    """

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._reader = reader
        self._writer = writer
        self._buffer = bytearray()
        # How it ended, as the gate says it. None: it runs, or the gate went away.
        self.ended: Mapping[str, Any] | None = None

    @classmethod
    @contextlib.asynccontextmanager
    async def ask(
        cls, socket: Path, request: Mapping[str, Any], folder: Path
    ) -> "AsyncIterator[GateCall]":
        """Ask the gate for `request` with the files in `folder`, and wait until it has started.
        GateRefusedError when it does not: then nothing ran. Leaving the block ends what runs."""
        try:
            async with asyncio.timeout(CONNECT_SECONDS):
                reader, writer = await asyncio.open_unix_connection(socket)
        except OSError as error:  # TimeoutError is one
            why = error.strerror or type(error).__name__
            msg = f"the agent gate does not answer at {socket} ({why})"
            raise GateRefusedError(msg) from None
        call = cls(reader, writer)
        try:
            await call._start(request, folder)
            yield call
        finally:
            writer.close()

    async def _start(self, request: Mapping[str, Any], folder: Path) -> None:
        try:
            await wire.send_json(self._writer, wire.REQUEST, request)
            await self._until("accepted")
            # It may refuse the files halfway: then the answer says why, not the sending.
            with contextlib.suppress(ConnectionError):
                await wire.send_files(self._writer, folder)
            await self._until("started")
        except (wire.WireError, ConnectionError) as error:
            msg = f"the agent gate did not start it: {error}"
            raise GateRefusedError(msg) from None

    async def _until(self, expected: str) -> None:
        if self.ended is not None:
            return
        message = await wire.receive(self._reader)
        if message is None:
            msg = "it closed the connection"
            raise wire.WireError(msg)
        event = self._event(message)
        if event.get("event") == "ended":
            self.ended = event
        elif event.get("event") != expected:
            msg = f"it said {str(event.get('event'))[:40]!r}"
            raise wire.WireError(msg)

    @staticmethod
    def _event(message: tuple[bytes, bytes]) -> dict[str, Any]:
        kind, payload = message
        event = wire.as_object(payload) if kind == wire.EVENT else {}
        if event.get("event") == "refused":
            msg = f"the agent gate refused: {str(event.get('why'))[:1000]}"
            raise GateRefusedError(msg)
        return event

    async def send(self, data: bytes) -> None:
        await wire.send(self._writer, wire.INPUT, data)

    async def _more(self) -> bool:
        """Read one message into the buffer. False when there is no more output."""
        if self.ended is not None:
            return False
        message = await wire.receive(self._reader)
        if message is None:
            return False
        if message[0] == wire.OUTPUT:
            self._buffer += message[1]
            return True
        event = self._event(message)
        if event.get("event") != "ended":
            msg = "the agent gate said something else than how it ended"
            raise wire.WireError(msg)
        self.ended = event
        return False

    async def line(self) -> bytes | None:
        """The next line of the output, or None at its end."""
        searched = 0
        while (end := self._buffer.find(b"\n", searched)) < 0:
            searched = len(self._buffer)
            if searched > MAX_LINE:
                msg = f"the runner sent a line longer than {MAX_LINE} bytes"
                raise LineError(msg)
            if not await self._more():
                if self._buffer.strip():
                    msg = "the runner's last line was cut off"
                    raise LineError(msg)
                return None
        line = bytes(self._buffer[: end + 1])
        del self._buffer[: end + 1]
        return line

    async def output(self, limit: int) -> bytes:
        """All of the output, or SandboxError past `limit` bytes."""
        while await self._more():
            if len(self._buffer) > limit:
                await self.finish()
                msg = f"it printed more than {limit} bytes"
                raise SandboxError(msg)
        return bytes(self._buffer)

    async def finish(self) -> None:
        """Stop what still runs, and wait until the gate says how it ended."""
        if self.ended is None:
            with contextlib.suppress(ConnectionError):
                await wire.send(self._writer, wire.STOP)
        self._buffer.clear()
        while await self._more():
            self._buffer.clear()


class _Channel:
    """The host end of the runner's stdio channel for one session."""

    def __init__(
        self, call: "GateCall", tools: ToolHandler, on_step: StepSink | None = None
    ) -> None:
        self._gate = call
        self._tools = tools
        self._on_step = on_step
        self._write_lock = asyncio.Lock()
        self._calls: set[asyncio.Task[None]] = set()
        self.calls = 0
        self.transcript: list[Mapping[str, Any]] = []
        self.result: Mapping[str, Any] | None = None
        self.error: str | None = None

    async def send(self, message: Mapping[str, Any]) -> None:
        line = json.dumps(message, ensure_ascii=False).encode("utf-8") + b"\n"
        async with self._write_lock:
            try:
                await self._gate.send(line)
            except ConnectionError:
                log.debug("the agent gate closed the connection")

    async def serve(self) -> None:
        """Answer calls until the runner closes its output or breaks the protocol."""
        try:
            while (line := await self._gate.line()) is not None:
                if not self._dispatch(line):
                    return
        except LineError as error:
            self.error = str(error)
        finally:
            for task in self._calls:
                task.cancel()
            await asyncio.gather(*self._calls, return_exceptions=True)

    def _dispatch(self, line: bytes) -> bool:
        try:
            message = json.loads(line)
        except (json.JSONDecodeError, UnicodeDecodeError, RecursionError):
            self.error = "the runner sent a line that is not JSON"
            return False
        if not isinstance(message, dict):
            self.error = "the runner sent a line that is not a JSON object"
            return False
        kind = message.get("type")
        if kind == "call":
            return self._call(message)
        if kind == "event":
            step = _clip(message.get("event"))
            if len(self.transcript) < MAX_EVENTS:
                self.transcript.append(step)
            if self._on_step is not None:
                self._on_step(step)
            return True
        if kind == "result":
            self.result = _clip(message)
            return True
        self.error = f"the runner sent an unknown message type {str(kind)[:40]!r}"
        return False

    def _call(self, message: Mapping[str, Any]) -> bool:
        call_id, tool, payload = message.get("id"), message.get("tool"), message.get("input")
        if not (isinstance(call_id, str) and 0 < len(call_id) <= 64):
            self.error = "the runner sent a call without a valid id"
            return False
        if not (isinstance(tool, str) and 0 < len(tool) <= 64) or not isinstance(payload, dict):
            self.error = "the runner sent a call without a valid tool and input"
            return False
        self.calls += 1
        if self.calls > MAX_CALLS:
            self.error = f"the runner made more than {MAX_CALLS} tool calls"
            return False
        task = asyncio.create_task(self._answer(call_id, tool, payload))
        self._calls.add(task)
        task.add_done_callback(self._calls.discard)
        return True

    async def _answer(self, call_id: str, tool: str, payload: Mapping[str, Any]) -> None:
        try:
            reply = await self._tools.handle(tool, payload)
        except Exception:
            log.exception("a host tool failed", extra={"tool": tool})
            reply = ToolReply(ok=False, text=f"the host failed to run {tool}")
        await self.send({"type": "reply", "id": call_id, "ok": reply.ok, "text": reply.text})


class Sandbox:
    """Runs repair-agent sessions through the agent gate, which runs one at a time."""

    def __init__(self, config: SandboxConfig) -> None:
        self.config = config

    def start_message(self, request: SessionRequest) -> dict[str, Any]:
        return {
            "type": "start",
            "session_key": request.session_key,
            "source_key": request.source_key,
            "hosts": list(request.hosts),
            "prompt": request.prompt,
            "model": self.config.model,
            "max_turns": self.config.max_turns,
            "max_budget_usd": float(self.config.session_cap_usd),
        }

    async def run(
        self, request: SessionRequest, tools: ToolHandler, *, on_step: StepSink | None = None
    ) -> SessionResult:
        """Run one session to its end. The gate cleans up after it, whatever happens here.

        GateRefusedError when the gate started nothing.
        """
        extra = {"source": request.source_key, "session_key": request.session_key}
        log.info("repair agent session starting", extra=extra)
        ask = {"ask": "repair", "session_key": request.session_key}
        channel: _Channel | None = None
        ended: Mapping[str, Any] | None = None
        lost = "the agent gate went away during the session"
        try:
            async with (
                asyncio.timeout(self.config.timeout_seconds + GATE_MARGIN),
                GateCall.ask(self.config.gate_socket, ask, request.bundle_dir) as call,
            ):
                if call.ended is None:
                    channel = _Channel(call, tools, on_step)
                    await channel.send(self.start_message(request))
                    await channel.serve()
                await call.finish()
                ended = call.ended
        except TimeoutError:
            lost = "the agent gate did not end the session in time"
        except (wire.WireError, ConnectionError) as error:
            lost = f"{lost}: {error}"
        result = self._result(request, channel, ended, lost)
        log.info(
            "repair agent session ended",
            extra={
                **extra,
                "status": result.status.value,
                "spent_usd": str(result.spent_usd),
                "gate_month_usd": ended.get("month_usd") if ended is not None else None,
            },
        )
        return result

    def _result(
        self,
        request: SessionRequest,
        channel: _Channel | None,
        ended: Mapping[str, Any] | None,
        lost: str,
    ) -> SessionResult:
        said = (channel.result if channel is not None else None) or {}
        code = ended.get("exit_code") if ended is not None else None
        status = SessionStatus.FAILED
        if channel is not None and channel.error is not None:
            detail = channel.error
        elif ended is None:
            detail = lost
        elif ended.get("timed_out"):
            status = SessionStatus.TIMEOUT
            detail = f"the session ran past {self.config.timeout_seconds:g} s and was stopped"
        elif ended.get("error"):
            detail = str(ended["error"])
        elif said.get("status") == "finished" and code == 0:
            status = SessionStatus.FINISHED
            detail = str(said.get("detail", "the agent finished"))
        else:
            detail = str(said.get("detail") or "the runner ended without a result")
            if errors := str(ended.get("stderr") or "").strip():
                detail += f"; runner stderr: {' | '.join(errors.splitlines())[-1000:]}"
        spent, use = _cost(ended)
        return SessionResult(
            session_key=request.session_key,
            status=status,
            spent_usd=spent,
            detail=detail,
            exit_code=code,
            result=said,
            transcript=tuple(channel.transcript) if channel is not None else (),
            use=use,
        )


def _cost(ended: Mapping[str, Any] | None) -> tuple[Decimal | None, ModelUse | None]:
    """What the gate counted, or None when it is not known: then the whole cap is charged."""
    if ended is None or not isinstance(ended.get("spent_usd"), str):
        return None, None
    try:
        spent = Decimal(ended["spent_usd"])
    except InvalidOperation:
        return None, None
    if not spent.is_finite() or spent < 0:
        return None, None
    use = ended.get("use")
    return spent, ModelUse(**use) if isinstance(use, Mapping) else None


_ENDS = {
    SessionStatus.FINISHED: SessionEnd.FINISHED,
    SessionStatus.FAILED: SessionEnd.FAILED,
    SessionStatus.TIMEOUT: SessionEnd.TIMEOUT,
}


async def _settle(
    budget: AgentBudget, reservation: Reservation, result: SessionResult | None, *, stopped: bool
) -> None:
    """Settle the session, and keep trying for a while when the database is away. After that,
    or when the worker stops, the row stays `running`, and is settled at its whole cap once it
    is stale."""
    known = result is not None and result.spent_usd is not None
    spent = result.spent_usd if result is not None else None
    ended = SessionEnd.STOPPED if stopped else SessionEnd.FAILED

    async def settle() -> None:
        await budget.settle(
            reservation,
            spent_usd=reservation.reserved_usd if spent is None else spent,
            failed=result is None or result.status is not SessionStatus.FINISHED,
            spent_is_cap=not known,
            ended=_ENDS[result.status] if result is not None else ended,
            detail=storable(result.detail) if result is not None else None,
            use=result.use if result is not None else None,
        )

    await saved_in_the_end(
        settle, what="cost", session_key=reservation.session_key, stopping=stopped
    )


async def run_budgeted_session(
    request: SessionRequest,
    tools: ToolHandler,
    *,
    settings: Settings,
    budget: AgentBudget,
    sandbox: Sandbox,
) -> SessionResult:
    """One session behind the kill switch and the budget.

    Raises AgentDisabledError when the agent is switched off and BudgetExhaustedError
    when the session would pass the monthly cap; in both cases the gate is not asked.
    Raises GateRefusedError when the gate started nothing, and then nothing is charged. The
    reservation is settled with the proxy's metered spend, or with the whole cap when the
    spend is unknown. The steps are saved while it runs (`lawc.healer.record`).
    """
    if not settings.healer_enabled:
        msg = "the repair agent is switched off (LAWC_HEALER_ENABLED=false)"
        raise AgentDisabledError(msg)
    reservation = await budget.reserve(
        source_key=request.source_key,
        model=sandbox.config.model,
        session_key=request.session_key,
        incident_key=request.incident_key,
        attempt=request.attempt,
    )
    steps = StepLog(budget.sessions, reservation.session_key)
    result: SessionResult | None = None
    stopped = False
    try:
        async with steps.saving():
            result = await sandbox.run(request, tools, on_step=steps.add)
    except GateRefusedError as error:
        result = SessionResult(
            request.session_key, SessionStatus.FAILED, Decimal(0), detail=str(error)
        )
        raise
    except asyncio.CancelledError:
        stopped = True  # the worker stops
        raise
    finally:
        # The money first: it must arrive also when the steps do not.
        try:
            await _settle(budget, reservation, result, stopped=stopped)
        finally:
            await steps.finish()
    return result
