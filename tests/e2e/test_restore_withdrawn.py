"""A publication the repository removes and adds again comes back (W24).

The repository replaces a publication by removing its manifestations and adding them
again, minutes apart (recorded: `h-tk-20252026-57-6` on 2026-12-14). W20 withdraws a work
only once its XML answers 404 or 410, but inside the gap it can: the work is tombstoned
with a `withdrawn` event. Before W24 every later document of a tombstoned work was
skipped, so the re-added publication was never collected again.

End to end on a private Postgres database, with the real nl_op collector discovering
through the mock repository (`tests/collectors/nl_op/conftest.py`, no network), the
health evaluator judging and the pipeline publishing:

1. **2026-12-10.** Thirty Staatscourant notices are published: `VICTIM` and 29
   stand-ins (the Staatscourant golden fixture's XML and recorded metadata under each
   identifier), so one withdrawal is 3% of the collection, under nl_op's change
   threshold of 5%.
2. **2026-12-11, in the gap.** The event file holds the victim's recorded `Verwijderd`
   lines from 2026-12-11 and its XML answers 404: the work is withdrawn.
3. **2026-12-11, after the gap.** The same event file now ends with the victim's
   `Toegevoegd` lines, and its XML is served again: the work is collected again,
   restored with one `added` event, and every `Repository` read serves it.
4. **A takedown.** The owner takes the work down; the next run sees the publication
   again and changes nothing.
"""

from collections.abc import Callable
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from lawc.collectors.registry import RegisteredSource
from lawc.db.models import ChangeEvent, ChangeKind, RunVerdict, Tombstone, TombstoneReason, Work
from lawc.db.repository import Repository
from lawc.pipeline import run_pipeline
from lawc.pipeline.publish import takedown

if TYPE_CHECKING:
    from tests.e2e.conftest import MakeEnvironment

VICTIM = "stcrt-2026-29643"
OTHERS = [f"stcrt-2026-2{n:04d}" for n in range(9001, 9030)]  # 29 stand-in notices
SINCE = datetime(2026, 12, 11, tzinfo=UTC)


def readded(identifier: str, at: str) -> list[str]:
    """The `Toegevoegd` lines of the text manifestations the recorded file removed."""
    base = f"stcrt/2026/{identifier}/1"
    return [
        f'  <event itempath="{base}/{m}" itemname="{identifier}.{m}" '
        f'time_created="{at}" action="Toegevoegd" />'
        for m in ("odt", "xml", "html")
    ]


async def test_a_publication_removed_and_added_again_is_collected_again(
    make_env: "MakeEnvironment",
    op_kit: Any,
    nl_op: RegisteredSource,
    pin_today: Callable[[date], None],
) -> None:
    api = op_kit.Api()
    published = []
    for n, identifier in enumerate([VICTIM, *OTHERS]):
        api.files[identifier] = op_kit.fixture_raw("stcrt_rectification")
        api.metadata[identifier] = op_kit.recorded("metadata-stcrt-2026-24909-n1.xml").replace(
            b'content="stcrt-2026-24909-n1"', f'content="{identifier}"'.encode()
        )
        published += op_kit.published("stcrt", "2026", identifier, f"09:{n:02d}:00+01:00")
    api.events["2026-12-10"] = op_kit.event_file("2026-12-10", published)
    env = make_env(api.transport())
    text = api.files[VICTIM]

    # 1. Thirty notices are published.
    pin_today(date(2026, 12, 10))
    first = await run_pipeline(env, nl_op, since=datetime(2026, 12, 10, tzinfo=UTC))
    assert first.publish.verdict is RunVerdict.PUBLISHABLE, first.publish.reason
    assert first.run.fetched == 30
    async with env.session_factory() as session:
        work = await session.scalar(select(Work).where(Work.native_id == VICTIM))
    assert work is not None

    # 2. Inside the gap: the recorded Verwijderd lines, and the XML answers 404 (W20).
    recorded = op_kit.recorded("events-2026-12-11.xml").decode()
    header, _, _ = recorded.partition("\n  <event")
    removed = [line for line in recorded.splitlines() if f"/{VICTIM}/1/" in line]
    assert [line for line in removed if "/1/xml" in line][-1].endswith('action="Verwijderd" />')
    api.events["2026-12-11"] = "\n".join([header, *removed, "</events>"]).encode()
    del api.files[VICTIM]

    pin_today(date(2026, 12, 11))
    second = await run_pipeline(env, nl_op, since=SINCE)
    assert second.publish.verdict is RunVerdict.PUBLISHABLE, second.publish.reason
    assert second.run.withdrawn == 1
    assert second.publish.changes.withdrawn == 1
    async with env.session_factory() as session:
        repo = Repository(session)
        assert await repo.get_work(work.id) is None
        assert await repo.resolve(VICTIM) == []

    # 3. After the gap: the same day's file now adds the text back, and it is served.
    api.events["2026-12-11"] = "\n".join(
        [header, *removed, *readded(VICTIM, "00:04:05.1000000+01:00"), "</events>"]
    ).encode()
    api.files[VICTIM] = text

    third = await run_pipeline(env, nl_op, since=SINCE)
    assert third.publish.verdict is RunVerdict.PUBLISHABLE, third.publish.reason
    assert (third.run.fetched, third.run.withdrawn) == (1, 0)
    changes = third.publish.changes
    assert changes.skipped_withdrawn == 0
    assert changes.events == {"added": 1}
    assert changes.changed_works == 0  # not published before the run: no change

    async with env.session_factory() as session:
        assert (await session.scalars(select(Tombstone))).all() == []
        events = (
            await session.scalars(
                select(ChangeEvent).where(ChangeEvent.work_id == work.id).order_by(ChangeEvent.id)
            )
        ).all()
        repo = Repository(session)
        assert await repo.get_work(work.id) is not None
        [found] = await repo.resolve(VICTIM)
        assert found.id == work.id
        [expression] = await repo.expressions_of(work.id)
        assert expression.native_id == VICTIM
        assert [e.kind for e in await repo.changes_after(0, work_id=work.id)] == [
            ChangeKind.ADDED,
            ChangeKind.WITHDRAWN,
            ChangeKind.ADDED,
        ]
    assert [(e.kind, e.run_id) for e in events] == [
        (ChangeKind.ADDED, first.run.run_id),
        (ChangeKind.WITHDRAWN, second.run.run_id),
        (ChangeKind.ADDED, third.run.run_id),
    ]
    restored = events[-1]
    assert restored.expression_id == expression.id
    assert restored.details["scope"] == "work"
    assert restored.details["restored"] is True

    # 4. A takedown stays down, however often the source serves the publication.
    async with env.session_factory.begin() as session:
        assert await takedown(session, work_id=work.id, note="request") is True
    fourth = await run_pipeline(env, nl_op, since=SINCE)
    assert fourth.publish.verdict is RunVerdict.PUBLISHABLE, fourth.publish.reason
    assert fourth.run.fetched == 1
    assert fourth.publish.changes.skipped_withdrawn == 1
    assert fourth.publish.events == 0
    async with env.session_factory() as session:
        [tombstone] = (await session.scalars(select(Tombstone))).all()
        assert (tombstone.work_id, tombstone.reason) == (work.id, TombstoneReason.TAKEDOWN)
        assert await Repository(session).get_work(work.id) is None
