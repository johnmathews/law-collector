"""`lawc digest preview` writes two files and sends nothing."""

import argparse
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from pydantic import SecretStr

from lawc import cli
from lawc.collectors.registry import RegisteredSource, Registry
from lawc.config import Settings
from lawc.digest.cli import _at, run_digest
from lawc.digest.facts import AMSTERDAM

if TYPE_CHECKING:
    from tests.digest.digest_helpers import AT, GRAFANA, Grafana
else:  # pytest puts this folder on the path, not the repository
    from digest_helpers import AT, GRAFANA, Grafana


def _args(*more: str) -> argparse.Namespace:
    return cli._parser().parse_args(["digest", "preview", *more])


async def test_the_preview_writes_two_files_and_sends_nothing(
    fresh_database_url: str,
    source: RegisteredSource,
    grafana: Grafana,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    settings = Settings(
        _env_file=None,
        database_url=fresh_database_url,
        digest_resend_api_key=SecretStr("re_not_a_real_key"),
        digest_from="daily@example.test",
        digest_to="owner@example.test",
        digest_grafana_url=GRAFANA,
    )
    out = tmp_path / "new" / "folder"
    code = await run_digest(
        _args("--at", "2025-12-29", "--out", str(out)),
        settings,
        [source],
        pytest.fail,
        transport=grafana.transport(),
        pause=0,
    )
    assert code == 0
    # Grafana was asked, and the mail service was not, with every setting in place.
    assert {request.url.host for request in grafana.requests} == {"grafana.example.test"}
    assert (out / "digest.html").read_text(encoding="utf-8").startswith("<!DOCTYPE html>")
    assert "Sun 28 Dec 11:00 to Mon 29 Dec 11:00 CET" in (out / "digest.txt").read_text(
        encoding="utf-8"
    )
    assert "nothing is sent" in capsys.readouterr().out


async def test_the_preview_writes_over_no_file(tmp_path: Path) -> None:
    (tmp_path / "digest.txt").write_text("mine")
    said: list[str] = []
    args = _args("--at", "2025-12-29", "--out", str(tmp_path))
    assert await run_digest(args, Settings(_env_file=None), [], said.append) == 2
    assert "Name another folder" in said[0]
    assert [file.read_text() for file in tmp_path.iterdir()] == ["mine"]


async def test_a_time_still_to_come_is_refused(tmp_path: Path) -> None:
    said: list[str] = []
    args = _args("--at", "2999-01-01", "--out", str(tmp_path / "x"))
    settings = Settings(_env_file=None)
    assert await run_digest(args, settings, [], said.append) == 2
    assert said == ["that time is still to come"] and not (tmp_path / "x").exists()


def test_a_time_is_amsterdams_unless_it_names_a_zone() -> None:
    assert _at("2026-12-29") == AT
    assert _at("2026-12-29T08:30") == datetime(2026, 12, 29, 8, 30, tzinfo=AMSTERDAM)
    assert _at("2026-12-29T10:00+00:00") == AT


def test_a_bad_time_is_a_usage_error(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        _args("--at", "yesterday", "--out", "x")
    assert "is not a day such as" in capsys.readouterr().err


async def test_the_command_reads_no_other_source_of_settings(
    fresh_database_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Through `lawc` itself, without Grafana's address: the email says what is missing.
    monkeypatch.setattr(cli, "load_registry", lambda: Registry([]))
    args = _args("--at", "2025-12-29", "--out", str(tmp_path))
    settings = Settings(_env_file=None, database_url=fresh_database_url)
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    assert await cli._dispatch(args) == 0
    assert "Could not check everything" in (tmp_path / "digest.txt").read_text(encoding="utf-8")
