"""The topics' job in the real job table, its metrics, and `lawc topics`."""

import argparse
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from procrastinate import App
from procrastinate.jobs import Status
from prometheus_client import REGISTRY
from pydantic import SecretStr
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lawc import cli
from lawc.collectors.registry import Registry
from lawc.config import Settings
from lawc.db.models.topics import TopicAnswer, TopicTodo
from lawc.runs.jobs import conninfo_from_url, create_app
from lawc.topics.cli import run_topics
from lawc.topics.jobs import CRON, LAST_PASS, TASK, TOPICS_QUEUE, TopicsRuntime
from lawc.topics.work import GIVEN_UP_AFTER

if TYPE_CHECKING:
    from tests.topics.conftest import Jev, Library
else:
    Jev = Library = Any

Sessions = async_sessionmaker[AsyncSession]
KEY = "ts_not_a_real_key"


def _app(url: str, runtime: TopicsRuntime | None) -> App:
    return create_app(
        conninfo=conninfo_from_url(url),
        registry=Registry([]),
        environment=None,
        topics=runtime,
    )


@pytest.fixture
async def app(fresh_database_url: str, sessions: Sessions, jev: Jev) -> AsyncIterator[App]:
    runtime = TopicsRuntime(
        sessions=sessions,
        key=SecretStr(KEY),
        sources=frozenset({"one"}),
        cap=5.0,
        client=jev.client,
    )
    app = _app(fresh_database_url, runtime)
    (periodic,) = app.periodic_registry.periodic_tasks.values()
    assert (periodic.task.name, periodic.cron) == (TASK, CRON)
    assert _metric("lawc_topics_last_pass_timestamp_seconds") > 0
    app.periodic_registry.periodic_tasks.clear()
    async with app.open_async():
        yield app


async def _pass(app: App) -> None:
    await app.tasks[TASK].defer_async(timestamp=0)
    await app.run_worker_async(queues=[TOPICS_QUEUE], wait=False, install_signal_handlers=False)


def _metric(name: str, **labels: str) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0


async def test_a_pass_gives_topics_and_says_how_it_went(
    app: App, library: Library, jev: Jev
) -> None:
    await _pass(app)
    answered = _metric("lawc_topics_documents_total", result="answered")
    await library.add("a", "tax")
    await library.add("b", "bad")
    jev.trouble["bad"] = 422
    await _pass(app)
    assert _metric("lawc_topics_documents_total", result="answered") == answered + 1
    assert _metric("lawc_topics_last_pass_ended", reason="done") == 1
    assert _metric("lawc_topics_waiting") == 1
    assert _metric("lawc_topics_oldest_waiting_timestamp_seconds") > 0
    assert _metric("lawc_topics_failing") == 0
    assert _metric("lawc_topics_spent_dollars") == pytest.approx(4000 * 0.042 / 1_000_000)
    assert _metric("lawc_topics_cap_dollars") == 5
    assert _metric("lawc_topics_last_pass_timestamp_seconds") > 0


async def test_a_source_that_was_switched_off_does_not_wait(
    app: App, sessions: Sessions, library: Library
) -> None:
    await _pass(app)
    work_id = await library.add("a", "tax", source="two")
    async with sessions.begin() as session:
        session.add(TopicTodo(work_id=work_id))
    await _pass(app)
    assert _metric("lawc_topics_waiting") == 0
    assert _metric("lawc_topics_oldest_waiting_timestamp_seconds") == 0


async def test_a_refused_key_shows_and_its_log_does_not_hold_it(
    app: App, library: Library, jev: Jev, caplog: pytest.LogCaptureFixture
) -> None:
    await _pass(app)
    await library.add("a", "tax")
    for name in "bcde":
        await library.add(name, "tax")
    jev.trouble["tax"] = 401
    await _pass(app)
    assert _metric("lawc_topics_last_pass_ended", reason="stopped") == 1
    assert _metric("lawc_topics_last_pass_ended", reason="done") == 0
    assert "some documents got no topics" in caplog.text and KEY not in caplog.text
    jobs = await app.job_manager.list_jobs_async(task=TASK)
    assert {job.status for job in jobs} == {Status.SUCCEEDED.value}


async def test_without_a_key_or_sources_nothing_is_scheduled(
    fresh_database_url: str, sessions: Sessions
) -> None:
    for given in ({}, {"topics_jev_api_key": KEY}, {"topics_sources": "one"}):
        settings = Settings(_env_file=None, **given)  # type: ignore[arg-type]
        assert TopicsRuntime.from_settings(settings, sessions, {"one"}) is None
    settings = Settings(
        _env_file=None, topics_jev_api_key=SecretStr(KEY), topics_sources="one, two"
    )
    runtime = TopicsRuntime.from_settings(settings, sessions, {"one", "two", "three"})
    assert runtime is not None and runtime.sources == {"one", "two"} and runtime.cap == 5
    assert KEY not in repr(runtime)
    LAST_PASS.set(0)
    app = _app(fresh_database_url, None)
    assert not app.periodic_registry.periodic_tasks
    assert _metric("lawc_topics_last_pass_timestamp_seconds") == 0
    async with app.open_async():
        await _pass(app)
        (job,) = await app.job_manager.list_jobs_async(task=TASK)
    assert job.status == Status.FAILED.value


