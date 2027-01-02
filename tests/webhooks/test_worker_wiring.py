"""The real worker: a webhook runtime for its app, and one procrastinate worker per queue.

One worker per queue in one process (the queue table is in docs/collectors.md §7), so a
slow webhook receiver never holds up law collection or the dispatcher, and a long run
never holds up webhooks; SIGTERM stops every worker.
"""

import asyncio
import contextlib
import signal
from collections.abc import AsyncIterator, Iterator
from typing import Any

import psycopg
import pytest

from lawc.collectors.registry import Registry
from lawc.config import Settings
from lawc.digest.jobs import DIGEST_QUEUE
from lawc.runs import worker as worker_module
from lawc.runs.jobs import HEAL_QUEUE, QUEUE, TRIAGE_QUEUE, conninfo_from_url
from lawc.topics.jobs import TOPICS_QUEUE
from lawc.webhooks import jobs as webhook_jobs
from lawc.webhooks.jobs import WEBHOOK_QUEUE
from lawc.webhooks.runtime import WebhookRuntime


class _StopError(Exception):
    """Raised by the stand-in create_app, so the worker stops before it opens the queue."""


async def test_the_worker_builds_its_app_with_a_webhook_runtime(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}

    def capture(**kwargs: Any) -> None:
        seen.update(kwargs)
        raise _StopError

    monkeypatch.setattr(worker_module, "create_app", capture)
    settings = Settings(_env_file=None, env="local")
    registry = Registry([])
    with pytest.raises(_StopError):
        await worker_module.run_worker(settings, registry, wait=False)
    factory = seen.get("webhooks")
    assert factory is not None, "the worker's app has no webhook runtime: nothing is delivered"
    runtime = factory()
    assert isinstance(runtime, WebhookRuntime)
    assert runtime.registry is registry


class _FakeApp:
    """Stands in for the procrastinate app: records each worker it is asked to run.

    A worker on a queue in `fail` raises at once; the others return at once when
    `wait=False`, else run until cancelled (as procrastinate's do: cancelling
    `run_worker_async` is its graceful stop).
    """

    def __init__(self, fail: frozenset[str] = frozenset()) -> None:
        self.calls: list[dict[str, Any]] = []
        self.cancelled: list[str] = []
        self.fail = fail

    @contextlib.asynccontextmanager
    async def open_async(self) -> AsyncIterator["_FakeApp"]:
        yield self

    async def run_worker_async(self, **options: Any) -> None:
        self.calls.append(options)
        queues = options.get("queues") or []
        if self.fail.intersection(queues):
            msg = "the webhooks worker broke"
            raise RuntimeError(msg)
        if not options.get("wait", True):
            return
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled.extend(queues)
            raise


def _stand_in(monkeypatch: pytest.MonkeyPatch, app: _FakeApp) -> None:
    async def schema_ready(conninfo: str) -> None:
        return None

    monkeypatch.setattr(worker_module, "create_app", lambda **kwargs: app)
    monkeypatch.setattr(worker_module, "wait_for_queue_schema", schema_ready)


async def test_the_worker_runs_one_procrastinate_worker_per_queue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _FakeApp()
    _stand_in(monkeypatch, app)
    settings = Settings(_env_file=None, metrics_port=0, webhook_concurrency=7)
    await worker_module.run_worker(settings, Registry([]), wait=False)

    dispatch_queue = webhook_jobs.DISPATCH_QUEUE
    by_queue = {tuple(call["queues"]): call for call in app.calls}
    healer_queues = {(TRIAGE_QUEUE,), (HEAL_QUEUE,)}  # W12's, one job at a time each
    others = healer_queues | {(DIGEST_QUEUE,), (TOPICS_QUEUE,)}
    assert set(by_queue) == {(QUEUE,), (WEBHOOK_QUEUE,), (dispatch_queue,)} | others
    assert all(by_queue[queue]["concurrency"] == 1 for queue in others)
    assert len({call["name"] for call in app.calls}) == len(app.calls)
    runs, webhooks = by_queue[(QUEUE,)], by_queue[(WEBHOOK_QUEUE,)]
    dispatcher = by_queue[(dispatch_queue,)]
    assert runs["concurrency"] == 1
    assert webhooks["concurrency"] == 7
    # The dispatcher waits neither behind deliveries nor behind a run.
    assert dispatcher["concurrency"] == 1
    assert len({runs["name"], webhooks["name"], dispatcher["name"]}) == 3
    # The process handles signals once, for both; and wait=False reaches each.
    assert all(call["install_signal_handlers"] is False for call in app.calls)
    assert all(call["wait"] is False for call in app.calls)


def test_webhook_concurrency_defaults_to_four() -> None:
    assert Settings(_env_file=None).webhook_concurrency == 4


async def test_a_queue_worker_that_breaks_stops_the_other_and_the_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _FakeApp(fail=frozenset({WEBHOOK_QUEUE}))
    _stand_in(monkeypatch, app)
    settings = Settings(_env_file=None, metrics_port=0)
    with pytest.raises(RuntimeError, match="webhooks worker broke"):
        await asyncio.wait_for(
            worker_module.run_worker(
                settings, Registry([]), wait=True, install_signal_handlers=False
            ),
            timeout=10,
        )
    others = [q for o in worker_module.queue_workers(settings) for q in o["queues"]]
    assert sorted(app.cancelled) == sorted(q for q in others if q != WEBHOOK_QUEUE)


@contextlib.contextmanager
def _sigterm_recorded() -> Iterator[list[int]]:
    """While inside, a SIGTERM the code under test does not handle is recorded, not fatal
    (it would kill the test process)."""
    caught: list[int] = []
    previous = signal.signal(signal.SIGTERM, lambda signum, frame: caught.append(signum))
    try:
        yield caught
    finally:
        signal.signal(signal.SIGTERM, previous)


async def _workers_registered(conninfo: str) -> int:
    async with await psycopg.AsyncConnection.connect(conninfo) as conn:
        cursor = await conn.execute("SELECT count(*) FROM procrastinate_workers")
        row = await cursor.fetchone()
    return int(row[0]) if row else 0


async def test_sigterm_stops_every_queue_worker(fresh_database_url: str) -> None:
    settings = Settings(
        _env_file=None, env="local", database_url=fresh_database_url, metrics_port=0
    )
    conninfo = conninfo_from_url(fresh_database_url)
    workers = len(worker_module.queue_workers(settings))
    with _sigterm_recorded() as unhandled:
        running = asyncio.create_task(worker_module.run_worker(settings, Registry([])))
        try:
            async with asyncio.timeout(30):
                while await _workers_registered(conninfo) < workers:
                    assert not running.done(), running
                    await asyncio.sleep(0.1)
            signal.raise_signal(signal.SIGTERM)
            await asyncio.wait_for(running, timeout=30)
        finally:
            if not running.done():
                running.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await running
    assert unhandled == []
    assert await _workers_registered(conninfo) == 0  # each unregistered on its way out
