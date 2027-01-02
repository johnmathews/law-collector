"""In whatever order the copies of a new source are read, clients see the same in the end (W8).

Invented histories of three days, with texts that are new, corrected, withdrawn or not listed. Each
is read whole without a limit, and then again with a first batch in one of these orders."""

import json
import random
from collections import defaultdict
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import select, text

from lawc.collectors.registry import RegisteredSource
from lawc.db.models import Run, RunVerdict
from lawc.pipeline import release_run
from lawc.pipeline.verdicts import RunReview, Verdict, completion_rule
from lawc.runs.batch_release import release_batch
from lawc.runs.close import close_run
from lawc.runs.collect_only import collect
from lawc.runs.read_copies import CopyRead, read_copy
from lawc.runs.service import RunEnvironment

if TYPE_CHECKING:
    from tests.runs.conftest import ToyApi

ORDERS = ("part", "held", "held_twice", "twice", "closed", "stale", "failed", "between")
Day = list[tuple[str, tuple[str, str] | None]]
"""What the feed names: each document with its start and text, or None when it is withdrawn."""


class Yes:
    """A verdict of its own: the hold rule for many changes is not what is tried here."""

    async def judge(self, review: RunReview) -> Verdict:
        return completion_rule(review) or Verdict(RunVerdict.PUBLISHABLE, "ok")


def history(seed: int) -> list[Day]:
    rnd = random.Random(seed)  # noqa: S311 - a test
    days: list[Day] = []
    now: dict[str, tuple[str, str]] = {}
    gone: set[str] = set()
    for day in range(3):
        start = f"2026-0{day + 1}-01"
        items: Day = []
        for name in "ABCDEF":
            if name not in now:
                if (day == 0 and name != "F") or rnd.random() < 0.6:
                    now[name] = (start, f"Tekst {name} {day}")
                    items.append((name, now[name]))
                continue
            what = rnd.choice(["same", "same", "unlisted", "new", "corrected", "gone"])
            if what == "gone" and name not in gone:
                gone.add(name)
                items.append((name, None))
                continue
            if what == "unlisted" or (name in gone and what in ("same", "gone")):
                continue
            if what == "new":
                now[name] = (start, f"Nieuw {name} {day}")
            elif what == "corrected":
                now[name] = (now[name][0], f"Ander {name} {day}")
            gone.discard(name)
            items.append((name, now[name]))
        days.append(items)
    return days