async def test_a_cap_of_zero_is_allowed_to_stop_the_spending(sessions: Sessions) -> None:
    settings = Settings(
        _env_file=None,
        topics_jev_api_key=SecretStr(KEY),
        topics_sources="one",
        topics_month_cap_dollars=0,
    )
    runtime = TopicsRuntime.from_settings(settings, sessions, {"one"})
    assert runtime is not None and runtime.cap == 0


async def test_a_source_that_we_do_not_have_is_named_in_the_log(
    sessions: Sessions, caplog: pytest.LogCaptureFixture
) -> None:
    settings = Settings(_env_file=None, topics_jev_api_key=SecretStr(KEY), topics_sources="one,tow")
    runtime = TopicsRuntime.from_settings(settings, sessions, {"one", "two"})
    assert runtime is not None and runtime.sources == {"one"}
    assert "no source of ours: tow" in caplog.text
    assert TopicsRuntime.from_settings(settings, sessions, {"two"}) is None


async def test_the_metrics_count_this_month_and_set_given_up_documents_apart(
    app: App, sessions: Sessions, library: Library
) -> None:
    await _pass(app)
    await library.add("a", "tax")
    await _pass(app)
    work_id = await library.add("b", "food", event=False)
    async with sessions.begin() as session:
        long_ago = datetime.now(UTC) - timedelta(days=40)
        await session.execute(update(TopicAnswer).values(asked_at=long_ago))
        later = datetime.now(UTC) + timedelta(days=1)
        session.add(TopicTodo(work_id=work_id, tries=GIVEN_UP_AFTER, not_before=later))
    await _pass(app)
    assert _metric("lawc_topics_spent_dollars") == 0
    assert (_metric("lawc_topics_waiting"), _metric("lawc_topics_failing")) == (0, 1)


# --- the command ------------------------------------------------------------------------ #


def _args(*more: str) -> argparse.Namespace:
    return cli._parser().parse_args(["topics", *more])


@pytest.fixture
def settings(fresh_database_url: str) -> Settings:
    return Settings(
        _env_file=None,
        database_url=fresh_database_url,
        topics_jev_api_key=SecretStr(KEY),
        topics_sources="one",
    )


async def test_without_an_amount_the_fill_only_says_what_it_would_cost(
    settings: Settings, library: Library, jev: Jev, capsys: pytest.CaptureFixture[str]
) -> None:
    await library.add("a", "tax")
    assert await run_topics(_args("fill"), settings, {"one"}, print, client=jev.client) == 0
    assert "1 documents have no topics yet" in capsys.readouterr().out
    assert jev.asked == []


async def test_the_fill_leaves_out_a_list_and_apply_counts_again(
    settings: Settings,
    library: Library,
    jev: Jev,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    for name in "abc":
        await library.add(name, "tax")
    (tmp_path / "ids").write_text("b\n\n")
    args = _args("fill", "--max-dollars", "1", "--without", str(tmp_path / "ids"))
    assert await run_topics(args, settings, {"one"}, print, client=jev.client) == 0
    assert "2 answered" in capsys.readouterr().out
    assert await run_topics(_args("apply"), settings, {"one"}, print) == 0
    assert "2 documents counted again, 0 have other topics" in capsys.readouterr().out


async def test_a_fill_that_ends_early_says_why(
    settings: Settings, library: Library, jev: Jev
) -> None:
    await library.add("a", "tax")
    said: list[str] = []
    args = _args("fill", "--max-dollars", "0.001")
    assert await run_topics(args, settings, {"one"}, said.append, client=jev.client) == 1
    assert "the money is spent" in said[-1]
    jev.trouble["tax"] = 401
    for name in "bcde":
        await library.add(name, "tax")
    args = _args("fill", "--max-dollars", "1", "--limit", "5")
    assert await run_topics(args, settings, {"one"}, said.append, client=jev.client) == 1
    assert "ended early" in said[-1] and KEY not in json.dumps(said)


async def test_a_fill_that_cannot_start_is_refused(settings: Settings, tmp_path: Path) -> None:
    said: list[str] = []
    no_sources = settings.model_copy(update={"topics_sources": ""})
    no_key = settings.model_copy(update={"topics_jev_api_key": SecretStr("")})
    paid = _args("fill", "--max-dollars", "1")
    assert await run_topics(paid, no_sources, {"one"}, said.append) == 2
    assert await run_topics(paid, no_key, {"one"}, said.append) == 2
    assert await run_topics(paid, settings, {"two"}, said.append) == 2
    assert "no source of ours: one" in said[-1]
    missing = _args("fill", "--without", str(tmp_path / "none"))
    assert await run_topics(missing, settings, {"one"}, said.append) == 2
    assert [line.split()[0] for line in said[:2]] == [
        "LAWC_TOPICS_SOURCES",
        "LAWC_TOPICS_JEV_API_KEY",
    ]


@pytest.mark.parametrize(
    "wrong",
    [("--max-dollars", "0"), ("--max-dollars", "x"), ("--max-dollars", "nan"), ("--limit", "0")],
)
def test_a_wrong_amount_is_refused(wrong: tuple[str, str]) -> None:
    with pytest.raises(SystemExit):
        _args("fill", *wrong)
