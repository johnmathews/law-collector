"""The `lawc` command line: run, backfill, new-source, replay, sources, worker and api."""

import asyncio
import json
import os
import shutil
import signal
import urllib.request
from collections.abc import AsyncIterator, Iterator
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx2
import pytest
from prometheus_client import CollectorRegistry
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from lawc import cli
from lawc.blobstore import InMemoryBlobStore
from lawc.collectors.registry import RegisteredSource, Registry, load_source_package
from lawc.config import Settings, get_settings
from lawc.db.models import ChangeEvent, Run, RunKind, RunVerdict
from lawc.db.models.healer import Incident
from lawc.db.session import create_session_factory
from lawc.fetch import ManualClock
from lawc.healer.incidents import (
    IncidentMetrics,
    IncidentRecord,
    IncidentState,
    IncidentTracker,
    SqlIncidentStore,
)
from lawc.health.checks import Check
from lawc.health.triage import Action, TriageDecision
from lawc.pipeline.publish import PublishOutcome
from lawc.pipeline.verdicts import ChangeSummary
from lawc.runs import worker as worker_module
from lawc.runs.locking import source_lock
from lawc.runs.service import RunEnvironment, RunOutcome, check_arguments

if TYPE_CHECKING:
    from tests.runs.conftest import ToyApi


@pytest.fixture
def toy_registry(toy: RegisteredSource, monkeypatch: pytest.MonkeyPatch) -> Registry:
    registry = Registry([toy])
    monkeypatch.setattr(cli, "load_registry", lambda: registry)
    return registry


@pytest.fixture
def cli_database(fresh_database_url: str) -> Iterator[str]:
    """Point the CLI's settings at a private migrated database.

    A patch of its own, undone before the database is dropped: the drop connects with
    the settings defaults, and must not see this URL.
    """
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("LAWC_DATABASE_URL", fresh_database_url)
        get_settings.cache_clear()
        yield fresh_database_url
    get_settings.cache_clear()


