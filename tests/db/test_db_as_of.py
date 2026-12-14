"""`as_of` selection (W3 acceptance criterion 2, F3, F14).

The rule under test (docs/data-model.md §4): intervals are half-open `[from, to)`, an
open end is NULL, and when several expressions of one work and language contain the date,
the latest start wins, then the latest observation, then the highest id.
"""

from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from lawc.db.models import Expression, ProvisionVersion, Work
from lawc.db.repository import Repository, TimeAxis

MakeWork = Callable[..., Awaitable[Work]]
MakeExpression = Callable[..., Awaitable[Expression]]
AddProvisions = Callable[..., Awaitable[list[ProvisionVersion]]]


def _at(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, 6, 0, tzinfo=UTC)


async def _as_of_id(
    repo: Repository, work: Work, on: date, *, language: str = "nl", by: TimeAxis = "validity"
) -> int | None:
    expression = await repo.expression_as_of(work.id, on, language, by=by)
    return None if expression is None else expression.id


async def test_future_dated_eu_consolidation_is_stored_now_and_served_from_its_date(
    session: AsyncSession, make_work: MakeWork, make_expression: MakeExpression
) -> None:
    """F3: `02006L0112-20300701` is valid from 2030-07-01 and was observed on 2026-12-11."""
    repo = Repository(session)
    work = await make_work(
        native_id="cellar:2006-112", jurisdiction="EU", aliases={"celex": "32006L0112"}
    )
    current = await make_expression(
        work=work,
        language="en",
        native_id="02006L0112-20250101",
        valid_from=date(2025, 1, 1),
        observed_at=_at(date(2025, 1, 15)),
    )
    future = await make_expression(
        work=work,
        language="en",
        native_id="02006L0112-20300701",
        valid_from=date(2030, 7, 1),
        observed_at=_at(date(2026, 12, 11)),
    )

    # Stored as soon as it was observed, years before it is valid.
    stored = await repo.expressions_of(work.id, language="en")
    assert [e.id for e in stored] == [current.id, future.id]
    assert stored[1].observed_at.date() == date(2026, 12, 11)

    expected = {
        date(2024, 12, 31): None,  # before the first consolidation
        date(2025, 1, 1): current.id,  # at its start
        date(2026, 12, 14): current.id,  # today: the 2030 text is not served yet
        date(2030, 6, 30): current.id,  # the day before the future consolidation
        date(2030, 7, 1): future.id,  # at its start
        date(2030, 7, 2): future.id,  # after it
    }
    for on, want in expected.items():
        assert await _as_of_id(repo, work, on, language="en") == want, on
    # No Dutch expression was stored, so a Dutch read finds nothing.
    assert await _as_of_id(repo, work, date(2030, 7, 1), language="nl") is None


async def test_nl_version_closed_after_the_fact(
    session: AsyncSession, make_work: MakeWork, make_expression: MakeExpression
) -> None:
    """F14: BWB sets an end date on an old version later, without an event-file entry."""
    repo = Repository(session)
    work = await make_work(native_id="BWBR0001886", aliases={"bwb": "BWBR0001886"})
    old = await make_expression(
        work=work,
        native_id="2020-01-01_0",
        valid_from=date(2020, 1, 1),
        observed_at=_at(date(2020, 1, 2)),
    )
    new = await make_expression(
        work=work,
        native_id="2025-07-01_0",
        valid_from=date(2025, 7, 1),
        observed_at=_at(date(2025, 6, 20)),
    )

    # Before the source closes the old version, both are open-ended and overlap from
    # 2025-07-01: the later start wins, so the new version is served from its first day.
    before_close = {
        date(2019, 12, 31): None,
        date(2020, 1, 1): old.id,
        date(2025, 6, 30): old.id,
        date(2025, 7, 1): new.id,
        date(2025, 7, 2): new.id,
    }
    for on, want in before_close.items():
        assert await _as_of_id(repo, work, on) == want, on

    # BWB's einddatum 2025-06-30 is inclusive; stored as the exclusive 2025-07-01.
    # Updated in place: no new expression row.
    count_before = await session.scalar(select(func.count()).select_from(Expression))
    old.valid_to = date(2025, 7, 1)
    await session.flush()
    assert await session.scalar(select(func.count()).select_from(Expression)) == count_before

    for on, want in before_close.items():
        assert await _as_of_id(repo, work, on) == want, on

    # The law is then repealed: the new version closes with no successor.
    new.valid_to = date(2026, 1, 1)
    await session.flush()
    after_repeal = {
        date(2025, 12, 31): new.id,  # last day in force
        date(2026, 1, 1): None,  # at the exclusive end
        date(2026, 1, 2): None,  # after it
    }
    for on, want in after_repeal.items():
        assert await _as_of_id(repo, work, on) == want, on


