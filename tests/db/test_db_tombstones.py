"""A tombstoned work is excluded from every repository read path (W3 criterion 3, F6).

`READ_PATHS` lists every read path with a call for a live work and a tombstoned one. The
meta-test below fails when `Repository` gains a public read method that is not listed, so
a new read path cannot ship without this check.
"""

import inspect
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from lawc.db.models import (
    ChangeEvent,
    ChangeKind,
    Expression,
    ProvisionVersion,
    Run,
    RunVerdict,
    Source,
    Tombstone,
    TombstoneReason,
    UnappliedEffect,
    Work,
)
from lawc.db.repository import Repository

MakeWork = Callable[..., Awaitable[Work]]
MakeExpression = Callable[..., Awaitable[Expression]]
AddProvisions = Callable[..., Awaitable[list[ProvisionVersion]]]

ON = date(2024, 1, 1)
# Read paths whose job is to report tombstones; they are tested separately below.
TOMBSTONE_LOOKUPS = {"tombstone_for_work", "tombstone_for_expression", "tombstone_for_identifier"}


@dataclass(frozen=True)
class Side:
    work_id: int
    expression_id: int
    native_id: str
    alias: str


@dataclass(frozen=True)
class World:
    live: Side
    dead: Side


async def _seed(
    session: AsyncSession,
    make_work: MakeWork,
    make_expression: MakeExpression,
    add_provisions: AddProvisions,
    run: Run,
    name: str,
) -> Side:
    alias = f"3{name}"
    work = await make_work(native_id=name, aliases={"celex": alias})
    expression = await make_expression(work=work, valid_from=date(2020, 1, 1))
    [art1, _] = await add_provisions(
        expression=expression, provisions=[("art1", f"{name} 1"), ("art2", f"{name} 2")]
    )
    session.add_all(
        [
            UnappliedEffect(
                work_id=work.id,
                language="nl",
                source_ref="e1",
                affecting_ref="ukpga/2026/1",
                run_id=run.id,
            ),
            ChangeEvent(
                kind=ChangeKind.ADDED,
                work_id=work.id,
                expression_id=expression.id,
                provision_id=art1.provision_id,
                provision_version_id=art1.id,
                run_id=run.id,
            ),
        ]
    )
    await session.flush()
    return Side(work.id, expression.id, name, alias)


@pytest.fixture
async def world(
    session: AsyncSession,
    source: Source,
    make_work: MakeWork,
    make_expression: MakeExpression,
    add_provisions: AddProvisions,
) -> World:
    run = Run(source_id=source.id, verdict=RunVerdict.PUBLISHABLE)
    session.add(run)
    await session.flush()
    live = await _seed(session, make_work, make_expression, add_provisions, run, "live")
    dead = await _seed(session, make_work, make_expression, add_provisions, run, "dead")
    session.add_all(
        [
            Tombstone(work_id=dead.work_id, reason=TombstoneReason.SOURCE_WITHDRAWN, run_id=run.id),
            ChangeEvent(kind=ChangeKind.WITHDRAWN, work_id=dead.work_id, run_id=run.id),
        ]
    )
    await session.flush()
    return World(live, dead)


async def _listed(repo: Repository, side: Side) -> list[Work]:
    return [work for work in await repo.list_works() if work.id == side.work_id]


async def _listed_by_jurisdiction(repo: Repository, side: Side) -> list[Work]:
    works = await repo.list_works(jurisdiction="NL", work_type="act")
    return [work for work in works if work.id == side.work_id]


async def _feed(repo: Repository, side: Side) -> list[ChangeEvent]:
    events = await repo.changes_after(0)
    return [e for e in events if e.work_id == side.work_id and e.kind != ChangeKind.WITHDRAWN]


async def _feed_for_work(repo: Repository, side: Side) -> list[ChangeEvent]:
    events = await repo.changes_after(0, work_id=side.work_id)
    return [e for e in events if e.kind != ChangeKind.WITHDRAWN]