class Histories:
    """One history in the database, and the readings of its copies."""

    def __init__(self, env: RunEnvironment, toy: RegisteredSource, api: "ToyApi") -> None:
        changes = {"collect_only": True, "read_copies": True}
        self.source = replace(toy, config=toy.config.model_copy(update=changes))
        self.env, self.api = env, api
        self.days: dict[date, int] = {}

    async def copy(self, number: int, day: Day) -> None:
        self.api.items.clear()
        for name, listed in day:
            if listed is None:
                self.api.withdraw(name)
                continue
            start, words = listed
            file = json.loads(self.api.document(name, text=words))
            file |= {"version": f"{name}@{start}", "valid_from": start}
            self.api.add(name, json.dumps(file).encode())
        run_id = (await collect(self.env, self.source)).run.run_id
        ago = {"run": run_id, "ago": timedelta(days=4 - number)}
        async with self.env.session_factory.begin() as session:
            await session.execute(
                text(
                    "UPDATE run SET started_at = started_at - :ago, finished_at = finished_at - "
                    ":ago, stats = jsonb_set(stats, '{copies,began}', to_jsonb((stats #>> "
                    "'{copies,began}')::timestamptz - :ago)) WHERE id = :run"
                ),
                ago,
            )
            await session.execute(
                text("UPDATE fetch_copy SET fetched_at = fetched_at - :ago WHERE run_id = :run"),
                ago,
            )
            started = await session.scalar(select(Run.started_at).where(Run.id == run_id))
        assert started is not None
        self.days[started.astimezone(UTC).date()] = number

    async def read(self, *works: str) -> CopyRead:
        return await read_copy(self.env, self.source, works=works or None, verdicts=Yes())

    async def publish(self, *works: str) -> CopyRead:
        read = await self.read(*works)
        assert read.outcome.publish.verdict is RunVerdict.PUBLISHABLE, read.outcome.publish.reason
        return read

    async def hold(self, *works: str) -> int:
        read = await self.read(*works)
        assert read.outcome.publish.verdict is RunVerdict.HELD
        return read.outcome.run.run_id

    async def release(self, batch: CopyRead) -> None:
        run_id = batch.outcome.run.run_id
        await release_batch(self.env.session_factory, self.source, run_id, by="Ann", why="ok")

    async def forget(self) -> None:
        """Empty this test's own database."""
        async with self.env.session_factory.begin() as session:
            await session.execute(text("ALTER TABLE change_event DISABLE TRIGGER USER"))
            await session.execute(text("TRUNCATE source RESTART IDENTITY CASCADE"))
            await session.execute(text("ALTER TABLE change_event ENABLE TRIGGER USER"))
        self.days.clear()

    def _day(self, at: datetime) -> int:
        return self.days[at.astimezone(UTC).date()]

    async def public(self) -> dict[str, Any]:
        """All texts, withdrawals and events, with the number of a copy in place of each day."""
        async with self.env.session_factory() as session:
            texts = await session.execute(
                text(
                    "SELECT w.native_id AS work, e.native_id, e.valid_from, e.valid_to, e.title, "
                    "e.observed_at, e.retrieved_at, (SELECT string_agg(v.text, '|' ORDER BY "
                    "p.ordinal) FROM expression_provision p JOIN provision_version v ON "
                    "v.id = p.provision_version_id WHERE p.expression_id = e.id) AS words "
                    "FROM expression e JOIN work w ON w.id = e.work_id ORDER BY 1, 2"
                )
            )
            gone = await session.execute(
                text(
                    "SELECT w.native_id AS work, e.native_id, t.reason, t.withdrawn_at "
                    "FROM tombstone t LEFT JOIN work w ON w.id = t.work_id "
                    "LEFT JOIN expression e ON e.id = t.expression_id ORDER BY 1, 2"
                )
            )
            events = defaultdict(list)
            for row in await session.execute(
                text(
                    "SELECT w.native_id AS work, c.kind, c.details, e.native_id FROM "
                    "change_event c JOIN work w ON w.id = c.work_id LEFT JOIN expression e ON "
                    "e.id = c.expression_id ORDER BY c.id"
                )
            ):
                events[row.work].append((row.kind, row.native_id, row.details))
            return {
                "texts": [
                    (*row[:5], self._day(row.observed_at), self._day(row.retrieved_at), row.words)
                    for row in texts
                ],
                "gone": [(*row[:3], self._day(row.withdrawn_at)) for row in gone],
                "events": dict(events),
            }


async def in_order(order: str, made: Histories, days: list[Day]) -> None:
    for number in range(1 if order == "between" else 3):
        await made.copy(number, days[number])
    left, stale = 3, None
    if order == "part":
        await made.release(await made.publish("A", "B", "C"))
    elif order in ("held", "held_twice"):
        held = await made.hold()
        batch = await made.publish("A", "C")
        if order == "held_twice":
            await made.publish("A", "B")
        await made.release(batch)
        await release_run(made.env.session_factory, held)
        left = 2
    elif order == "twice":
        batch = await made.publish("A", "B")
        await made.publish("B", "C")
        await made.publish("A", "B")
        await made.release(batch)
    elif order in ("closed", "stale"):
        large = await made.hold("A", "B", "C", "D")
        await close_run(made.env.engine, made.env.session_factory, large, reason="too many")
        stale = large if order == "stale" else None
        await made.release(await made.publish("D"))
    elif order == "failed":
        assert (await made.read("A", "Z")).outcome.run.status == "failed"
        await made.release(await made.publish("A"))
    else:  # copies go on being made between the readings
        batch = await made.publish("A", "B")
        await made.copy(1, days[1])
        await made.publish("C")
        await made.copy(2, days[2])
        await made.release(batch)
    for _ in range(left):
        await made.publish()
    if stale is not None:  # somebody releases the closed run after all
        await release_run(made.env.session_factory, stale)


@pytest.mark.parametrize("order", ORDERS)
async def test_each_order_ends_with_what_reading_the_copies_whole_gives(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    monkeypatch: pytest.MonkeyPatch,
    order: str,
) -> None:
    for seed in (ORDERS.index(order), 100 + ORDERS.index(order)):
        days, made = history(seed), Histories(run_env, toy, toy_api)
        monkeypatch.setattr("lawc.pipeline.batch.MAX_FIRST_BATCH", 1000)
        for number, day in enumerate(days):
            await made.copy(number, day)
        for _ in days:
            await made.publish()
        whole = await made.public()
        assert len(whole["texts"]) >= 5
        await made.forget()
        monkeypatch.setattr("lawc.pipeline.batch.MAX_FIRST_BATCH", 3)
        await in_order(order, made, days)
        assert await made.public() == whole, seed
        await made.forget()
