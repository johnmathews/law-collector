"""Tests for lawc.logging: one JSON object per line on stdout."""

import io
import json
import logging
from typing import Any

import pytest

from lawc.logging import JsonFormatter, configure_logging


def _lines(stream: io.StringIO) -> list[dict[str, Any]]:
    return [json.loads(line) for line in stream.getvalue().splitlines()]


def test_emits_one_json_object_per_line() -> None:
    stream = io.StringIO()
    configure_logging("INFO", stream=stream)
    logging.getLogger("lawc.test").info("hello %s", "world")
    logging.getLogger("lawc.test").warning("second")

    records = _lines(stream)
    assert len(records) == 2
    first = records[0]
    assert first["msg"] == "hello world"
    assert first["level"] == "INFO"
    assert first["logger"] == "lawc.test"
    assert first["ts"].endswith("Z")
    assert records[1]["level"] == "WARNING"


def test_extra_fields_are_included() -> None:
    stream = io.StringIO()
    configure_logging("INFO", stream=stream)
    logging.getLogger("lawc.test").info("fetched", extra={"source": "nl_bwb", "count": 3})

    record = _lines(stream)[0]
    assert record["source"] == "nl_bwb"
    assert record["count"] == 3


def test_values_json_cannot_encode_are_stringified() -> None:
    stream = io.StringIO()
    configure_logging("INFO", stream=stream)
    logging.getLogger("lawc.test").info("odd", extra={"obj": object()})

    assert _lines(stream)[0]["obj"].startswith("<object object")


def test_exception_is_serialised() -> None:
    stream = io.StringIO()
    configure_logging("INFO", stream=stream)
    try:
        raise ValueError("boom")
    except ValueError:
        logging.getLogger("lawc.test").exception("failed")

    record = _lines(stream)[0]
    assert record["level"] == "ERROR"
    assert "ValueError: boom" in record["exc_info"]


def test_level_filters_records() -> None:
    stream = io.StringIO()
    configure_logging("WARNING", stream=stream)
    logging.getLogger("lawc.test").info("dropped")
    logging.getLogger("lawc.test").error("kept")

    assert [r["msg"] for r in _lines(stream)] == ["kept"]


def test_configuring_twice_does_not_duplicate_output() -> None:
    stream = io.StringIO()
    configure_logging("INFO", stream=stream)
    configure_logging("INFO", stream=stream)
    logging.getLogger("lawc.test").info("once")

    assert len(_lines(stream)) == 1


def test_rejects_unknown_level() -> None:
    with pytest.raises(ValueError, match="LOUD"):
        configure_logging("LOUD")


def test_formatter_output_is_single_line_even_for_multiline_messages() -> None:
    record = logging.LogRecord("lawc.test", logging.INFO, __file__, 1, "a\nb", None, None)
    output = JsonFormatter().format(record)
    assert "\n" not in output
    assert json.loads(output)["msg"] == "a\nb"


def test_uvicorn_color_message_is_dropped() -> None:
    # uvicorn adds a `color_message` extra with ANSI escapes; JSON logs keep only `msg`.
    stream = io.StringIO()
    configure_logging("INFO", stream=stream)
    logging.getLogger("uvicorn.error").info(
        "Started server process [%d]",
        1,
        extra={"color_message": "Started server process [\x1b[36m%d\x1b[0m]"},
    )

    record = _lines(stream)[0]
    assert record["msg"] == "Started server process [1]"
    assert "color_message" not in record
