"""The daily email's jobs, against the real job table: once a day, and again after a failure."""

import json
import logging
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx2
import pytest
from procrastinate import App
from procrastinate.jobs import Status
from prometheus_client import REGISTRY
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lawc.collectors.registry import RegisteredSource, Registry
from lawc.config import Settings
from lawc.digest.facts import AMSTERDAM
from lawc.digest.jobs import (
    CRON,
    DIGEST_QUEUE,
    DUE_TASK,
    LAST_SENT,
    PERIODIC_ID,
    SEND_TASK,
    last_sent_day,
    moment_of,
    restore_last_sent,
)
from lawc.digest.service import DigestService
from lawc.runs import worker as worker_module
from lawc.runs.jobs import conninfo_from_url, create_app

if TYPE_CHECKING:
    from tests.digest.digest_helpers import AT, GRAFANA, Grafana
else:  # pytest puts this folder on the path, not the repository
    from digest_helpers import AT, GRAFANA, Grafana

Sessions = async_sessionmaker[AsyncSession]
DAY = date(2026, 12, 29)
LOOK = int(AT.timestamp())
KEY = "re_not_a_real_key"
TO = "owner@example.test"
MAIL: dict[str, Any] = {
    "digest_resend_api_key": SecretStr(KEY),
    "digest_from": "daily@example.test",
    "digest_to": TO,
    "digest_grafana_url": GRAFANA,
}


class Mail:
    """Grafana and Resend. `status` is what Resend answers."""

    def __init__(self, grafana: Grafana) -> None:
        self.grafana = grafana
        self.status = 200
        self.sent: list[httpx2.Request] = []

    def answer(self, request: httpx2.Request) -> httpx2.Response:
        if request.url.host != "api.resend.com":
            return self.grafana.answer(request)
        self.sent.append(request)
        body = {"id": "1"} if self.status == 200 else {"name": "oops", "message": TO}
        return httpx2.Response(self.status, json=body)


@pytest.fixture
def mail(grafana: Grafana) -> Mail:
    return Mail(grafana)


@pytest.fixture(autouse=True)
def _nothing_sent_yet() -> Iterator[None]:
    LAST_SENT.set(0)
    yield
    LAST_SENT.set(0)


@pytest.fixture
async def app(
    fresh_database_url: str, sessions: Sessions, source: RegisteredSource, mail: Mail
) -> AsyncIterator[App]:
    service = DigestService(
        Settings(_env_file=None, **MAIL),
        sessions,
        [source],
        transport=httpx2.MockTransport(mail.answer),
        clock=lambda: AT + timedelta(minutes=1),
        pause=0,
    )
    app = create_app(
        conninfo=conninfo_from_url(fresh_database_url),
        registry=Registry([]),
        environment=None,
        digest=lambda: service,
    )
    # Only the looks of the tests: a worker would add one for the real time of day.
    app.periodic_registry.periodic_tasks.clear()
    async with app.open_async():
        yield app


async def _look(app: App, moment: int = LOOK) -> None:
    """One look at `moment`, and what it queued."""
    await app.tasks[DUE_TASK].defer_async(timestamp=moment)
    await app.run_worker_async(queues=[DIGEST_QUEUE], wait=False, install_signal_handlers=False)


async def _sends(app: App) -> list[str]:
    jobs = await app.job_manager.list_jobs_async(task=SEND_TASK)
    return [job.status for job in sorted(jobs, key=lambda job: job.id or 0) if job.status]


def _count(result: str) -> float:
    return REGISTRY.get_sample_value("lawc_digest_sends_total", {"result": result}) or 0


async def test_the_email_of_a_day_is_sent_once(app: App, mail: Mail) -> None:
    sent = _count("sent")
    for quarter in range(3):
        await _look(app, LOOK + quarter * 900)
    assert len(mail.sent) == 1 and await _sends(app) == [Status.SUCCEEDED.value]
    assert _count("sent") == sent + 1
    assert datetime.now(UTC).timestamp() - LAST_SENT._value.get() < 60
    subject = json.loads(mail.sent[0].content)["subject"]
    assert subject == "[law-collector] Tue 29 Dec: Nothing needs you"
    await _look(app, LOOK + 86_400)
    assert len(mail.sent) == 2


