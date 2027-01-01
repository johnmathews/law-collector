"""A source whose portal asks for a key (docs/operations.md §2.3): what a run does without a
usable one, with one that is refused, and what it stores of it. Every key here is made up."""

import json
import logging
from collections.abc import Callable
from dataclasses import replace
from datetime import date
from typing import TYPE_CHECKING, Any

import httpx2
import pytest
from pydantic import SecretStr
from sqlalchemy import func, select, text

from lawc import cli
from lawc.collectors.registry import RegisteredSource, Registry
from lawc.config import Settings, get_settings
from lawc.db.models import Run, RunKind, RunStatus, RunVerdict
from lawc.fetch import ManualClock
from lawc.health import HealthEvaluator
from lawc.health.triage import Action, TriageDecision
from lawc.pipeline.service import PipelineOutcome, run_pipeline
from lawc.runs.reparse import reparse_run
from lawc.runs.service import RunEnvironment

if TYPE_CHECKING:
    from tests.runs.conftest import ToyApi

KEY = "MADE-UP-KEY.0123456789"
VARIABLE = "LAWC_UK_FCA_HANDBOOK_API_KEY"
WINDOW = (date(2026, 1, 1), date(2026, 1, 1))


def with_key(key: str) -> Settings:
    return Settings(_env_file=None, uk_fca_handbook_api_key=SecretStr(key))


@pytest.fixture
def keyed(toy: RegisteredSource) -> RegisteredSource:
    """The toy source, whose host asks for a key."""
    hosts = {
        host: policy.model_copy(update={"bearer_setting": "uk_fca_handbook_api_key"})
        for host, policy in toy.config.hosts.items()
    }
    return replace(toy, config=toy.config.model_copy(update={"hosts": hosts}))


async def _run(
    env: RunEnvironment, source: RegisteredSource, decisions: list[TriageDecision] | None = None
) -> PipelineOutcome:
    async def triage(decision: TriageDecision) -> None:
        if decisions is not None:
            decisions.append(decision)

    return await run_pipeline(
        env,
        source,
        kind=RunKind.BACKFILL,
        window=WINDOW,
        verdicts=HealthEvaluator(on_triage=triage),
    )


async def _stored(env: RunEnvironment) -> str:
    """All that the database holds of the runs, the requests and the portals."""
    tables = ("run", "fetch_state", "raw_snapshot", "fetch_issue", "fetch_host", "fetch_host_event")
    async with env.session_factory() as session:
        rows = [
            await session.execute(text(f"SELECT to_jsonb(t) FROM {table} t"))  # noqa: S608
            for table in tables
        ]
        return json.dumps([list(found.scalars()) for found in rows])


@pytest.mark.parametrize(
    ("key", "said"),
    [
        ("", f"its key is missing. Set {VARIABLE} and recreate the worker"),
        ("MADE-UP KEY", f"the text in {VARIABLE} is no key"),
    ],
)
async def test_without_a_usable_key_the_run_fails_before_any_request(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    keyed: RegisteredSource,
    toy_api: "ToyApi",
    key: str,
    said: str,
) -> None:
    toy_api.add("A")
    decisions: list[TriageDecision] = []
    env = replace(run_env, settings=with_key(key))
    outcome = await _run(env, keyed, decisions)
    assert toy_api.requests == []
    assert outcome.run.status == RunStatus.FAILED
    error = outcome.run.error or ""
    assert error.startswith(f"PortalKeyError: no request went to toy.example.test: {said}")
    assert outcome.publish.verdict is RunVerdict.QUARANTINED
    # Nobody has to repair the collector: no incident, so no paid session.
    [decision] = decisions
    assert decision.actions == (Action.QUARANTINE, Action.RETRY)
    async with env.session_factory() as session:
        stats = (await session.scalars(select(Run.stats))).one()
    assert (stats["stopped"], stats["fetch_outcomes"]) == ("key", {})
    assert "MADE-UP" not in await _stored(env)

    # The same worker collects the sources that need no key.
    assert (await _run(env, toy)).publish.verdict is RunVerdict.PUBLISHABLE
    assert [request.headers.get("authorization") for request in toy_api.requests] == [None, None]


async def test_with_the_key_the_run_collects(
    run_env: RunEnvironment, keyed: RegisteredSource, toy_api: "ToyApi"
) -> None:
    toy_api.add("A")
    outcome = await _run(replace(run_env, settings=with_key(f"{KEY}\n")), keyed)
    assert outcome.publish.verdict is RunVerdict.PUBLISHABLE, outcome.publish.reason
    sent = [request.headers.get("authorization") for request in toy_api.requests]
    assert sent == [f"Bearer {KEY}"] * 2


