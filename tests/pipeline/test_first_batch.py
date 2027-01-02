"""The first batch of a new source (W8): clients see at most so many documents of it until the
owner has released the batch, whatever way the text comes.

Most tests use a limit of 3, in the source's own `source.toml` (`three`). Both places that publish
read it: `publish_run` from the config it is given, `release_run` from the file."""

import ast
import asyncio
import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import event, func, select, update

import lawc
from lawc.collectors.registry import Registry
from lawc.collectors.source_config import WITHOUT_FIRST_BATCH
from lawc.db.models import Run, RunKind, RunVerdict, Source, Work
from lawc.db.models.first_batch import FirstBatchRelease
from lawc.db.repository import work_is_visible
from lawc.health import HealthEvaluator
from lawc.health.triage import Action, TriageDecision
from lawc.pipeline import (
    DefaultVerdictProvider,
    PublishOutcome,
    ReleaseRefusedError,
    publish_run,
    release_run,
    takedown,
)
from lawc.pipeline.service import republish_run
from lawc.pipeline.verdicts import RunReview, Verdict

if TYPE_CHECKING:
    from tests.pipeline.conftest import FixedVerdict, PipelineHarness

KEEP = timedelta(days=3)


@pytest.fixture
def three(
    harness: "PipelineHarness", tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> "PipelineHarness":
    """The toy source with `first_batch = 3`, in the config and in the file."""
    package = tmp_path / harness.source.key
    package.mkdir()
    toml = (harness.source.path / "source.toml").read_text(encoding="utf-8")
    assert "first_batch = 200" in toml
    (package / "source.toml").write_text(toml.replace("first_batch = 200", "first_batch = 3"))
    monkeypatch.setattr("lawc.pipeline.batch.COLLECTORS_DIR", tmp_path)
    config = harness.source.config.model_copy(update={"first_batch": 3})
    harness.source = replace(harness.source, config=config)
    return harness


async def _run(harness: "PipelineHarness", *ids: str, **fields: Any) -> int:
    """A finished run with these laws staged, not judged yet."""
    return await harness.run(*(harness.document(name, **fields) for name in ids))


async def _publish(harness: "PipelineHarness", *ids: str, **fields: Any) -> PublishOutcome:
    return await harness.publish(await _run(harness, *ids, **fields))


async def _held(
    harness: "PipelineHarness", fixed_verdict: "type[FixedVerdict]", *ids: str, **fields: Any
) -> int:
    """A run held for a reason of its own."""
    run_id = await _run(harness, *ids, **fields)
    outcome = await harness.publish(run_id, fixed_verdict(RunVerdict.HELD, "too much changed"))
    assert outcome.verdict is RunVerdict.HELD
    return run_id


async def _visible(harness: "PipelineHarness", key: str = "toy_source") -> int:
    """How many laws of the source clients see."""
    async with harness.env.session_factory() as session:
        count = await session.scalar(
            select(func.count())
            .select_from(Work)
            .join(Source, Source.id == Work.source_id)
            .where(Source.key == key, work_is_visible(Work.id))
        )
    return count or 0


async def _record_release(harness: "PipelineHarness", run_id: int) -> None:
    async with harness.env.session_factory.begin() as session:
        session.add(
            FirstBatchRelease(
                source_id=await harness.source_id(),
                run_id=run_id,
                works=3,
                released_by="Ann Example",
                why="compared with the official pages",
            )
        )


@contextmanager
def _statements(harness: "PipelineHarness") -> Iterator[list[str]]:
    sent: list[str] = []

    def note(*args: Any) -> None:
        sent.append(" ".join(args[2].split()))

    engine = harness.env.engine.sync_engine
    event.listen(engine, "before_cursor_execute", note)
    try:
        yield sent
    finally:
        event.remove(engine, "before_cursor_execute", note)


# --- what is held, and what it says ------------------------------------------------ #


async def test_a_first_run_of_201_documents_is_held_and_of_200_is_published(
    harness: "PipelineHarness",
) -> None:
    names = [f"W{n}" for n in range(201)]
    run_id = await _run(harness, *names)
    outcome = await harness.publish(run_id, HealthEvaluator())

    assert (outcome.verdict, outcome.published, outcome.events) == (RunVerdict.HELD, False, 0)
    assert outcome.changes.new_works == 201  # what it would have published
    assert await harness.count(Work) == 0  # not its first 200 either
    assert await harness.events() == []
    assert outcome.reason.startswith(
        "201 documents of toy_source would be public after this run, and a new source has at most "
        "200 until the owner has released its first batch"
    )
    assert "lawc batch release toy_source --run N --by NAME --why TEXT" in outcome.reason

    with pytest.raises(ReleaseRefusedError) as refused:
        await release_run(harness.env.session_factory, run_id)
    assert "201 documents" in str(refused.value) and "at most 200" in str(refused.value)
    assert "`lawc batch release toy_source " in str(refused.value)
    assert await harness.count(Work) == 0 and await harness.events() == []
    assert (await harness.the_run(run_id)).verdict is RunVerdict.HELD

    first = await harness.publish(await _run(harness, *names[:200]), HealthEvaluator())
    assert first.published and await _visible(harness) == 200


async def test_the_reason_names_the_run_that_holds_the_batch(three: "PipelineHarness") -> None:
    small = await _publish(three, "A")
    large = await _publish(three, "B", "C")
    assert small.published and large.published
    over = await _publish(three, "D")
    assert over.verdict is RunVerdict.HELD
    assert f"`lawc batch release toy_source --run {large.run_id} --by NAME" in over.reason
    assert f"`lawc release {over.run_id}`" in over.reason  # the last step


async def test_the_batch_is_the_run_that_made_most_of_the_laws_public(
    three: "PipelineHarness",
) -> None:
    """Of those that clients see now, and a new language of a law makes no law public."""
    assert (await _publish(three, "A", "B", "C")).published
    async with three.env.session_factory.begin() as session:
        for name in "AB":
            work = await session.scalar(select(Work.id).where(Work.native_id == name))
            assert await takedown(session, work_id=work, note="asked")
    second = await _publish(three, "D", "E")
    english = await three.run(*(three.document(n, language="en", version=f"{n}@en") for n in "CDE"))
    assert (await three.publish(english)).published
    over = await _publish(three, "F")
    assert over.verdict is RunVerdict.HELD
    assert f"`lawc batch release toy_source --run {second.run_id} --by" in over.reason


async def test_the_default_provider_names_the_first_batch_before_a_large_change(
    three: "PipelineHarness",
) -> None:
    """`lawc release` is no answer yet, so that reason would send the owner the wrong way."""
    assert (await _publish(three, "A", "B", "C")).published
    later = three.now + timedelta(days=1)
    articles = (("1", None, "Nieuwe tekst."),)
    run_id = await _run(three, "A", "B", "C", "D", retrieved_at=later, articles=articles)
    outcome = await three.publish(run_id, DefaultVerdictProvider())
    assert outcome.changes.changed_share > three.source.config.health.change_threshold
    assert outcome.reason.startswith("4 documents of toy_source would be public")


async def test_each_way_to_say_publishable_is_held(
    three: "PipelineHarness", fixed_verdict: "type[FixedVerdict]"
) -> None:
    """The rule does not depend on the provider: the publishing transaction has it too."""
    for provider in (
        HealthEvaluator(),
        DefaultVerdictProvider(),
        fixed_verdict(RunVerdict.PUBLISHABLE),
    ):
        run_id = await _run(three, "A", "B", "C", "D")
        outcome = await three.publish(run_id, provider)
        assert outcome.verdict is RunVerdict.HELD, provider
        assert outcome.reason.startswith("4 documents of toy_source would be public")
        stored = await three.the_run(run_id)
        assert (stored.verdict, stored.verdict_reason) == (RunVerdict.HELD, outcome.reason)
    assert await three.count(Work) == 0


async def test_triage_hears_that_the_run_waits_and_not_that_it_is_good(
    three: "PipelineHarness",
) -> None:
    """A publishable run closes the open incident of its source. This one may not."""
    heard: list[TriageDecision] = []

    async def note(decision: TriageDecision) -> None:
        heard.append(decision)

    run_id = await _run(three, "A", "B", "C", "D")
    await three.publish(run_id, HealthEvaluator(on_triage=note))
    assert [(d.verdict, d.actions) for d in heard] == [(RunVerdict.HELD, (Action.AWAIT_RELEASE,))]


async def test_a_rejected_run_stays_rejected(
    three: "PipelineHarness", fixed_verdict: "type[FixedVerdict]"
) -> None:
    """A quarantined run is never published, so it may not become one that can be released."""
    for verdict in (RunVerdict.QUARANTINED, RunVerdict.BLOCKED):
        run_id = await _run(three, "A", "B", "C", "D")
        outcome = await three.publish(run_id, fixed_verdict(verdict, "the file is broken"))
        assert (outcome.verdict, outcome.reason) == (verdict, "the file is broken")


# --- what counts ------------------------------------------------------------------- #


async def test_a_law_counts_once_however_many_versions_it_has(three: "PipelineHarness") -> None:
    versions = [
        three.document(name, version=f"{name}@{year}", valid_from=f"{year}-01-01")
        for name in "ABC"
        for year in (2021, 2022, 2023, 2024)
    ]
    outcome = await three.publish(await three.run(*versions))
    assert outcome.published and outcome.changes.documents == 12
    # Neither does a new version, or a text that changed, of a law that is public already.
    newer = three.document("A", version="A@2025", valid_from="2025-01-01")
    assert (await three.publish(await three.run(newer))).published


async def test_the_laws_that_are_public_already_count(three: "PipelineHarness") -> None:
    assert (await _publish(three, "A", "B")).published
    assert (await _publish(three, "C", "D")).verdict is RunVerdict.HELD
    assert (await _publish(three, "A", "B", "C")).published  # three together
    assert (await _publish(three, "E")).verdict is RunVerdict.HELD


async def test_a_law_that_clients_cannot_see_does_not_count(three: "PipelineHarness") -> None:
    """One that the source withdrew, and one that the owner took down."""
    assert (await _publish(three, "A", "B", "C")).published
    gone_and_new = await three.run(three.withdrawal("A"), three.document("D"))
    assert (await three.publish(gone_and_new)).published
    async with three.env.session_factory.begin() as session:
        work = await session.scalar(select(Work.id).where(Work.native_id == "B"))
        assert await takedown(session, work_id=work, note="asked")
    assert (await _publish(three, "E")).published
    assert await _visible(three) == 3 and await three.count(Work) == 5


async def test_a_law_that_comes_back_counts_again(three: "PipelineHarness") -> None:
    """A withdrawn law that the source serves again is no new work, and clients see one more."""
    assert (await _publish(three, "A", "B", "C")).published
    assert (await three.publish_items(three.withdrawal("A"))).published
    assert (await _publish(three, "D")).published
    back = await _publish(three, "A", retrieved_at=three.now + timedelta(days=9))
    assert back.changes.new_works == 0 and back.verdict is RunVerdict.HELD
    assert await _visible(three) == 3


async def test_a_law_whose_only_version_is_withdrawn_counts(three: "PipelineHarness") -> None:
    """The law itself is not withdrawn, and it takes one place."""
    assert (await _publish(three, "A", "B", "C")).published
    gone = three.withdrawal("A", expression_native_id="A@1")
    assert (await three.publish_items(gone)).changes.withdrawn == 1
    assert (await _publish(three, "D")).verdict is RunVerdict.HELD


async def test_a_law_under_two_names_counts_once_and_two_laws_count_twice(
    three: "PipelineHarness",
) -> None:
    """An alias is a second name of one law. The source's own id makes the law: the same text
    under two ids is two laws for a client, so it takes two places."""
    named = [three.document(n, aliases={"eli": f"/{n}/1", "celex": f"3{n}"}) for n in "ABC"]
    assert (await three.publish(await three.run(*named))).published
    same_text = await _publish(three, "A-bis", title="Wet A")
    assert same_text.verdict is RunVerdict.HELD


async def test_another_sources_laws_do_not_count(three: "PipelineHarness") -> None:
    assert (await _publish(three, "A", "B", "C")).published
    other = replace(
        three.source,
        key="second_source",
        config=three.source.config.model_copy(update={"key": "second_source"}),
    )
    three.source = other
    assert (await _publish(three, "D", "E", "F")).published
    assert (await _publish(three, "G")).verdict is RunVerdict.HELD


# --- the limit --------------------------------------------------------------------- #


@pytest.mark.parametrize("wrong", [None, 1_000_000])
async def test_a_config_cannot_lift_the_limit(
    harness: "PipelineHarness", monkeypatch: pytest.MonkeyPatch, wrong: int | None
) -> None:
    """A copy of a config is not validated (`model_copy`), and a run wraps its source in one."""
    monkeypatch.setattr("lawc.pipeline.batch.MAX_FIRST_BATCH", 3)
    config = harness.source.config.model_copy(update={"first_batch": wrong})
    harness.source = replace(harness.source, config=config)
    assert (await _publish(harness, "A", "B", "C", "D")).verdict is RunVerdict.HELD


async def test_a_source_cannot_pass_as_one_of_milestone_1(three: "PipelineHarness") -> None:
    """The name in the database counts, not the one in the config."""
    config = three.source.config.model_copy(update={"key": "nl_bwb", "first_batch": None})
    run_id = await _run(three, *(f"W{n}" for n in range(201)))
    outcome = await publish_run(
        three.env.session_factory, run_id, config=config, provider=DefaultVerdictProvider()
    )
    assert outcome.verdict is RunVerdict.HELD


# --- once it is released ------------------------------------------------------------ #


async def test_after_the_release_the_held_run_and_later_runs_are_published(
    three: "PipelineHarness",
) -> None:
    batch = await _publish(three, "A", "B", "C")
    held = await _publish(three, "D", "E")
    with pytest.raises(ReleaseRefusedError):
        await release_run(three.env.session_factory, held.run_id)
    await _record_release(three, batch.run_id)

    released = await release_run(three.env.session_factory, held.run_id, reason="the batch is ok")
    assert released.published and released.changes.new_works == 2
    assert await _visible(three) == 5
    assert (await _publish(three, *"FGHIJKLM")).published


async def test_one_sources_release_says_nothing_of_another(three: "PipelineHarness") -> None:
    batch = await _publish(three, "A", "B", "C")
    await _record_release(three, batch.run_id)
    config = three.source.config.model_copy(update={"key": "second_source"})
    three.source = replace(three.source, key="second_source", config=config)
    assert (await _publish(three, "D", "E", "F", "G")).verdict is RunVerdict.HELD


# --- each other way that text can become public -------------------------------------- #


async def test_a_run_held_for_another_reason_cannot_be_released_past_the_limit(
    three: "PipelineHarness",
    fixed_verdict: "type[FixedVerdict]",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    merged: list[int] = []

    async def merge(*args: object, run_id: int, **kwargs: object) -> None:
        merged.append(run_id)

    held = await _held(three, fixed_verdict, "A", "B", "C", "D")
    monkeypatch.setattr("lawc.pipeline.publish._merge_pending_list", merge)
    with pytest.raises(ReleaseRefusedError, match=r"4 documents .* at most 3 .*lawc batch release"):
        await release_run(three.env.session_factory, held, reason="looks fine")
    run = await three.the_run(held)
    assert (run.verdict, run.verdict_reason) == (RunVerdict.HELD, "too much changed")
    assert await three.count(Work) == 0 and await three.events() == []
    assert merged == [held]  # what was applied and taken back left entries in the index's list


async def test_a_run_judged_before_another_one_was_published(
    three: "PipelineHarness", fixed_verdict: "type[FixedVerdict]"
) -> None:
    """It was under the limit when it was held, and is over it now."""
    held = await _held(three, fixed_verdict, "A", "B")
    assert (await _publish(three, "C", "D")).published
    with pytest.raises(ReleaseRefusedError, match="4 documents"):
        await release_run(three.env.session_factory, held)
    assert await _visible(three) == 2


async def test_a_correction_cannot_be_released_past_the_limit(
    three: "PipelineHarness",
) -> None:
    """A correction of published documents is always held, for a reason of its own."""
    run_id = await _run(three, "A", "B", "C", "D")
    async with three.env.session_factory.begin() as session:
        stats = {"corrects": {"kept_documents": 0}}
        await session.execute(update(Run).where(Run.id == run_id).values(stats=stats))
    outcome = await three.publish(run_id, HealthEvaluator())
    assert outcome.verdict is RunVerdict.HELD
    assert "a correction of published documents is always held" in outcome.reason
    with pytest.raises(ReleaseRefusedError, match="4 documents"):
        await release_run(three.env.session_factory, run_id)


async def test_a_held_run_under_the_limit_is_released_as_before(
    three: "PipelineHarness", fixed_verdict: "type[FixedVerdict]"
) -> None:
    held = await _held(three, fixed_verdict, "A", "B", "C")
    assert (await release_run(three.env.session_factory, held)).published


async def test_two_runs_at_the_same_time_cannot_pass_together(
    three: "PipelineHarness", fixed_verdict: "type[FixedVerdict]"
) -> None:
    """Each is under the limit alone. The second one waits, and counts what the first published."""
    one, two = await _run(three, "A", "B"), await _run(three, "C", "D")
    outcomes = await asyncio.gather(three.publish(one), three.publish(two))
    assert sorted(o.verdict.value for o in outcomes) == ["held", "publishable"]
    assert await _visible(three) == 2


async def test_a_release_beside_a_run_cannot_pass_either(
    three: "PipelineHarness", fixed_verdict: "type[FixedVerdict]"
) -> None:
    """The run is applied and counted, but not committed, when the release starts. So the release
    has to wait for it, and then counts its documents too."""
    counted, go_on = asyncio.Event(), asyncio.Event()

    class Slow(DefaultVerdictProvider):
        async def judge(self, review: RunReview) -> Verdict:
            counted.set()
            await go_on.wait()
            return await super().judge(review)

    held, new = await _held(three, fixed_verdict, "A", "B"), await _run(three, "C", "D")
    publishing = asyncio.create_task(three.publish(new, Slow()))
    await asyncio.wait_for(counted.wait(), 20)
    releasing = asyncio.create_task(release_run(three.env.session_factory, held))
    done, _ = await asyncio.wait({releasing}, timeout=0.5)
    go_on.set()
    assert (await publishing).published
    with pytest.raises(ReleaseRefusedError, match="4 documents"):
        await releasing
    assert not done and await _visible(three) == 2


class Killed(BaseException):
    """The process dies: no handler may treat it as an error."""


async def test_a_publish_that_died_halfway_is_held_when_it_is_made_again(
    three: "PipelineHarness", fixed_verdict: "type[FixedVerdict]", monkeypatch: pytest.MonkeyPatch
) -> None:
    from lawc.pipeline import publish

    run_id = await _run(three, "A", "B", "C", "D")
    real = publish._record

    async def die(*args: Any) -> Any:
        await real(*args)
        raise Killed

    monkeypatch.setattr(publish, "_record", die)
    with pytest.raises(Killed):
        await three.publish(run_id)
    assert await three.count(Work) == 0 and (await three.the_run(run_id)).verdict is None

    monkeypatch.setattr(publish, "_record", real)
    again = await republish_run(
        three.env,
        three.source,
        run_id,
        provider=fixed_verdict(RunVerdict.PUBLISHABLE),
        retention=KEEP,
    )
    assert again.publish is not None and again.publish.verdict is RunVerdict.HELD
    assert await three.count(Work) == 0


async def test_a_release_that_died_halfway_leaves_nothing_behind(
    three: "PipelineHarness", fixed_verdict: "type[FixedVerdict]", monkeypatch: pytest.MonkeyPatch
) -> None:
    from lawc.pipeline import publish

    batch = await _publish(three, "A", "B", "C")
    held = await _held(three, fixed_verdict, "D", "E")
    await _record_release(three, batch.run_id)

    async def die(*args: Any) -> Any:
        raise Killed

    monkeypatch.setattr(publish, "_record", die)
    with pytest.raises(Killed):
        await release_run(three.env.session_factory, held)
    assert await _visible(three) == 3
    assert (await three.the_run(held)).verdict is RunVerdict.HELD


SRC = Path(lawc.__file__).resolve().parent


def _callers(name: str) -> dict[str, set[str]]:
    """Which functions of which files call `name`, in the whole package."""
    found: dict[str, set[str]] = {}
    for path in SRC.rglob("*.py"):
        for function in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(function, ast.AsyncFunctionDef | ast.FunctionDef):
                continue
            for node in ast.walk(function):
                if isinstance(node, ast.Call) and ast.unparse(node.func).split(".")[-1] == name:
                    found.setdefault(path.relative_to(SRC).as_posix(), set()).add(function.name)
    return found


def test_nothing_else_makes_a_document_public() -> None:
    """Only `Applier` writes laws and lifts withdrawals. It works for two functions, and both look
    at the limit before they commit. A third one has to come here first. The API, the repair agent
    and the jobs call neither: they start a run, or publish one that died."""
    both = {"pipeline/publish.py": {"publish_run", "release_run"}}
    assert _callers("Applier") == both and _callers("over_first_batch") == both
    assert _callers("publish_run") == {"pipeline/service.py": {"run_pipeline", "republish_run"}}
    assert _callers("release_run") == {"cli.py": {"_release"}}
    # The API has a class with the name of the model.
    assert set(_callers("Work")) == {"pipeline/apply.py", "api/routes/works.py"}
    shown = ast.parse((SRC / "api/routes/works.py").read_text("utf-8"))
    [origin] = [
        node.module
        for node in ast.walk(shown)
        if isinstance(node, ast.ImportFrom) and "Work" in {name.name for name in node.names}
    ]
    assert origin == "lawc.api.schemas.common"
    lifts = re.compile(
        r"session\.delete\(|(?:insert|delete|update)\((?:Work|Tombstone)\b"
        r"|(?:INSERT INTO|DELETE FROM|UPDATE) (?:work|tombstone)\b"
    )
    texts = {p.relative_to(SRC).as_posix(): p.read_text("utf-8") for p in SRC.rglob("*.py")}
    assert {name for name, text in texts.items() if lifts.search(text)} == {"pipeline/apply.py"}


# --- the sources that are live -------------------------------------------------------- #


@pytest.mark.parametrize("key", sorted(WITHOUT_FIRST_BATCH))
async def test_the_three_live_sources_get_the_verdict_they_always_got(
    harness: "PipelineHarness", key: str
) -> None:
    """201 new laws, and then a second run with one more: published, for the same reason, and
    nobody asks the database for a batch."""
    live = Registry.discover().get(key)
    harness.source = replace(harness.source, key=key, config=live.config)
    run_id = await _run(harness, *(f"W{n}" for n in range(201)))
    with _statements(harness) as sent:
        outcome = await harness.publish(run_id, HealthEvaluator())
    assert outcome.verdict is RunVerdict.PUBLISHABLE
    assert outcome.reason.startswith("the run passed its health checks (")
    assert "batch" not in outcome.reason
    assert not [statement for statement in sent if "first_batch_release" in statement]
    counting = [s for s in sent if s.startswith("SELECT count(*)") and "FROM work WHERE" in s]
    assert len(counting) == 1  # the hold rule's, before anything is applied
    assert (await _publish(harness, "ONE-MORE")).published
    assert await _visible(harness, key) == 202


@pytest.mark.parametrize("key", sorted(WITHOUT_FIRST_BATCH))
async def test_a_held_run_of_a_live_source_is_released_as_before(
    harness: "PipelineHarness", fixed_verdict: "type[FixedVerdict]", key: str
) -> None:
    """Such as the large corrections of published texts, which are always held."""
    live = Registry.discover().get(key)
    harness.source = replace(harness.source, key=key, config=live.config)
    held = await _held(harness, fixed_verdict, *(f"W{n}" for n in range(201)))
    with _statements(harness) as sent:
        assert (await release_run(harness.env.session_factory, held)).published
    assert not [statement for statement in sent if "first_batch_release" in statement]


async def test_a_correction_of_a_live_source_is_held_for_its_own_reason(
    harness: "PipelineHarness",
) -> None:
    live = Registry.discover().get("eu_cellar")
    harness.source = replace(harness.source, key="eu_cellar", config=live.config)
    names = [f"W{n}" for n in range(201)]
    assert (await harness.publish(await _run(harness, *names), HealthEvaluator())).published
    run_id = await harness.run(
        *(harness.document(n, title="Better", retrieved_at=harness.later) for n in names),
        kind=RunKind.BACKFILL,
    )
    async with harness.env.session_factory.begin() as session:
        stats = {"corrects": {"kept_documents": 0}}
        await session.execute(update(Run).where(Run.id == run_id).values(stats=stats))
    outcome = await harness.publish(run_id, HealthEvaluator())
    assert outcome.verdict is RunVerdict.HELD and "batch" not in outcome.reason
    assert "a correction of published documents is always held" in outcome.reason
    assert (await release_run(harness.env.session_factory, run_id)).published