async def test_an_email_that_was_refused_is_tried_again_and_says_the_same(
    app: App, mail: Mail, caplog: pytest.LogCaptureFixture
) -> None:
    failed = _count("failed")
    mail.status = 500
    await _look(app)
    await _look(app, LOOK + 900)
    assert await _sends(app) == [Status.FAILED.value] * 2
    assert _count("failed") == failed + 2
    assert LAST_SENT._value.get() == 0
    assert "HTTP 500, oops" in caplog.text
    assert KEY not in caplog.text and TO not in caplog.text
    mail.status = 200
    await _look(app, LOOK + 1800)
    assert (await _sends(app))[-1] == Status.SUCCEEDED.value
    # The same email under the same key, so a mail service that did send it sends no second.
    assert len({request.headers["idempotency-key"] for request in mail.sent}) == 1


async def test_a_silent_grafana_does_not_stop_the_email(app: App, mail: Mail) -> None:
    mail.grafana.status = 503
    await _look(app)
    (request,) = mail.sent
    assert json.loads(request.content)["subject"].endswith("Could not check everything")


async def test_an_email_that_waits_or_is_being_sent_is_not_queued_again(app: App) -> None:
    await app.configure_task(SEND_TASK, queueing_lock="other").defer_async(day=DAY.isoformat())
    worker = await app.job_manager.register_worker()
    job = await app.job_manager.fetch_job(queues=[DIGEST_QUEUE], worker_id=worker)
    assert job is not None
    await _look(app)
    assert await _sends(app) == [Status.DOING.value]


async def test_a_worker_that_starts_knows_when_the_last_email_was_sent(
    app: App, sessions: Sessions, mail: Mail
) -> None:
    await restore_last_sent(sessions)
    assert LAST_SENT._value.get() == 0  # no email is known: never "sent"
    mail.status = 500
    await _look(app)
    await restore_last_sent(sessions)
    assert LAST_SENT._value.get() == 0  # nor after a failure
    mail.status = 200
    await _look(app, LOOK + 900)
    LAST_SENT.set(0)
    await restore_last_sent(sessions)
    assert datetime.now(UTC).timestamp() - LAST_SENT._value.get() < 60


async def test_the_email_after_days_without_one_starts_at_the_last(
    app: App, sessions: Sessions, mail: Mail
) -> None:
    assert await last_sent_day(sessions, DAY) is None
    await _look(app, LOOK - 2 * 86_400)
    mail.status = 500
    await _look(app, LOOK - 86_400)  # Monday's was refused
    mail.status = 200
    assert await last_sent_day(sessions, DAY) == date(2026, 12, 27)
    await _look(app)
    content = json.loads(mail.sent[-1].content)
    assert "Sun 27 Dec 11:00 to Tue 29 Dec 11:00 CET" in content["text"]
    assert "No email was sent on Mon 28 Dec, so this one covers 2 days." in content["html"]
    # The same day again would say the same: its own email does not count.
    assert await last_sent_day(sessions, DAY) == date(2026, 12, 27)


async def test_a_job_table_that_was_cleaned_reads_as_not_sent(app: App, sessions: Sessions) -> None:
    await _look(app)
    await app.connector.execute_query_async("DELETE FROM procrastinate_jobs")
    LAST_SENT.set(0)
    await restore_last_sent(sessions)
    assert LAST_SENT._value.get() == 0