ReadPath = Callable[[Repository, Side], Awaitable[object]]
READ_PATHS: list[tuple[str, str, ReadPath]] = [
    ("get_work", "by id", lambda r, s: r.get_work(s.work_id)),
    ("resolve", "by alias", lambda r, s: r.resolve(s.alias)),
    ("resolve", "by alias and scheme", lambda r, s: r.resolve(s.alias, scheme="celex")),
    ("resolve", "by native id", lambda r, s: r.resolve(s.native_id)),
    ("list_works", "all", _listed),
    ("list_works", "filtered", _listed_by_jurisdiction),
    ("expressions_of", "all", lambda r, s: r.expressions_of(s.work_id)),
    ("get_expression", "by id", lambda r, s: r.get_expression(s.expression_id)),
    ("expression_as_of", "validity", lambda r, s: r.expression_as_of(s.work_id, ON, "nl")),
    (
        "expression_as_of",
        "efficacy",
        lambda r, s: r.expression_as_of(s.work_id, ON, "nl", by="efficacy"),
    ),
    ("provisions_of", "by expression", lambda r, s: r.provisions_of(s.expression_id)),
    ("provision_as_of", "by path", lambda r, s: r.provision_as_of(s.work_id, "art1", ON, "nl")),
    ("provision_versions", "by path", lambda r, s: r.provision_versions(s.work_id, "art1")),
    ("changes_after", "whole feed", _feed),
    ("changes_after", "one work", _feed_for_work),
    ("unapplied_effects_of", "by work", lambda r, s: r.unapplied_effects_of(s.work_id, "nl")),
]


def _empty(result: object) -> bool:
    return result is None or result == []


@pytest.mark.parametrize(
    "read_path", [path for _, _, path in READ_PATHS], ids=[f"{m}: {d}" for m, d, _ in READ_PATHS]
)
async def test_read_path_excludes_the_tombstoned_work(
    session: AsyncSession, world: World, read_path: ReadPath
) -> None:
    repo = Repository(session)
    assert not _empty(await read_path(repo, world.live)), "the check must see the live work"
    assert _empty(await read_path(repo, world.dead))


def test_every_public_read_path_is_checked() -> None:
    public = {
        name
        for name, member in inspect.getmembers(Repository, inspect.iscoroutinefunction)
        if not name.startswith("_")
    }
    checked = {name for name, _, _ in READ_PATHS}
    assert public - TOMBSTONE_LOOKUPS == checked


async def test_the_feed_keeps_only_the_withdrawal_of_a_tombstoned_work(
    session: AsyncSession, world: World
) -> None:
    events = await Repository(session).changes_after(0, work_id=world.dead.work_id)
    assert [event.kind for event in events] == [ChangeKind.WITHDRAWN]


async def test_a_tombstoned_expression_is_excluded_and_its_work_stays(
    session: AsyncSession,
    world: World,
    make_expression: MakeExpression,
) -> None:
    repo = Repository(session)
    live = world.live
    work = await session.get(Work, live.work_id)
    assert work is not None
    newer = await make_expression(work=work, valid_from=date(2023, 1, 1), native_id="newer")
    event = ChangeEvent(kind=ChangeKind.ADDED, work_id=live.work_id, expression_id=newer.id)
    session.add(event)
    await session.flush()
    assert (await repo.expression_as_of(live.work_id, ON, "nl")) == newer
    assert event in await repo.changes_after(0, work_id=live.work_id)
    session.add(Tombstone(expression_id=newer.id, reason=TombstoneReason.TAKEDOWN))
    await session.flush()

    as_of = await repo.expression_as_of(live.work_id, ON, "nl")
    assert as_of is not None
    assert as_of.id == live.expression_id
    assert await repo.get_expression(newer.id) is None
    assert await repo.provisions_of(newer.id) == []
    assert [e.id for e in await repo.expressions_of(live.work_id)] == [live.expression_id]
    assert await repo.get_work(live.work_id) is not None
    assert event not in await repo.changes_after(0, work_id=live.work_id)


async def test_tombstone_lookups_report_withdrawn_items(
    session: AsyncSession, world: World
) -> None:
    repo = Repository(session)
    by_work = await repo.tombstone_for_work(world.dead.work_id)
    assert by_work is not None
    assert by_work.reason is TombstoneReason.SOURCE_WITHDRAWN
    assert await repo.tombstone_for_identifier(world.dead.alias) == by_work
    assert await repo.tombstone_for_identifier(world.dead.alias, scheme="celex") == by_work
    assert await repo.tombstone_for_identifier(world.dead.native_id) == by_work
    assert await repo.tombstone_for_expression(world.dead.expression_id) == by_work

    assert await repo.tombstone_for_work(world.live.work_id) is None
    assert await repo.tombstone_for_identifier(world.live.alias) is None
    assert await repo.tombstone_for_identifier("no-such-id") is None
    assert await repo.tombstone_for_expression(world.live.expression_id) is None

    own = Tombstone(expression_id=world.live.expression_id, reason=TombstoneReason.TAKEDOWN)
    session.add(own)
    await session.flush()
    assert await repo.tombstone_for_expression(world.live.expression_id) == own
