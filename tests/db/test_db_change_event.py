"""change_event: append-only, written only for publishable runs, cursor in commit order."""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import date

import pytest
from sqlalchemy import delete, insert, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool
from sqlalchemy.sql.dml import ReturningInsert

from lawc.db.models import (
    ChangeEvent,
    ChangeKind,
    Expression,
    ProvisionVersion,
    Run,
    RunVerdict,
    Source,
    Work,
)

MakeWork = Callable[..., Awaitable[Work]]
MakeExpression = Callable[..., Awaitable[Expression]]
AddProvisions = Callable[..., Awaitable[list[ProvisionVersion]]]


async def _run(session: AsyncSession, source: Source, verdict: RunVerdict | None) -> Run:
    run = Run(source_id=source.id, verdict=verdict)
    session.add(run)
    await session.flush()
    return run


async def test_change_events_cannot_be_updated_deleted_or_truncated(
    session: AsyncSession, source: Source, make_work: MakeWork
) -> None:
    work = await make_work(native_id="w")
    run = await _run(session, source, RunVerdict.PUBLISHABLE)
    event = ChangeEvent(kind=ChangeKind.ADDED, work_id=work.id, run_id=run.id)
    session.add(event)
    await session.flush()

    for statement in (
        update(ChangeEvent).where(ChangeEvent.id == event.id).values(details={"edited": True}),
        delete(ChangeEvent).where(ChangeEvent.id == event.id),
        text("TRUNCATE change_event"),
    ):
        with pytest.raises(IntegrityError, match="append-only"):
            async with session.begin_nested():
                await session.execute(statement)

    event_id = event.id
    session.expire(event)
    assert await session.scalar(select(ChangeEvent.details).where(ChangeEvent.id == event_id)) == {}


@pytest.mark.parametrize(
    "verdict", [None, RunVerdict.QUARANTINED, RunVerdict.HELD, RunVerdict.BLOCKED]
)
async def test_events_need_a_publishable_run(
    session: AsyncSession, source: Source, make_work: MakeWork, verdict: RunVerdict | None
) -> None:
    work = await make_work(native_id="w")
    run = await _run(session, source, verdict)
    with pytest.raises(IntegrityError, match="publishable"):
        async with session.begin_nested():
            session.add(ChangeEvent(kind=ChangeKind.ADDED, work_id=work.id, run_id=run.id))
            await session.flush()


async def test_publishable_runs_and_runless_takedowns_may_write_events(
    session: AsyncSession, source: Source, make_work: MakeWork
) -> None:
    work = await make_work(native_id="w")
    run = await _run(session, source, None)
    # The verdict can be decided in the same transaction that publishes. Flush it first:
    # the models declare no relationships, so one flush does not order run before event.
    run.verdict = RunVerdict.PUBLISHABLE
    await session.flush()
    session.add(ChangeEvent(kind=ChangeKind.ADDED, work_id=work.id, run_id=run.id))
    session.add(ChangeEvent(kind=ChangeKind.WITHDRAWN, work_id=work.id, run_id=None))
    await session.flush()
    kinds = await session.scalars(select(ChangeEvent.kind).order_by(ChangeEvent.id))
    assert kinds.all() == [ChangeKind.ADDED, ChangeKind.WITHDRAWN]


async def test_a_modification_must_change_the_version(
    session: AsyncSession,
    make_work: MakeWork,
    make_expression: MakeExpression,
    add_provisions: AddProvisions,
) -> None:
    work = await make_work(native_id="w")
    expression = await make_expression(work=work, valid_from=date(2026, 1, 1))
    [version] = await add_provisions(expression=expression, provisions=[("art1", "text")])
    with pytest.raises(IntegrityError):
        async with session.begin_nested():
            session.add(
                ChangeEvent(
                    kind=ChangeKind.MODIFIED,
                    work_id=work.id,
                    expression_id=expression.id,
                    provision_id=version.provision_id,
                    provision_version_id=version.id,
                    previous_provision_version_id=version.id,
                )
            )
            await session.flush()


async def test_a_withdrawal_carries_no_provision_text(
    session: AsyncSession,
    make_work: MakeWork,
    make_expression: MakeExpression,
    add_provisions: AddProvisions,
) -> None:
    work = await make_work(native_id="w")
    expression = await make_expression(work=work, valid_from=date(2026, 1, 1))
    [version] = await add_provisions(expression=expression, provisions=[("art1", "text")])
    with pytest.raises(IntegrityError):
        async with session.begin_nested():
            session.add(
                ChangeEvent(
                    kind=ChangeKind.WITHDRAWN, work_id=work.id, provision_version_id=version.id
                )
            )
            await session.flush()


async def test_the_cursor_follows_commit_order_under_concurrent_writers(
    fresh_database_url: str,
) -> None:
    """A reader paging by id never skips: a later writer waits, so its ids are higher.

    Without the serialising trigger, the second writer would take id 2 while the first is
    still open, commit first, and a reader that saw id 2 would never see id 3 appear
    below its cursor.
    """
    engine = create_async_engine(fresh_database_url, poolclass=NullPool)
    try:
        async with engine.begin() as conn:
            source_id = (
                await conn.execute(
                    insert(Source).values(key="s", name="S", jurisdiction="NL").returning(Source.id)
                )
            ).scalar_one()
            work_id = (
                await conn.execute(
                    insert(Work)
                    .values(source_id=source_id, jurisdiction="NL", native_id="w", type="act")
                    .returning(Work.id)
                )
            ).scalar_one()
            run_id = (
                await conn.execute(
                    insert(Run)
                    .values(source_id=source_id, verdict=RunVerdict.PUBLISHABLE)
                    .returning(Run.id)
                )
            ).scalar_one()

        def event() -> ReturningInsert[tuple[int]]:
            return (
                insert(ChangeEvent)
                .values(kind=ChangeKind.ADDED, work_id=work_id, run_id=run_id)
                .returning(ChangeEvent.id)
            )

        async with engine.connect() as first, engine.connect() as second:
            await first.begin()
            first_id = (await first.execute(event())).scalar_one()

            await second.begin()
            await second.execute(text("SET LOCAL lock_timeout = '10s'"))
            waiting = asyncio.create_task(second.execute(event()))
            await asyncio.sleep(0.5)
            assert not waiting.done(), "a second writer must wait for the first to commit"

            later_id = (await first.execute(event())).scalar_one()
            await first.commit()
            second_id = (await waiting).scalar_one()
            await second.commit()

        assert first_id < later_id < second_id
    finally:
        await engine.dispose()