async def test_a_job_table_that_cannot_be_read_does_not_stop_the_worker(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def broken() -> Any:
        raise OSError("db.example.test")

    await restore_last_sent(broken)  # type: ignore[arg-type]
    assert "the time of the last daily email is not known: OSError" in caplog.text
    assert "db.example.test" not in caplog.text


def _app(**more: Any) -> App:
    return create_app(conninfo="postgresql://x/x", registry=Registry([]), environment=None, **more)


def test_the_look_is_on_the_clock_of_amsterdam_and_only_with_an_email() -> None:
    def periodic(app: App) -> dict[str, tuple[str, str]]:
        return {
            name: (task.cron, str(task.tzinfo))
            for (_, name), task in app.periodic_registry.periodic_tasks.items()
        }

    assert PERIODIC_ID not in periodic(_app())
    assert periodic(_app(digest=lambda: None))[PERIODIC_ID] == (CRON, "Europe/Amsterdam")
    assert moment_of(DAY) == AT and AT.tzinfo is AMSTERDAM


async def test_an_app_without_the_email_can_only_queue_it() -> None:
    with pytest.raises(RuntimeError, match="without the daily email"):
        await _app().tasks[SEND_TASK].func(day="2026-12-29")


@pytest.mark.parametrize(
    ("given", "made", "said"),
    [
        ([], False, "no daily email is sent: LAWC_DIGEST_RESEND_API_KEY"),
        (list(MAIL), True, ""),
        (["digest_resend_api_key", "digest_from", "digest_to"], True, ""),
        (["digest_grafana_url"], False, "LAWC_DIGEST_RESEND_API_KEY, LAWC_DIGEST_FROM"),
        (["digest_resend_api_key"], False, "LAWC_DIGEST_FROM, LAWC_DIGEST_TO not set"),
    ],
)
def test_settings_that_are_not_complete_are_a_warning(
    given: list[str], made: bool, said: str, sessions: Any, caplog: pytest.LogCaptureFixture
) -> None:
    settings = Settings(_env_file=None, **{name: MAIL[name] for name in given})
    with caplog.at_level(logging.INFO, logger="lawc.worker"):
        found = worker_module.daily_email(settings, sessions, Registry([]))
    # Switched off is no fault; half set up is.
    levels = {record.levelno for record in caplog.records}
    assert levels == (set() if made else {logging.WARNING if given else logging.INFO})
    assert (found is not None) == made
    assert (said in caplog.text) if said else (caplog.text == "")
    assert KEY not in caplog.text and GRAFANA not in caplog.text


@pytest.mark.parametrize("complete", [True, False])
async def test_the_worker_schedules_the_email_and_restores_its_time(
    complete: bool, fresh_database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    apps: list[App] = []
    restored: list[Any] = []

    def build(**more: Any) -> App:
        apps.append(create_app(**more))
        return apps[-1]

    async def restore(sessions: Any) -> None:
        restored.append(sessions)

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(worker_module, "create_app", build)
    monkeypatch.setattr(worker_module, "restore_last_sent", restore)
    monkeypatch.setattr(worker_module, "_run_queue_workers", nothing)
    settings = Settings(
        _env_file=None,
        env="local",
        database_url=fresh_database_url,
        metrics_port=0,
        **(MAIL if complete else {"digest_to": TO}),
    )
    await worker_module.run_worker(settings, Registry([]), wait=False)
    names = [name for _, name in apps[0].periodic_registry.periodic_tasks]
    assert (PERIODIC_ID in names, len(restored)) == (complete, int(complete))


def test_the_alert_counts_from_the_last_email() -> None:
    path = Path(__file__).resolve().parents[2] / "deploy" / "grafana" / "alerts" / "health.json"
    rules = json.loads(path.read_text(encoding="utf-8"))["groups"][0]["rules"]
    (rule,) = [rule for rule in rules if rule["uid"] == "lawc-digest-not-sent"]
    query, threshold = (part["model"] for part in rule["data"])
    assert "lawc_digest_last_sent_timestamp_seconds[1h]" in query["expr"]
    # One day, and the time that the tries of a day take after 11:00 at most fits in it.
    assert threshold["conditions"][0]["evaluator"] == {"params": [26], "type": "gt"}
    # A worker that is gone sends no email either.
    assert (rule["noDataState"], rule["execErrState"]) == ("Alerting", "KeepLast")
