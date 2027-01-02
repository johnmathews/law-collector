"""The sources of before W10 are published as they were: the same events, works, versions and
counts.

`published_as_before/<source>.json` holds what the release before W10 (commit 5339682) made of a few
golden documents, step by step. A work or version is in a step when its row is new or another one
than in the step before. W10's own columns and details are not in it.

To make the files again: check out the commit whose publishing is the right one, copy this module
into its `tests/pipeline`, run it there with `PUBLISHED_AS_BEFORE=write`, and copy the files back.
That is right when a golden document or its parser changed (5339682 with the collectors of today),
or after a change of the publishing rules that was meant for these sources. It is never right to
make them with the code that a failure is about: then the test only says that the code is the code.
"""

import hashlib
import json
import os
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import select, update

from lawc.collectors.base import Alias, NormalizedDocument, RawSnapshot
from lawc.collectors.registry import Registry
from lawc.db.models import (
    ChangeEvent,
    Expression,
    IdentifierAlias,
    Provision,
    Run,
    RunVerdict,
    Tombstone,
    Work,
)
from lawc.pipeline import release_run
from lawc.runs.replay import fixtures_of

if TYPE_CHECKING:
    from tests.pipeline.conftest import FixedVerdict, PipelineHarness

type Item = tuple[RawSnapshot, NormalizedDocument]

RECORDED = Path(__file__).resolve().parent / "published_as_before"
# Small ones, of different kinds: versions of one work, a version that ends, one that starts later,
# two languages, a document of one provision.
DOCUMENTS = {
    "nl_bwb": ("closed_later", "regulation_v0", "regulation_v1", "toestand_2015_2"),
    "nl_op": ("stcrt_stop_regeling", "stcrt_insolventies", "stb_decree", "kst_motion"),
    "eu_cellar": (
        "formex04_decision_en",
        "oj_c_notice_en",
        "oj_c_notice_nl",
        "future_consolidation_en",
    ),
}
FIRST_DAY = datetime(2027, 1, 2, 6, tzinfo=UTC)


def read_on(day: int, item: Item, *, of_the_work: str | None = None, **changed: Any) -> Item:
    """The document as a reading of that day gives it, from a file of its own. `of_the_work` comes
    as one more field and one more alias of its work."""
    raw, document = item
    work = document.work
    if of_the_work is not None:
        alias = Alias(scheme="test", value=f"{work.native_id} {of_the_work}")
        metadata = {**work.metadata, "test": of_the_work}
        work = work.model_copy(update={"aliases": (*work.aliases, alias), "metadata": metadata})
    at = FIRST_DAY + timedelta(days=day)
    provisions = changed.pop("provisions", document.provisions)
    body = raw.body + json.dumps([day, *map(str, changed)]).encode() if changed else raw.body
    new = RawSnapshot.from_bytes(
        raw.ref, body, source_url=raw.source_url, retrieved_at=at, media_type=raw.media_type
    )
    of_the_file = {"retrieved_at": at, "raw_sha256": new.sha256}
    expression = document.expression.model_copy(update=of_the_file | changed)
    parts = {"work": work, "expression": expression, "provisions": provisions}
    return new, document.model_copy(update=parts)


def corrected(day: int, item: Item) -> Item:
    first, *others = item[1].provisions
    better = first.model_copy(update={"text": f"{first.text} [corrected]"})
    title = f"{item[1].expression.title} [corrected]"
    return read_on(day, item, title=title, provisions=(better, *others), of_the_work="corrected")