async def test_a_refused_key_stops_the_run_and_nothing_stored_holds_it(
    run_env: RunEnvironment,
    keyed: RegisteredSource,
    toy_api: "ToyApi",
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The portal repeats the key in its error page, its headers and a document's address."""
    caplog.set_level(logging.DEBUG)
    toy_api.add("A")
    toy_api.add("B")

    async def portal(request: httpx2.Request) -> httpx2.Response:
        sent = request.headers["authorization"]
        if "/docs/A" in request.url.path:
            page = f"<html><title>{sent}</title></html>"
            return httpx2.Response(404, text=page, headers={"etag": f'"{sent}"'})
        if "/docs/" in request.url.path:
            return httpx2.Response(401, text=f"{sent} expired", headers={"x-sent": sent})
        return await toy_api.handle(request)

    env = replace(run_env, settings=with_key(KEY), transport=httpx2.MockTransport(portal))
    outcome = await _run(env, keyed)
    assert outcome.publish.verdict is RunVerdict.BLOCKED
    assert "the key has expired or is refused" in (outcome.run.error or "")
    stored = await _stored(env)
    assert "the key has expired or is refused" in stored
    assert "MADE-UP" not in stored + caplog.text + repr(outcome)


async def test_a_reparse_needs_no_key(
    run_env: RunEnvironment,
    keyed: RegisteredSource,
    toy_api: "ToyApi",
    real_network: list[httpx2.Request],
) -> None:
    """It sends nothing, so an ended key does not stand in its way."""
    toy_api.add("A", body=b"no JSON")
    toy_api.add("B")
    past = await _run(replace(run_env, settings=with_key(KEY)), keyed)
    asked = len(toy_api.requests)
    outcome = await reparse_run(replace(run_env, settings=with_key("")), keyed, past.run.run_id)
    assert outcome.run.status == RunStatus.SUCCEEDED, outcome.run.error
    assert (len(toy_api.requests), real_network) == (asked, [])
    async with run_env.session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(Run)) == 2


async def test_a_command_says_which_key_is_missing(
    keyed: RegisteredSource,
    toy_api: "ToyApi",
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cli, "load_registry", lambda: Registry([keyed]))
    monkeypatch.setattr(cli, "discovery_transport", toy_api.transport)
    monkeypatch.setattr(cli, "discovery_clock", ManualClock)
    asked = ["discover", "toy_source", "--date", "2026-12-01"]
    assert await cli.main_async(asked) == 2
    err = capsys.readouterr().err
    assert err.startswith("lawc: can't discover toy_source: no request went to toy.example.test")
    assert VARIABLE in err
    assert toy_api.requests == []
    monkeypatch.setenv(VARIABLE, KEY)
    get_settings.cache_clear()
    assert await cli.main_async(asked) == 0
    assert toy_api.requests[0].headers["authorization"] == f"Bearer {KEY}"


@pytest.mark.parametrize("command", ["count", "compare"])
async def test_count_and_compare_say_so_too(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    run_env: RunEnvironment,
    command: str,
) -> None:
    """With the one source that can do both, as if its host asked for a key."""
    requests: list[httpx2.Request] = []

    def portal(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return httpx2.Response(500)

    cellar = Registry.discover().get("eu_cellar")
    hosts = {
        host: policy.model_copy(update={"bearer_setting": "uk_fca_handbook_api_key"})
        for host, policy in cellar.config.hosts.items()
    }
    source = replace(cellar, config=cellar.config.model_copy(update={"hosts": hosts}))
    transport: Callable[[], Any] = lambda: httpx2.MockTransport(portal)  # noqa: E731
    monkeypatch.setattr(cli, "load_registry", lambda: Registry([source]))
    monkeypatch.setattr(cli, "discovery_transport", transport)
    monkeypatch.setattr(cli, "discovery_clock", ManualClock)  # so its pace needs no database
    monkeypatch.setattr(cli, "open_environment", lambda _: replace(run_env, transport=transport()))
    route = "sparql-acts-in-force"
    args = {
        "count": ["count", "eu_cellar", "--from", "2026-01-01", "--to", "2026-01-02"],
        "compare": ["compare", "eu_cellar", "--route", route],
    }[command]
    assert await cli.main_async(args) == 2
    assert f"can't {command} eu_cellar: no request went to" in capsys.readouterr().err
    assert requests == []
