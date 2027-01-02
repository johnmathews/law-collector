"""The alerts about compared texts follow the tables, not the minutes that an alert looks back."""

from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from lawc.collectors.registry import RegisteredSource
from lawc.db.models import Run
from lawc.db.models.text_check import CheckState, SettledHow, TextCheck
from lawc.digest import collect
from lawc.digest.facts import AlertFact, Alerts
from lawc.digest.render import text
from lawc.digest.view import build

if TYPE_CHECKING:
    from tests.digest.digest_helpers import AT, HOUR, SINCE
    from tests.digest.test_digest_collect import Sessions
    from tests.digest.test_digest_documents import ID, LAW, Portal
else:  # pytest puts this folder on the path, not the repository
    from digest_helpers import AT, HOUR, SINCE
    from test_digest_collect import Sessions
    from test_digest_documents import ID, LAW, Portal

DIFFERS, FAILED = collect.TEXT_ALERTS
SAYS = {
    CheckState.DIFFERS: "a published text does not say the same as the source's file",
    CheckState.FAILED: "texts are published that could not be compared with the source's files",
}
RULE = {CheckState.DIFFERS: DIFFERS, CheckState.FAILED: FAILED}
BOTH = pytest.mark.parametrize("state", [CheckState.DIFFERS, CheckState.FAILED])


class Texts(Portal):
    """A source whose texts are compared with their files, and that published one yesterday."""

    async def found(self, state: CheckState) -> None:
        async with self.sessions.begin() as session:
            run = await session.scalar(select(Run.id))
            session.add(
                TextCheck(
                    source_id=self.id,
                    run_id=run,
                    native_id=ID,
                    raw_sha256="a" * 64,
                    state=state,
                    detail="x",
                )
            )

    async def settle(self) -> None:
        async with self.sessions.begin() as session:
            how = SettledHow.BY_HAND
            await session.execute(
                update(TextCheck).values(
                    settled_at=AT, settled_how=how, settled_by="x", settled_why="x"
                )
            )

    async def said(self, *alerts: AlertFact, gap: str | None = None, now: datetime = AT) -> str:
        facts = await collect.collect(
            self.sessions, [self.source], Alerts(alerts, gap), SINCE, AT, clock=lambda: now
        )
        return text(build(facts))


@pytest.fixture
async def eu(sessions: Sessions, source: RegisteredSource) -> Texts:
    class Reads(source.collector_class):  # type: ignore[name-defined,misc]
        second_reading = None

    texts = Texts(sessions, replace(source, collector_class=Reads), "eu_cellar")
    await texts.add()
    await texts.have(LAW, (ID, "en", date(2026, 1, 1)))
    await texts.ran(4, {})
    return texts


def _is_open(said: str, words: str) -> bool:
    return f": {words}\n" in said.partition("\nSOLVED\n")[0]


def _is_solved(said: str, words: str) -> bool:
    return f": {words}\n" in said.partition("\nSOLVED\n")[2]


def firing(state: CheckState, **more: Any) -> AlertFact:
    return AlertFact(RULE[state], {"source": "eu_cellar"}, AT - HOUR, None, **more)


@BOTH
async def test_an_alert_that_still_fires_asks_nothing_once_the_text_is_settled(
    eu: Texts, state: CheckState
) -> None:
    await eu.found(state)
    said = await eu.said(firing(state))
    assert _is_open(said, SAYS[state]) and "1 problem needs you" in said
    await eu.settle()
    said = await eu.said(firing(state))
    assert "No open problems" in said and _is_solved(said, SAYS[state])


@BOTH
async def test_a_text_is_told_before_its_alert_fires(eu: Texts, state: CheckState) -> None:
    assert "compared" not in await eu.said()
    await eu.found(state)
    said = await eu.said()
    assert _is_open(said, SAYS[state]) and "1 problem needs you" in said
    over = replace(firing(state), ended=AT - HOUR / 2)  # an earlier text, settled since
    said = await eu.said(over)
    assert _is_open(said, SAYS[state]) and _is_solved(said, SAYS[state])


async def test_each_alert_has_its_own_figure(eu: Texts) -> None:
    await eu.found(CheckState.FAILED)
    said = await eu.said(firing(CheckState.DIFFERS), firing(CheckState.FAILED))
    assert _is_solved(said, SAYS[CheckState.DIFFERS])
    assert _is_open(said, SAYS[CheckState.FAILED])


async def test_a_finding_that_a_run_could_not_save_counts(eu: Texts) -> None:
    """Nobody compared that text, so the alert is right. It has no row in `text_check`."""
    unsaved = {"second_reading": {"unsaved": {ID: ["a" * 64, "differs"]}}}
    await eu.ran(3, unsaved)
    said = await eu.said(firing(CheckState.FAILED))
    assert _is_open(said, SAYS[CheckState.FAILED])


async def test_the_alert_decides_when_the_tables_cannot_be_asked(
    eu: Texts, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def fails(session: AsyncSession, _: RegisteredSource) -> dict[str, int]:
        await session.execute(select(1 / (select(Run.id).limit(1).scalar_subquery() * 0)))
        return {}

    monkeypatch.setattr(collect, "open_text_figures", fails)
    said = await eu.said(firing(CheckState.FAILED))
    assert _is_open(said, SAYS[CheckState.FAILED])
    assert any(r.levelname == "ERROR" and r.exc_info for r in caplog.records)


async def test_an_old_day_and_a_silent_grafana_are_left_as_they_are(eu: Texts) -> None:
    """The tables know only now. And without Grafana nobody knows since when: the email says that
    alerts are missing."""
    later = AT + timedelta(days=2)
    assert "FOR YOU TO DO" in await eu.said(firing(CheckState.FAILED), now=later)
    await eu.found(CheckState.FAILED)
    assert SAYS[CheckState.FAILED] not in await eu.said(gap="Grafana did not answer")


@pytest.mark.parametrize("config", [{"enabled": False}, {"collect_only": True}])
async def test_a_source_without_figures_in_the_metrics_keeps_its_alerts(
    eu: Texts, config: dict[str, bool]
) -> None:
    """The worker gives the figures of a source that is switched on and public, and of no other."""
    eu.source = replace(eu.source, config=eu.source.config.model_copy(update=config))
    assert "FOR YOU TO DO" in await eu.said(firing(CheckState.FAILED))  # though the figure is 0
    await eu.found(CheckState.FAILED)
    assert SAYS[CheckState.FAILED] not in await eu.said()


async def test_a_source_that_compares_nothing_keeps_its_alert(
    sessions: Sessions, source: RegisteredSource, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(source.collector_class, "checks", None)
    plain = Texts(sessions, source, "eu_cellar")
    await plain.add()
    assert "FOR YOU TO DO" in await plain.said(firing(CheckState.FAILED))