def new_version(day: int, item: Item, number: int, start: date | None = None) -> Item:
    """One that starts `number` months later, or on `start` and then without an end: a provision is
    changed, one has another number, and one is new."""
    first, *others = item[1].provisions
    changed = first.model_copy(update={"text": f"{first.text} [version {number}]"})
    moved = [
        last.model_copy(update={"path": f"{last.path}-moved-{number}", "number": f"9{number}"})
        for last in others[-1:]
    ]
    text = f"This provision is new in version {number}."
    added = first.model_copy(update={"path": f"new-{number}", "number": "99", "text": text})
    return read_on(
        day,
        item,
        native_id=f"{item[1].expression.native_id}.{number}",
        valid_from=start or item[1].expression.valid_from + timedelta(days=30 * number),
        valid_to=None if start else item[1].expression.valid_to,
        provisions=(changed, *others[:-1], *moved, added),
    )


def short(value: Any) -> Any:
    """The value, or the begin and the hash of a long one, such as a title in 24 languages."""
    text = json.dumps(value, ensure_ascii=False, sort_keys=True)
    if len(text) <= 80:
        return value
    return f"{text[:40]}... ({len(text)}, {hashlib.sha256(text.encode()).hexdigest()[:16]})"


async def published(harness: "PipelineHarness", run_id: int, after: int) -> dict[str, Any]:
    """What the run did: its counts, its events after that id, and every work and version as it
    is now."""
    async with harness.env.session_factory() as session:
        run = await session.get_one(Run, run_id)
        all_works = list(await session.scalars(select(Work).order_by(Work.id)))
        works = {work.id: work.native_id for work in all_works}
        aliases = list(await session.scalars(select(IdentifierAlias)))
        paths = {row.id: row.path for row in await session.scalars(select(Provision))}
        rows = list(await session.scalars(select(Expression).order_by(Expression.id)))
        hidden = list(await session.scalars(select(Tombstone)))
        events = await session.scalars(
            select(ChangeEvent).where(ChangeEvent.id > after).order_by(ChangeEvent.id)
        )
        names = {row.id: f"{row.native_id} {row.language}" for row in rows}
        gone = {row.work_id for row in hidden}, {row.expression_id for row in hidden}
        return {
            "verdict": run.verdict,
            "counts": {name: count for name, count in run.stats["publish"].items() if count},
            "events": [
                [
                    event.kind,
                    works[event.work_id],
                    names.get(event.expression_id or 0),
                    names.get(event.previous_expression_id or 0),
                    paths.get(event.provision_id or 0),
                    event.details,
                ]
                for event in events
            ],
            "works": [
                [
                    work.native_id,
                    work.type,
                    sorted(f"{a.scheme}:{a.value}" for a in aliases if a.work_id == work.id),
                    {name: short(value) for name, value in work.source_metadata.items()},
                ]
                for work in all_works
            ],
            "versions": [
                [
                    names[row.id],
                    short(row.title),
                    str(row.valid_from),
                    str(row.valid_to) if row.valid_to else None,
                    "hidden" if row.work_id in gone[0] or row.id in gone[1] else "public",
                ]
                for row in rows
            ],
        }


