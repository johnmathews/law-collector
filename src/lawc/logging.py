"""JSON-lines logging to stdout, for Loki (via Alloy) to collect.

Each record is one JSON object on one line, with `ts` (UTC, ISO 8601), `level`, `logger`
and `msg`, plus any `extra={...}` fields the caller passed. A portal's key never gets
into a line (`hide_in_logs`), also not from a library that logs what a portal answered.
"""

import json
import logging
import re
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any, Final, TextIO

# Attributes every LogRecord has; anything else on a record came from `extra=`.
# `color_message` is uvicorn's ANSI-coloured copy of `msg`, useless in JSON.
_STANDARD_ATTRS = frozenset(
    vars(logging.LogRecord("", logging.INFO, "", 0, "", None, None)).keys()
    | {"message", "asctime", "taskName", "color_message"}
)
_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
_HANDLER_NAME = "lawc-json"

HIDDEN: Final = "[key hidden]"
"""What stands in place of a portal's key."""
_hidden: set[re.Pattern[str]] = set()


def hide_in_logs(shown: re.Pattern[str]) -> None:
    """Put `HIDDEN` in place of what `shown` matches, in every later line of this process."""
    _hidden.add(shown)


_quieted: ContextVar[bool] = ContextVar("lawc_http_quieted", default=False)


def _said(record: logging.LogRecord) -> bool:
    return not _quieted.get()


@contextmanager
def quiet_http() -> Iterator[None]:
    """Leave out httpx2's line for each request, for this task alone: a run that collects at the
    same time is another task, and its lines stay."""
    logging.getLogger("httpx2").addFilter(_said)
    token = _quieted.set(True)
    try:
        yield
    finally:
        _quieted.reset(token)


class JsonFormatter(logging.Formatter):
    """Format a log record as a single-line JSON object."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, tz=UTC)
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        for key, value in vars(record).items():
            if key not in _STANDARD_ATTRS and key not in payload:
                payload[key] = value
        if record.exc_info:
            payload["exc_info"] = self.formatException(record.exc_info)
        if record.stack_info:
            payload["stack_info"] = self.formatStack(record.stack_info)
        line = json.dumps(payload, default=str, ensure_ascii=False)
        # `tuple`, as another thread may add one meanwhile. The longest first: a key that starts
        # like another would else leave its end.
        for shown in sorted(tuple(_hidden), key=lambda one: len(one.pattern), reverse=True):
            line = shown.sub(HIDDEN, line)
        return line


def configure_logging(level: str = "INFO", stream: TextIO | None = None) -> None:
    """Send every log record at `level` or above to `stream` (stdout) as JSON lines.

    Calling it again replaces the earlier handler rather than adding a second one.
    """
    level = level.upper()
    if level not in _LEVELS:
        msg = f"unknown log level {level!r}; use one of {', '.join(_LEVELS)}"
        raise ValueError(msg)

    handler = logging.StreamHandler(stream if stream is not None else sys.stdout)
    handler.set_name(_HANDLER_NAME)
    handler.setFormatter(JsonFormatter())

    root = logging.getLogger()
    root.handlers[:] = [h for h in root.handlers if h.get_name() != _HANDLER_NAME]
    root.addHandler(handler)
    root.setLevel(level)