async def test_a_later_observation_of_the_same_window_supersedes(
    session: AsyncSession, make_work: MakeWork, make_expression: MakeExpression
) -> None:
    repo = Repository(session)
    work = await make_work(native_id="w")
    first = await make_expression(
        work=work, valid_from=date(2024, 1, 1), observed_at=_at(date(2024, 1, 2))
    )
    reissued = await make_expression(
        work=work, valid_from=date(2024, 1, 1), observed_at=_at(date(2024, 3, 1))
    )
    assert await _as_of_id(repo, work, date(2024, 6, 1)) == reissued.id
    assert first.id < reissued.id
    # Same start and same observation time: the newer row wins, so the answer is stable.
    tie = await make_expression(
        work=work, valid_from=date(2024, 1, 1), observed_at=_at(date(2024, 3, 1))
    )
    assert await _as_of_id(repo, work, date(2024, 6, 1)) == tie.id


async def test_a_backfilled_older_version_does_not_hide_the_newer_one(
    session: AsyncSession, make_work: MakeWork, make_expression: MakeExpression
) -> None:
    """Observation order is not validity order: a backfill observes old versions last."""
    repo = Repository(session)
    work = await make_work(native_id="w")
    newer = await make_expression(
        work=work, valid_from=date(2024, 1, 1), observed_at=_at(date(2026, 12, 1))
    )
    older = await make_expression(
        work=work, valid_from=date(2018, 1, 1), observed_at=_at(date(2026, 12, 14))
    )
    assert await _as_of_id(repo, work, date(2025, 1, 1)) == newer.id
    assert await _as_of_id(repo, work, date(2019, 1, 1)) == older.id


async def test_efficacy_can_differ_from_validity(
    session: AsyncSession, make_work: MakeWork, make_expression: MakeExpression
) -> None:
    """The GDPR entered into force on 2016-05-24 and applies from 2018-05-25."""
    repo = Repository(session)
    work = await make_work(native_id="cellar:gdpr", jurisdiction="EU")
    gdpr = await make_expression(
        work=work,
        language="en",
        valid_from=date(2016, 5, 24),
        valid_to=date(2030, 1, 1),
        efficacy_from=date(2018, 5, 25),
    )
    by_validity = {date(2016, 5, 23): None, date(2016, 5, 24): gdpr.id, date(2017, 1, 1): gdpr.id}
    by_efficacy = {
        date(2017, 1, 1): None,
        date(2018, 5, 24): None,
        date(2018, 5, 25): gdpr.id,
        date(2029, 12, 31): gdpr.id,
        # No declared efficacy end: it ends with validity.
        date(2030, 1, 1): None,
    }
    for on, want in by_validity.items():
        assert await _as_of_id(repo, work, on, language="en") == want, on
    for on, want in by_efficacy.items():
        assert await _as_of_id(repo, work, on, language="en", by="efficacy") == want, on


async def test_efficacy_defaults_to_validity_when_not_declared(
    session: AsyncSession, make_work: MakeWork, make_expression: MakeExpression
) -> None:
    repo = Repository(session)
    work = await make_work(native_id="w")
    expression = await make_expression(
        work=work, valid_from=date(2020, 1, 1), valid_to=date(2021, 1, 1)
    )
    for on, want in {
        date(2019, 12, 31): None,
        date(2020, 1, 1): expression.id,
        date(2021, 1, 1): None,
    }.items():
        assert await _as_of_id(repo, work, on, by="efficacy") == want


async def test_an_unknown_axis_is_refused(session: AsyncSession, make_work: MakeWork) -> None:
    work = await make_work(native_id="w")
    with pytest.raises(ValueError, match="validity"):
        await Repository(session).expression_as_of(
            work.id,
            date(2026, 1, 1),
            "nl",
            by="observed",  # type: ignore[arg-type]
        )


async def test_provision_text_follows_the_validity_boundary(
    session: AsyncSession,
    make_work: MakeWork,
    make_expression: MakeExpression,
    add_provisions: AddProvisions,
) -> None:
    repo = Repository(session)
    work = await make_work(native_id="BWBR0001886")
    old = await make_expression(work=work, valid_from=date(2020, 1, 1), valid_to=date(2025, 7, 1))
    new = await make_expression(work=work, valid_from=date(2025, 7, 1))
    [old_art1, old_art2] = await add_provisions(
        expression=old, provisions=[("art1", "Oude tekst."), ("art2", "Ongewijzigd.")]
    )
    [new_art1, new_art2] = await add_provisions(
        expression=new, provisions=[("art1", "Nieuwe tekst."), ("art2", "Ongewijzigd.")]
    )
    # An unchanged article keeps one deduplicated version across both expressions.
    assert new_art2.id == old_art2.id
    assert new_art1.id != old_art1.id

    before = await repo.provision_as_of(work.id, "art1", date(2025, 6, 30), "nl")
    at = await repo.provision_as_of(work.id, "art1", date(2025, 7, 1), "nl")
    assert before is not None
    assert at is not None
    assert (before.text, before.expression_id) == ("Oude tekst.", old.id)
    assert (at.text, at.expression_id) == ("Nieuwe tekst.", new.id)
    assert await repo.provision_as_of(work.id, "art9", date(2025, 7, 1), "nl") is None
    assert await repo.provision_as_of(work.id, "art1", date(2019, 1, 1), "nl") is None