async def every_step(
    harness: "PipelineHarness", items: list[Item], fixed_verdict: "type[FixedVerdict]"
) -> dict[str, Any]:
    found: dict[str, Any] = {}
    known: dict[str, list[Any]] = {"works": [], "versions": []}

    async def note(name: str, run_id: int, after: int) -> None:
        now = await published(harness, run_id, after)
        for what, before in known.items():
            assert {row[0] for row in before} <= {row[0] for row in now[what]}, "a row is gone"
            known[what], now[what] = now[what], [row for row in now[what] if row not in before]
        found[name] = now

    async def step(day: int, name: str, *staged: Any, held: bool = False) -> int:
        at = FIRST_DAY + timedelta(days=day, hours=1)
        before = await harness.events()
        run_id = await harness.run(*staged, staged_at=at)
        async with harness.env.session_factory.begin() as session:  # not the day of the test
            began = update(Run).where(Run.id == run_id).values(started_at=at, finished_at=at)
            await session.execute(began)
        verdict = RunVerdict.HELD if held else RunVerdict.PUBLISHABLE
        outcome = await harness.publish(run_id, fixed_verdict(verdict))
        assert outcome.verdict is verdict, outcome.reason
        await note(name, run_id, before[-1].id if before else 0)
        return run_id

    second = [new_version(4, item, 2) for item in items]
    third = [new_version(8, item, 3) for item in items]
    last = items[-1][1]
    await step(0, "first publish", *(read_on(0, item) for item in items))
    await step(1, "second reading", *(read_on(1, item) for item in items))
    await step(3, "correction in place", *(corrected(3, item) for item in items))
    await step(4, "new version", *second)
    older = [read_on(2, item, title="An older title", of_the_work="older") for item in items]
    await step(5, "late older copy", *older)
    await step(
        6,
        "withdrawal of a work and of a version",
        harness.withdrawal(items[0][1].work.native_id),
        harness.withdrawal(
            last.work.native_id,
            expression_native_id=f"{last.expression.native_id}.2",
            language=last.expression.language,
        ),
    )
    await step(7, "return", *(read_on(7, item) for item in second))
    await step(7, "before a hidden one", new_version(7, items[-1], 1))
    held = await step(8, "held", *third, held=True)
    before = (await harness.events())[-1].id
    await release_run(harness.env.session_factory, held)
    await note("released", held, before)
    ends = [document.expression.valid_from + timedelta(days=400) for _, document in third]
    closed = (read_on(9, item, valid_to=end) for item, end in zip(third, ends, strict=True))
    await step(9, "closed by the source", *closed)
    for day, name, start in (  # the last two runs are on 13 and 14 January
        (10, "starts later", date(2027, 9, 1)),
        (11, "in force before that", date(2027, 1, 10)),
        (12, "a later one is in force", date(2026, 12, 20)),
    ):
        await step(day, name, *(new_version(day, item, day, start) for item in items))
    return found


def as_text(steps: dict[str, Any]) -> str:
    """JSON with a line for each event and version, so that a diff can be read."""

    def rows(name: str, value: Any) -> str:
        if not isinstance(value, list) or not value:
            return f'  "{name}": {json.dumps(value, ensure_ascii=False, sort_keys=True)}'
        lines = (json.dumps(row, ensure_ascii=False, sort_keys=True) for row in value)
        return f'  "{name}": [\n   ' + ",\n   ".join(lines) + "\n  ]"

    parts = (
        f' "{step}": {{\n' + ",\n".join(rows(*part) for part in found.items()) + "\n }"
        for step, found in steps.items()
    )
    return "{\n" + ",\n".join(parts) + "\n}\n"


@pytest.mark.parametrize("key", DOCUMENTS)
async def test_a_source_of_before_is_published_as_it_was(
    harness: "PipelineHarness", fixed_verdict: "type[FixedVerdict]", key: str
) -> None:
    source = Registry.discover().get(key)
    parse: Callable[[RawSnapshot], NormalizedDocument] = source.create().parse
    golden = {fixture.name: fixture.raw_snapshot() for fixture in fixtures_of(source)}
    items = [(golden[name], parse(golden[name])) for name in DOCUMENTS[key]]
    found = as_text(await every_step(replace(harness, source=source), items, fixed_verdict))
    path = RECORDED / f"{key}.json"
    if os.environ.get("PUBLISHED_AS_BEFORE") == "write":
        path.parent.mkdir(exist_ok=True)
        path.write_text(found, encoding="utf-8")
        pytest.skip(f"wrote {path}")
    assert found.splitlines() == path.read_text(encoding="utf-8").splitlines()


@pytest.mark.parametrize("key", DOCUMENTS)
def test_no_mark_is_told_of_a_source_of_before(key: str) -> None:
    """None of these sources gives a mark. The files have every other kind of event."""
    steps = json.loads((RECORDED / f"{key}.json").read_text(encoding="utf-8"))
    kinds = {event[0] for step in steps.values() for event in step["events"]}
    assert "state_changed" not in kinds
    assert kinds >= {"added", "modified", "renumbered", "withdrawn"}