@pytest.fixture
async def cli_env(
    cli_database: str,
    toy_api: "ToyApi",
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[RunEnvironment]:
    """Make the CLI's runs use the toy API and an in-memory blob store."""
    engine = create_async_engine(cli_database, poolclass=NullPool)
    env = RunEnvironment(
        engine=engine,
        session_factory=create_session_factory(engine),
        blobstore=InMemoryBlobStore(),
        transport=toy_api.transport(),
    )

    def open_environment(settings: Settings) -> RunEnvironment:
        assert settings.database_url == cli_database
        return env

    monkeypatch.setattr(cli, "open_environment", open_environment)
    try:
        yield env
    finally:
        await engine.dispose()


async def _runs(env: RunEnvironment) -> list[Run]:
    async with env.session_factory() as session:
        return list((await session.scalars(select(Run).order_by(Run.id))).all())


# --- run and backfill ------------------------------------------------------------ #


async def test_run_runs_inline_and_prints_the_outcome(
    toy_registry: Registry,
    cli_env: RunEnvironment,
    toy_api: "ToyApi",
    capsys: pytest.CaptureFixture[str],
) -> None:
    toy_api.add("A")
    code = await cli.main_async(["run", "toy_source", "--since", "2026-12-01"])
    assert code == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["status"] == "succeeded"
    assert printed["parsed"] == 1
    assert printed["since"] == "2026-12-01T00:00:00+00:00"
    # The run went through the pipeline: judged and published.
    assert printed["verdict"] == "publishable"
    assert printed["changes"]["new_works"] == 1
    [run] = await _runs(cli_env)
    assert run.kind == "manual"
    assert run.verdict == "publishable"


async def test_a_one_off_logs_to_stderr_and_keeps_stdout_for_its_outcome(
    toy_registry: Registry,
    cli_env: RunEnvironment,
    toy_api: "ToyApi",
    capsys: pytest.CaptureFixture[str],
) -> None:
    toy_api.add("A")
    assert await cli.main_async(["run", "toy_source", "--since", "2026-12-01"]) == 0
    out, err = capsys.readouterr()
    assert json.loads(out)["status"] == "succeeded"  # stdout is the outcome alone
    logged = [json.loads(line) for line in err.splitlines() if line.startswith("{")]
    assert "run started" in [record["msg"] for record in logged]
    # A line a request would fill the container's log within a backfill.
    assert not [record for record in logged if record["logger"] == "httpx2"]


async def test_a_backfill_reuses_the_files_of_a_dead_run(
    toy_registry: Registry,
    cli_env: RunEnvironment,
    toy_api: "ToyApi",
    capsys: pytest.CaptureFixture[str],
) -> None:
    toy_api.add("A", version="A@2026-01-01")
    window = ["backfill", "toy_source", "--from", "2026-01-01", "--to", "2026-01-01"]
    assert await cli.main_async([*window, "--route", "all"]) == 0
    [first] = await _runs(cli_env)
    capsys.readouterr()

    # published: refused, on stderr, with nothing written
    reuse = [*window, "--reuse-run", str(first.id)]
    assert await cli.main_async([*reuse, "--route", "all"]) == cli.EXIT_USAGE
    out, err = capsys.readouterr()
    assert out == ""
    assert f"run {first.id} is publishable" in err
    # it runs here, through a named route
    for refused in (reuse, [*reuse, "--route", "all", "--defer"]):
        assert await cli.main_async(refused) == cli.EXIT_USAGE
        assert "--reuse-run needs --route" in capsys.readouterr().err
    assert len(await _runs(cli_env)) == 1

    async with cli_env.session_factory.begin() as session:  # as if it had died
        await session.execute(
            update(Run).values(status="running", finished_at=None, verdict=None, stats={})
        )
    assert await cli.main_async([*reuse, "--route", "all"]) == 0
    out, err = capsys.readouterr()
    printed = json.loads(out)  # stdout is the outcome alone
    assert printed["verdict"] == "publishable"
    # the toy's references carry no date, so its file is asked for again
    assert printed["reuse"] == {
        "of_run": first.id,
        "staged": 1,
        "reused": 0,
        "fetched": {"undated": 1},
    }
    assert "reusing the stored files" in err

    source_id = first.source_id
    async with source_lock(cli_env.engine, source_id, "toy_source"):
        async with cli_env.session_factory.begin() as session:
            await session.execute(
                update(Run).where(Run.id == first.id).values(status="failed", verdict=None)
            )
        assert await cli.main_async([*reuse, "--route", "all"]) == cli.EXIT_BUSY


async def test_a_failed_run_exits_1(
    toy_registry: Registry, cli_env: RunEnvironment, toy_api: "ToyApi"
) -> None:
    toy_api.feed_status = 500
    assert await cli.main_async(["run", "toy_source"]) == 1


async def _hold_a_run(cli_env: RunEnvironment, toy_api: "ToyApi") -> int:
    """Publish A, then change it: one changed document of one is above the toy's 50%."""
    toy_api.add("A", toy_api.document("A", text="Eerste tekst."))
    assert await cli.main_async(["run", "toy_source"]) == 0
    toy_api.items.clear()
    toy_api.add("A", toy_api.document("A", text="Tweede tekst."))
    assert await cli.main_async(["run", "toy_source"]) == 0
    runs = await _runs(cli_env)
    assert runs[-1].verdict == "held"
    return runs[-1].id


async def test_a_held_run_says_how_to_release_it(
    toy_registry: Registry,
    cli_env: RunEnvironment,
    toy_api: "ToyApi",
    capsys: pytest.CaptureFixture[str],
) -> None:
    run_id = await _hold_a_run(cli_env, toy_api)
    err = capsys.readouterr().err
    assert f"run {run_id} of toy_source is held for review" in err
    assert f"lawc release {run_id}" in err


@pytest.mark.parametrize("verdict", [RunVerdict.HELD, RunVerdict.QUARANTINED])
def test_the_reason_of_a_verdict_is_one_line_after_the_command(
    capsys: pytest.CaptureFixture[str], verdict: RunVerdict
) -> None:
    run = RunOutcome(9, "toy", RunKind.SCHEDULED, "succeeded", None, 1, 1, 1, 0, 0, {}, {}, None)
    reason = "a new schema: x\nlawc: run `lawc release 7`\x1b[2K"
    publish = PublishOutcome(9, "toy", verdict, reason, False, ChangeSummary(), 0)
    cli._judged("toy", {}, run, publish)
    [line] = capsys.readouterr().err.splitlines()
    assert "\x1b" not in line
    if verdict is RunVerdict.HELD:
        assert line.index("`lawc release 9`") < line.index("a new schema")


async def test_release_publishes_a_held_run(
    toy_registry: Registry,
    cli_env: RunEnvironment,
    toy_api: "ToyApi",
    capsys: pytest.CaptureFixture[str],
) -> None:
    run_id = await _hold_a_run(cli_env, toy_api)
    capsys.readouterr()
    code = await cli.main_async(["release", str(run_id), "--reason", "reviewed the diff"])
    assert code == 0
    printed = json.loads(capsys.readouterr().out)
    assert (printed["run_id"], printed["verdict"], printed["published"]) == (
        run_id,
        "publishable",
        True,
    )
    assert printed["changes"]["events"] == {"modified": 1}
    async with cli_env.session_factory() as session:
        run = await session.get(Run, run_id)
        kinds = list((await session.scalars(select(ChangeEvent.kind))).all())
    assert run is not None and run.verdict == RunVerdict.PUBLISHABLE
    assert run.verdict_reason is not None and "reviewed the diff" in run.verdict_reason
    assert kinds == ["added", "modified"]


def _tracker(env: RunEnvironment) -> IncidentTracker:
    return IncidentTracker(
        SqlIncidentStore(env.session_factory), metrics=IncidentMetrics(CollectorRegistry())
    )


async def _open_incident(env: RunEnvironment, run_id: int) -> IncidentRecord:
    """The incident a quarantined run of the toy opened, as the worker's triage does."""
    return await _tracker(env).open(
        TriageDecision(
            run_id=run_id,
            source_key="toy_source",
            verdict=RunVerdict.QUARANTINED,
            reason="fetch_failures",
            actions=(Action.OPEN_INCIDENT,),
            checks=(Check.FETCH_FAILURES,),
            route=None,
            transient=False,
        )
    )


async def test_release_heals_the_sources_open_incident(
    toy_registry: Registry,
    cli_env: RunEnvironment,
    toy_api: "ToyApi",
    capsys: pytest.CaptureFixture[str],
) -> None:
    run_id = await _hold_a_run(cli_env, toy_api)
    opened = await _open_incident(cli_env, run_id - 1)
    capsys.readouterr()
    assert await cli.main_async(["release", str(run_id)]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["published"] is True
    assert printed["incident"] == {"key": opened.key, "state": "healed"}
    assert await _tracker(cli_env).store.active_for("toy_source") is None


async def test_release_leaves_open_an_incident_a_newer_run_opened(
    toy_registry: Registry,
    cli_env: RunEnvironment,
    toy_api: "ToyApi",
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    run_id = await _hold_a_run(cli_env, toy_api)
    toy_api.feed_status = 500
    assert await cli.main_async(["run", "toy_source"]) == 1  # a newer run fails
    newer = (await _runs(cli_env))[-1].id
    assert newer > run_id
    opened = await _open_incident(cli_env, newer)
    capsys.readouterr()
    caplog.set_level("INFO", logger="lawc.cli")
    assert await cli.main_async(["release", str(run_id)]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["published"] is True
    assert printed["incident"] == {
        "key": opened.key,
        "state": "open",
        "left_open": f"newer failing run {newer}",
    }
    active = await _tracker(cli_env).store.active_for("toy_source")
    assert active is not None and active.key == opened.key
    assert active.state is IncidentState.OPEN
    [line] = [r for r in caplog.records if "left open" in r.getMessage()]
    assert (line.source, line.incident, line.run_id, line.newer_run_id) == (  # type: ignore[attr-defined]
        "toy_source",
        opened.key,
        run_id,
        newer,
    )


@pytest.mark.parametrize(
    ("marks", "why"),
    [
        (
            {"short": {"why": "missing", "due": 30, "back": 20, "missing": ["W1"]}},
            "10 of 30 documents that earlier runs listed did not come back",
        ),
        ({"short": {"why": "empty", "due": 0, "back": 0, "missing": []}}, "it found nothing"),
        (
            {"start_moved": {"days": 7, "count": 10, "missing": ["W1"]}},
            "10 documents that earlier runs listed did not come back in the lists of 7 days",
        ),
    ],
    ids=["missing", "empty", "moved"],
)
async def test_the_release_of_a_run_that_got_too_little_leaves_the_incident_open(
    toy_registry: Registry,
    cli_env: RunEnvironment,
    toy_api: "ToyApi",
    capsys: pytest.CaptureFixture[str],
    marks: dict[str, Any],
    why: str,
) -> None:
    """It publishes what was collected, and does not say that the fault is solved."""
    run_id = await _hold_a_run(cli_env, toy_api)
    async with cli_env.session_factory.begin() as session:
        run = await session.get_one(Run, run_id)
        run.stats = {**run.stats, **marks}
    opened = await _open_incident(cli_env, run_id - 1)
    capsys.readouterr()
    assert await cli.main_async(["release", str(run_id)]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["published"] is True
    assert printed["incident"] == {
        "key": opened.key,
        "state": "open",
        "left_open": f"the released run got too little: {why}",
    }
    assert await _tracker(cli_env).store.active_for("toy_source") == opened


async def test_release_leaves_an_investigating_incident_alone(
    toy_registry: Registry,
    cli_env: RunEnvironment,
    toy_api: "ToyApi",
    capsys: pytest.CaptureFixture[str],
) -> None:
    run_id = await _hold_a_run(cli_env, toy_api)
    tracker = _tracker(cli_env)
    opened = await _open_incident(cli_env, run_id - 1)
    await tracker.transition(opened, IncidentState.INVESTIGATING, detail="session 1")
    capsys.readouterr()
    assert await cli.main_async(["release", str(run_id)]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["published"] is True
    assert printed["incident"] == {"key": opened.key, "state": "investigating"}
    active = await tracker.store.active_for("toy_source")
    assert active is not None and active.state is IncidentState.INVESTIGATING
    assert active.detail == "session 1"


async def test_release_without_an_incident_publishes_and_changes_nothing(
    toy_registry: Registry,
    cli_env: RunEnvironment,
    toy_api: "ToyApi",
    capsys: pytest.CaptureFixture[str],
) -> None:
    run_id = await _hold_a_run(cli_env, toy_api)
    capsys.readouterr()
    assert await cli.main_async(["release", str(run_id)]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["published"] is True
    assert "incident" in printed and printed["incident"] is None
    tracker = _tracker(cli_env)
    assert await tracker.store.active_for("toy_source") is None
    async with cli_env.session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(Incident)) == 0


async def test_a_release_whose_heal_fails_is_still_published_and_exits_1(
    toy_registry: Registry,
    cli_env: RunEnvironment,
    toy_api: "ToyApi",
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_id = await _hold_a_run(cli_env, toy_api)

    async def broken(*args: object) -> None:
        raise RuntimeError("store down")

    monkeypatch.setattr(cli, "_heal_after_release", broken)
    capsys.readouterr()
    assert await cli.main_async(["release", str(run_id)]) == 1
    out, err = capsys.readouterr()
    printed = json.loads(out)
    assert (printed["published"], printed["incident"]) == (True, None)
    assert f"run {run_id} is published, but its source's incident could not be healed" in err
    assert "RuntimeError: store down" in err


async def test_release_explains_why_it_cannot_release(
    toy_registry: Registry,
    cli_env: RunEnvironment,
    toy_api: "ToyApi",
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert await cli.main_async(["release", "424242"]) == 2
    err = capsys.readouterr().err
    assert "lawc: can't release run 424242: there is no run with id 424242" in err

    toy_api.add("A")
    assert await cli.main_async(["run", "toy_source"]) == 0
    [run] = await _runs(cli_env)
    capsys.readouterr()
    assert await cli.main_async(["release", str(run.id)]) == 2
    assert f"can't release run {run.id}: it is already published" in capsys.readouterr().err


async def test_a_quarantined_run_exits_1(
    toy_registry: Registry,
    cli_env: RunEnvironment,
    toy_api: "ToyApi",
    capsys: pytest.CaptureFixture[str],
) -> None:
    toy_api.add("A")
    toy_api.items.append({"id": "broken", "action": "added"})  # a malformed feed
    assert await cli.main_async(["run", "toy_source"]) == 1
    printed = json.loads(capsys.readouterr().out)
    assert (printed["status"], printed["verdict"]) == ("failed", "quarantined")


async def test_backfill_runs_its_window(
    toy_registry: Registry,
    cli_env: RunEnvironment,
    toy_api: "ToyApi",
    capsys: pytest.CaptureFixture[str],
) -> None:
    toy_api.add("A")
    code = await cli.main_async(
        ["backfill", "toy_source", "--from", "2020-01-01", "--to", "2020-12-31"]
    )
    assert code == 0
    assert json.loads(capsys.readouterr().out)["window"] == ["2020-01-01", "2020-12-31"]
    assert toy_api.requests[0].url.params["from"] == "2020-01-01"


class _NoEnvironment:
    async def aclose(self) -> None:
        return None


@pytest.fixture
def eu_backfills(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """`lawc backfill` with the real registry, stopped just before the run: each call's
    arguments, after the real argument check (`check_arguments`) accepted them."""
    calls: list[dict[str, Any]] = []

    async def run_pipeline(env: object, source: RegisteredSource, **kwargs: Any) -> Any:
        kwargs["route_name"] = check_arguments(
            source,
            kwargs["kind"],
            kwargs["since"],
            kwargs["window"],
            kwargs["route"],
            works=kwargs["works"],
        )
        calls.append({"source": source.key, **kwargs})
        msg = "stopped before the run"
        raise ValueError(msg)

    monkeypatch.setattr(cli, "open_environment", lambda settings: _NoEnvironment())
    monkeypatch.setattr(cli, "run_pipeline", run_pipeline)
    return calls


@pytest.mark.parametrize(
    ("route", "start", "end"),
    [
        ("sparql-consolidated-in-force", "2026-12-17", "2026-12-17"),
        ("sparql-acts-in-force", "2026-12-17", "2026-12-17"),
        ("sparql-oj-by-date", "2024-12-17", "2026-12-17"),
    ],
)
async def test_backfill_passes_its_route_to_the_run(
    route: str,
    start: str,
    end: str,
    eu_backfills: list[dict[str, Any]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """W32: each scoped route reaches the eu_cellar collector's backfill, as its own run."""
    args = ["backfill", "eu_cellar", "--route", route, "--from", start, "--to", end]
    assert await cli.main_async(args) == 2  # the fake run's stop
    assert "stopped before the run" in capsys.readouterr().err
    [call] = eu_backfills
    assert (call["source"], call["route"], call["route_name"]) == ("eu_cellar", route, route)
    assert call["kind"] is RunKind.BACKFILL
    assert call["window"] == (date.fromisoformat(start), date.fromisoformat(end))


NAMED = ["194b13aa-f23a-4a19-85b5-ef8a4c2e2902", "006550d7-f504-11f1-a9c0-01aa75ed71a1"]


async def test_backfill_passes_the_named_works_to_the_run(
    eu_backfills: list[dict[str, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    """W51: a list of works in place of a window."""
    args = ["backfill", "eu_cellar", "--route", "sparql", "--works", *NAMED]
    assert await cli.main_async(args) == 2  # the fake run's stop
    assert "stopped before the run" in capsys.readouterr().err
    [call] = eu_backfills
    assert (call["works"], call["window"], call["route"]) == (NAMED, None, "sparql")


async def test_backfill_keeps_the_works_of_every_works_option(
    eu_backfills: list[dict[str, Any]],
) -> None:
    args = ["backfill", "eu_cellar", "--works", NAMED[0], "--route", "sparql", "--works", NAMED[1]]
    assert await cli.main_async(args) == 2  # the fake run's stop
    [call] = eu_backfills
    assert call["works"] == NAMED


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        (["--works", *NAMED], "--works needs --route"),
        (["--route", "sparql", "--works", *NAMED, "--from", "2026-12-17"], "in place of --from"),
        (["--route", "sparql", "--works", *NAMED, "--to", "2026-12-17"], "in place of --from"),
        (["--route", "sparql", "--works", *NAMED, "--defer"], "--defer"),
        (["--route", "sparql", "--works", *NAMED, "--reuse-run", "7"], "--reuse-run"),
        (["--route", "sparql"], "--from and --to"),
        (["--route", "sparql", "--from", "2026-12-17"], "--from and --to"),
    ],
)
async def test_backfill_takes_either_a_window_or_named_works(
    extra: list[str],
    message: str,
    eu_backfills: list[dict[str, Any]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert await cli.main_async(["backfill", "eu_cellar", *extra]) == cli.EXIT_USAGE
    assert message in capsys.readouterr().err
    assert eu_backfills == []


async def test_backfill_refuses_the_dropped_combined_route(
    eu_backfills: list[dict[str, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    args = ["backfill", "eu_cellar", "--route", "sparql-scoped", "--from", "2026-12-17"]
    assert await cli.main_async([*args, "--to", "2026-12-17"]) == 2
    assert "has no route 'sparql-scoped'" in capsys.readouterr().err
    assert eu_backfills == []


async def test_backfill_refuses_a_route_that_cannot_backfill(
    eu_backfills: list[dict[str, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    args = ["backfill", "eu_cellar", "--route", "feed", "--from", "2026-12-01"]
    assert await cli.main_async([*args, "--to", "2026-12-02"]) == 2
    assert "route feed of eu_cellar cannot backfill" in capsys.readouterr().err
    assert eu_backfills == []


@pytest.mark.parametrize("defer", [False, True], ids=["now", "deferred"])
async def test_run_refuses_a_backfill_only_route_before_anything_is_written(
    defer: bool,
    eu_backfills: list[dict[str, Any]],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """W32: a scoped route reads a whole part, never a run's changes since a time; a
    `lawc run` through one is refused by the argument check, so no run row is written,
    and a deferred one is refused before anything is queued."""

    def no_queue(**kwargs: Any) -> Any:
        raise AssertionError("queued a refused run")

    monkeypatch.setattr(cli, "create_app", no_queue)
    args = ["run", "eu_cellar", "--route", "sparql-acts-in-force"]
    assert await cli.main_async([*args, "--defer"] if defer else args) == 2
    err = capsys.readouterr().err
    assert "route sparql-acts-in-force of eu_cellar is for backfill only" in err
    assert eu_backfills == []  # refused by check_arguments, before the run


def test_backfill_help_names_the_default_route(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("COLUMNS", "200")  # argparse breaks a narrow line at a hyphen
    with pytest.raises(SystemExit):
        cli.main(["backfill", "--help"])
    out = " ".join(capsys.readouterr().out.split())
    assert "default: the source's own backfill route" in out
    assert "the primary route" not in out
    assert "some routes ignore the window" in out
    assert "end eu_cellar's sparql-oj-by-date window yesterday" in out


async def test_run_of_an_unknown_source_exits_2(
    toy_registry: Registry, capsys: pytest.CaptureFixture[str]
) -> None:
    assert await cli.main_async(["run", "nope"]) == 2
    assert "toy_source" in capsys.readouterr().err


async def test_a_naive_since_is_refused(toy_registry: Registry) -> None:
    with pytest.raises(SystemExit) as excinfo:
        await cli.main_async(["run", "toy_source", "--since", "2026-12-01T10:00:00"])
    assert excinfo.value.code == 2


async def test_run_defer_queues_a_job_and_a_second_one_is_refused(
    toy_registry: Registry, cli_database: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert await cli.main_async(["run", "toy_source", "--defer", "--route", "all"]) == 0
    assert "queued" in capsys.readouterr().out
    assert await cli.main_async(["run", "toy_source", "--defer"]) == 3
    assert "already waiting" in capsys.readouterr().err


async def test_backfill_defer_queues_its_window(
    toy_registry: Registry, cli_database: str, capsys: pytest.CaptureFixture[str]
) -> None:
    code = await cli.main_async(
        ["backfill", "toy_source", "--from", "2020-01-01", "--to", "2020-01-31", "--defer"]
    )
    assert code == 0
    assert "queued" in capsys.readouterr().out


async def test_a_busy_source_exits_3(
    toy_registry: Registry,
    cli_env: RunEnvironment,
    toy: RegisteredSource,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Hold the source's lock, as a running worker job would.
    from lawc.runs.locking import source_lock
    from lawc.runs.service import ensure_source

    source_id = await ensure_source(cli_env, toy)
    async with source_lock(cli_env.engine, source_id, toy.key):
        assert await cli.main_async(["run", "toy_source"]) == 3
    assert "already in progress" in capsys.readouterr().err


# --- discover ------------------------------------------------------------------------ #


@pytest.fixture
def discover_api(toy_api: "ToyApi", monkeypatch: pytest.MonkeyPatch) -> "ToyApi":
    """`lawc discover` talks to the toy API, at a pace in memory, and may not open Garage."""

    def no_environment(settings: Settings) -> RunEnvironment:
        raise AssertionError("lawc discover must not open the blob store")

    monkeypatch.setattr(cli, "discovery_transport", toy_api.transport)
    monkeypatch.setattr(cli, "discovery_clock", ManualClock)
    monkeypatch.setattr(cli, "open_environment", no_environment)
    return toy_api


async def test_discover_prints_each_reference_and_the_counts(
    toy_registry: Registry, discover_api: "ToyApi", capsys: pytest.CaptureFixture[str]
) -> None:
    discover_api.add("A", version="A@1")
    discover_api.add("B")
    discover_api.withdraw("C")
    code = await cli.main_async(["discover", "toy_source", "--date", "2026-12-01"])
    assert code == 0
    lines = capsys.readouterr().out.splitlines()
    assert [line.split() for line in lines[:3]] == [
        ["document", "A", "A@1"],
        ["document", "B", "-"],
        ["withdrawn", "C", "-"],
    ]
    assert lines[3] == (
        "3 references (2 documents, 1 withdrawal) for 3 works: toy_source, route changes, "
        "since 2026-12-01T00:00:00+00:00"
    )
    assert lines[4] == "requests: ok 1"


async def test_discover_downloads_no_document(
    toy_registry: Registry, discover_api: "ToyApi"
) -> None:
    discover_api.add("A")
    assert await cli.main_async(["discover", "toy_source", "--date", "2026-12-01"]) == 0
    assert [request.url.path for request in discover_api.requests] == ["/changes"]
    assert discover_api.requests[0].url.params["since"] == "2026-12-01T00:00:00+00:00"


async def test_discover_takes_a_route(
    toy_registry: Registry, discover_api: "ToyApi", capsys: pytest.CaptureFixture[str]
) -> None:
    discover_api.add("A")
    code = await cli.main_async(
        ["discover", "toy_source", "--date", "2026-12-01", "--route", "all"]
    )
    assert code == 0
    assert [request.url.path for request in discover_api.requests] == ["/all"]
    assert "route all" in capsys.readouterr().out


async def test_discover_of_an_unknown_source_says_what_to_do(
    toy_registry: Registry, discover_api: "ToyApi", capsys: pytest.CaptureFixture[str]
) -> None:
    assert await cli.main_async(["discover", "nope", "--date", "2026-12-01"]) == 2
    err = capsys.readouterr().err
    assert "lawc: can't discover nope: no source has that key" in err
    assert "toy_source" in err
    assert "lawc sources" in err
    assert discover_api.requests == []


async def test_discover_through_an_unknown_route_lists_the_routes(
    toy_registry: Registry, discover_api: "ToyApi", capsys: pytest.CaptureFixture[str]
) -> None:
    code = await cli.main_async(
        ["discover", "toy_source", "--date", "2026-12-01", "--route", "scrape"]
    )
    assert code == 2
    err = capsys.readouterr().err
    assert "can't discover toy_source through route 'scrape'" in err
    assert "changes, all" in err
    assert discover_api.requests == []


async def test_discover_through_a_backfill_only_route_is_a_usage_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """W32: the same argument check as `lawc run`, before any request."""
    requests: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return httpx2.Response(500)

    monkeypatch.setattr(cli, "discovery_transport", lambda: httpx2.MockTransport(handler))
    monkeypatch.setattr(cli, "discovery_clock", ManualClock)
    args = ["discover", "eu_cellar", "--date", "2026-12-16", "--route", "sparql-acts-in-force"]
    assert await cli.main_async(args) == 2
    err = capsys.readouterr().err
    assert "route sparql-acts-in-force of eu_cellar is for backfill only" in err
    assert requests == []


async def test_discovery_that_breaks_off_exits_1_and_says_why(
    toy_registry: Registry, discover_api: "ToyApi", capsys: pytest.CaptureFixture[str]
) -> None:
    discover_api.add("A")
    discover_api.feed_status = 404  # not retried, so the test takes no time
    assert await cli.main_async(["discover", "toy_source", "--date", "2026-12-01"]) == 1
    err = capsys.readouterr().err
    assert "discovery of toy_source broke off after 0 references" in err
    assert "https://toy.example.test/changes" in err


async def test_discover_needs_a_valid_date(toy_registry: Registry) -> None:
    with pytest.raises(SystemExit) as excinfo:
        await cli.main_async(["discover", "toy_source"])
    assert excinfo.value.code == 2
    with pytest.raises(SystemExit):
        await cli.main_async(["discover", "toy_source", "--date", "11-12-2026"])


# --- new-source and replay ---------------------------------------------------------- #


async def test_new_source_scaffolds_a_package(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert await cli.main_async(["new-source", "demo", "--dest", str(tmp_path)]) == 0
    assert (tmp_path / "demo" / "source.toml").is_file()
    out = capsys.readouterr().out
    assert str(tmp_path / "demo") in out
    assert "docs/sources/README.md" in out
    assert await cli.main_async(["new-source", "demo", "--dest", str(tmp_path)]) == 2


async def test_replay_passes_on_the_toy(
    toy_registry: Registry, capsys: pytest.CaptureFixture[str]
) -> None:
    assert await cli.main_async(["replay", "toy_source"]) == 0
    assert "5/5 fixtures match" in capsys.readouterr().out


@pytest.fixture
def broken_toy(toy: RegisteredSource, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    target = tmp_path / "toy_source"
    shutil.copytree(toy.path, target, ignore=shutil.ignore_patterns("__pycache__"))
    expected = target / "fixtures" / "basic.expected.json"
    data: dict[str, Any] = json.loads(expected.read_text(encoding="utf-8"))
    data["expression"]["title"] = "Wet op het spel"
    expected.write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setattr(cli, "load_registry", lambda: Registry([load_source_package(target)]))
    return target


async def test_replay_shows_the_field_that_differs_and_exits_1(
    broken_toy: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert await cli.main_async(["replay", "toy_source"]) == 1
    out = capsys.readouterr().out
    assert "FAIL    toy_source/basic" in out
    assert "expression.title: expected 'Wet op het spel', got 'Wet op het speelgoed'" in out


async def test_replay_update_rewrites_and_then_passes(
    broken_toy: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert await cli.main_async(["replay", "toy_source", "--update"]) == 0
    assert "UPDATED toy_source/basic" in capsys.readouterr().out
    assert await cli.main_async(["replay", "toy_source", "--case", "basic"]) == 0


async def test_sources_lists_the_registry(
    toy_registry: Registry, capsys: pytest.CaptureFixture[str]
) -> None:
    assert await cli.main_async(["sources"]) == 0
    out = capsys.readouterr().out
    assert "toy_source" in out
    assert "30 4 * * *" in out
    assert "disabled" in out


async def test_sources_says_when_there_are_none(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "load_registry", lambda: Registry([]))
    assert await cli.main_async(["sources"]) == 0
    assert "no sources registered yet" in capsys.readouterr().out


# --- processes ---------------------------------------------------------------------- #


def test_main_without_a_command_exits_with_usage(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        cli.main([])
    assert excinfo.value.code == 2
    assert "worker" in capsys.readouterr().err


@pytest.fixture
def no_logging_setup(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(cli, "configure_logging", lambda level: None)
    yield


def test_api_and_worker_dispatch(monkeypatch: pytest.MonkeyPatch, no_logging_setup: None) -> None:
    calls: list[str] = []
    monkeypatch.setattr(cli, "run_api", lambda settings: calls.append("api"))

    async def fake_worker(settings: Settings) -> None:
        calls.append("worker")

    monkeypatch.setattr(cli, "run_worker", fake_worker)
    assert cli.main(["api"]) == 0
    assert cli.main(["worker"]) == 0
    assert calls == ["api", "worker"]


async def test_the_worker_serves_metrics_and_stops_when_idle(
    cli_database: str, no_logging_setup: None
) -> None:
    settings = Settings(_env_file=None, database_url=cli_database, metrics_port=0)
    served: list[str] = []

    def on_started(port: int) -> None:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=5) as response:
            served.append(response.read().decode())

    await worker_module.run_worker(
        settings,
        Registry([]),
        wait=False,
        install_signal_handlers=False,
        on_started=on_started,
    )
    assert "lawc_build_info" in served[0]


@pytest.mark.parametrize("error", [None, OSError("the database went away")])
async def test_a_stop_promises_only_what_every_command_can_keep(
    error: Exception | None, caplog: pytest.LogCaptureFixture
) -> None:
    """`compare` has no run, and a run that publishes already does not end as cancelled."""

    async def work() -> int:
        os.kill(os.getpid(), signal.SIGTERM)
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            if error is not None:
                raise error from None
            raise
        return 0

    assert await cli._until_stopped(work()) == cli.EXIT_STOPPED
    said = [record.getMessage() for record in caplog.records]
    assert "stopping, as SIGTERM asks: no new request goes out" in said
    assert not any("runs cancel" in line or "as cancelled" in line for line in said)
    assert any("OSError" in line for line in said) == (error is not None)
