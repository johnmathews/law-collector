"""`lawc batch release`: the owner's word that the first batch of a new source is right (W8).

The batch comes from real runs of the toy source, so each run's row says what its second reading
found."""

import json
from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import func, select, update

from lawc import cli
from lawc.collectors.registry import RegisteredSource, Registry
from lawc.db.models import Expression, Run, RunVerdict, Work
from lawc.db.models.first_batch import FirstBatchRelease
from lawc.pipeline import release_run, run_pipeline
from lawc.pipeline.publish import takedown
from lawc.pipeline.verdicts import DefaultVerdictProvider
from lawc.runs.batch_release import BatchReleaseRefusedError, release_batch, show_batch
from lawc.runs.service import RunEnvironment

if TYPE_CHECKING:
    from tests.runs.conftest import ToyApi

WHO = {"by": "Ann Example", "why": "fifty versions compared with the official pages"}


@pytest.fixture(autouse=True)
def limit(monkeypatch: pytest.MonkeyPatch) -> int:
    """Three documents in place of 200."""
    monkeypatch.setattr("lawc.pipeline.batch.MAX_FIRST_BATCH", 3)
    return 3


@pytest.fixture
def cli_env(
    run_env: RunEnvironment, toy: RegisteredSource, monkeypatch: pytest.MonkeyPatch
) -> RunEnvironment:
    """`lawc` on this test's database, with the toy source beside the real ones."""
    registry = Registry([toy, *Registry.discover()])
    monkeypatch.setattr(cli, "load_registry", lambda: registry)
    monkeypatch.setattr(cli, "open_environment", lambda settings: run_env)
    return run_env


async def _collect(env: RunEnvironment, toy: RegisteredSource, api: "ToyApi", *names: str) -> int:
    """A run that finds these laws; its id."""
    api.items.clear()
    for name in names:
        api.add(name)
    outcome = await run_pipeline(env, toy, verdicts=DefaultVerdictProvider())
    return outcome.run.run_id


async def _releases(env: RunEnvironment) -> list[FirstBatchRelease]:
    async with env.session_factory() as session:
        return list(await session.scalars(select(FirstBatchRelease)))


async def _refused(
    env: RunEnvironment, source: RegisteredSource, run_id: int, words: str, **said: str
) -> None:
    before = len(await _releases(env))
    with pytest.raises(BatchReleaseRefusedError, match=words):
        await release_batch(env.session_factory, source, run_id, **WHO | said)
    assert len(await _releases(env)) == before


async def _works(env: RunEnvironment) -> int:
    async with env.session_factory() as session:
        return await session.scalar(select(func.count()).select_from(Work)) or 0


async def test_the_release_records_who_when_why_and_which_run(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    batch = await _collect(run_env, toy, toy_api, "A", "B", "C")
    over = await _collect(run_env, toy, toy_api, "D", "E")
    assert await _works(run_env) == 3
    before = datetime.now(UTC)
    released = await release_batch(
        run_env.session_factory, toy, batch, by="  Ann Example ", why=WHO["why"]
    )
    [row] = await _releases(run_env)
    assert (row.run_id, row.works, row.released_by, row.why) == (
        batch,
        3,
        "Ann Example",
        WHO["why"],
    )
    assert abs((row.released_at - before).total_seconds()) < 60
    assert released.summary() == {
        "source": "toy_source",
        "run_id": batch,
        "documents": 3,
        "released_by": "Ann Example",
        "why": WHO["why"],
        "released_at": row.released_at.isoformat(),
        "second_reading": {"differs": 0, "not_compared": 0, "unknown_marks": 0},
    }
    # The same held run can now be published, and later ones have no limit.
    assert (await release_run(run_env.session_factory, over)).published
    await _collect(run_env, toy, toy_api, *"FGHIJ")
    assert await _works(run_env) == 10


# --- what it refuses ------------------------------------------------------------------ #


async def test_a_second_release_is_refused_and_names_the_first(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    batch = await _collect(run_env, toy, toy_api, "A")
    await release_batch(run_env.session_factory, toy, batch, **WHO)
    async with run_env.session_factory.begin() as session:
        at = datetime(2027, 1, 2, 9, 15, tzinfo=UTC)
        await session.execute(update(FirstBatchRelease).values(released_at=at))
    words = r"Ann Example released .* on 2 January 2027 at 10:15 CET, with run \d+: fifty versions"
    await _refused(run_env, toy, batch, words, by="Ben")


@pytest.mark.parametrize("empty", ["", "  ", "\t\n"])
@pytest.mark.parametrize("field", ["by", "why"])
async def test_a_name_and_a_reason_are_needed(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi", field: str, empty: str
) -> None:
    batch = await _collect(run_env, toy, toy_api, "A")
    await _refused(run_env, toy, batch, f"--{field} is empty", **{field: empty})


async def test_nothing_published_is_nothing_to_release(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    await _refused(run_env, toy, 1, "nothing of toy_source is published")  # it never ran
    held = await _collect(run_env, toy, toy_api, *"ABCD")
    await _refused(run_env, toy, held, "nothing of toy_source is published")


async def test_only_a_published_run_of_this_source_that_holds_the_batch(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    config = toy.config.model_copy(update={"key": "second_source"})
    other = replace(toy, key="second_source", config=config)
    foreign = await _collect(run_env, other, toy_api, "X")
    small = await _collect(run_env, toy, toy_api, "A")
    batch = await _collect(run_env, toy, toy_api, "B", "C")
    again = await _collect(run_env, toy, toy_api, "A", "B", "C")
    held = await _collect(run_env, toy, toy_api, "D")

    await _refused(run_env, toy, 999_999, "there is no run 999999")
    await _refused(run_env, toy, foreign, f"run {foreign} is of second_source, not of toy_source")
    await _refused(run_env, toy, held, f"run {held} is held, so nothing of it is published")
    nothing_new = f"run {again} published none .* 3 documents .* run {batch} published 2 of them"
    await _refused(run_env, toy, again, nothing_new)
    fewer = f"run {small} published 1 of the 3 documents .* run {batch} published 2 of them"
    await _refused(run_env, toy, small, fewer)
    async with run_env.session_factory.begin() as session:
        await session.execute(
            update(Run).where(Run.id == held).values(verdict=RunVerdict.QUARANTINED)
        )
    await _refused(run_env, toy, held, f"run {held} is quarantined, so nothing of it is published")
    async with run_env.session_factory.begin() as session:
        await session.execute(update(Run).where(Run.id == held).values(verdict=None))
    await _refused(run_env, toy, held, f"run {held} is not judged yet")
    released = await release_batch(run_env.session_factory, toy, batch, **WHO)
    [row] = await _releases(run_env)
    assert released.works == row.works == 3  # also what another run published


@pytest.mark.parametrize("key", ["nl_bwb", "nl_op", "eu_cellar"])
async def test_a_source_of_milestone_1_has_nothing_to_release(
    run_env: RunEnvironment, key: str
) -> None:
    await _refused(run_env, Registry.discover().get(key), 1, f"{key} has no first batch")


async def _say(env: RunEnvironment, run_id: int, **second: Any) -> None:
    """Change what the run's row says of its second reading."""
    async with env.session_factory.begin() as session:
        run = await session.get_one(Run, run_id)
        kept = run.stats["second_reading"]
        run.stats = {**run.stats, "second_reading": {**kept, **second}}


async def test_a_text_that_differs_from_its_file_stops_the_release(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Until somebody settles it: the command looks at what is open now, not at the run's count."""
    from lawc.collectors.marks import Reading

    checks = toy.collector_class.checks
    assert checks is not None
    wrong = replace(checks, second_reading=lambda *args, on: Reading({"extra": 2}, {"extra": "x"}))
    monkeypatch.setattr(toy.collector_class, "checks", wrong)
    batch = await _collect(run_env, toy, toy_api, "A", "B")
    await _refused(run_env, toy, batch, "2 published texts differ from their file .*check-texts")
    async with run_env.session_factory.begin() as session:
        from lawc.db.models.text_check import SettledHow, TextCheck

        await session.execute(
            update(TextCheck).values(
                settled_at=func.now(),
                settled_how=SettledHow.RIGHT,
                settled_by="Ann Example",
                settled_why="a picture",
            )
        )
    await release_batch(run_env.session_factory, toy, batch, **WHO)


async def test_an_unknown_mark_stops_the_release_until_the_code_knows_it(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    batch = await _collect(run_env, toy, toy_api, "A")
    await _say(run_env, batch, unknown={"blink": [2, "A@2026-01-01"]})
    await _refused(run_env, toy, batch, "1 mark that the reader does not know .*--unknown")
    await _say(run_env, batch, unknown={"del": [2, "A@2026-01-01"]})  # one that it has learned
    await release_batch(run_env.session_factory, toy, batch, **WHO)


async def test_a_mark_that_had_no_room_in_the_row_stops_the_release_until_it_is_read_again(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    """A row names 50 unknown marks at most. The code can have learned those, and not the others."""
    batch = await _collect(run_env, toy, toy_api, "A", "B")
    known = {"unknown": {"del": [2, "A@2026-01-01"]}}
    await _say(run_env, batch, **known, unknown_left_out=3)
    await _refused(
        run_env,
        toy,
        batch,
        "3 times a text had a mark .* no room to name.*collect the whole batch again",
    )
    await _collect(run_env, toy, toy_api, "A")
    await _refused(run_env, toy, batch, "3 times a text had a mark")  # B was not read again
    await _collect(run_env, toy, toy_api, "A", "B")
    await release_batch(run_env.session_factory, toy, batch, **WHO)


async def test_a_text_that_was_not_compared_stops_the_release(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    """One whose comparison failed, one that the run could not write down, and a run without any."""
    batch = await _collect(run_env, toy, toy_api, "A", "B")
    await _say(run_env, batch, unsaved={"A@2026-01-01": ["f" * 64, "differs"]})
    await _refused(run_env, toy, batch, "1 published text was not compared with its file")
    both = {"A@2026-01-01": ["f" * 64, "not_checked"], "B@2026-01-01": ["f" * 64, "failed"]}
    await _say(run_env, batch, unsaved=both)  # no alert tells of the first one
    await _refused(run_env, toy, batch, "2 published texts were not compared with their file")
    await _say(run_env, batch, unsaved={})
    async with run_env.session_factory.begin() as session:
        run = await session.get_one(Run, batch)
        run.stats = {k: v for k, v in run.stats.items() if k != "second_reading"}
    await _refused(run_env, toy, batch, f"nothing compared the texts of run {batch}")


async def test_a_file_that_is_too_large_to_compare_waits_for_a_person(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No alert tells of it, so the release has to."""
    monkeypatch.setattr("lawc.runs.text_check.MAX_FILE", 10)
    batch = await _collect(run_env, toy, toy_api, "A", "B")
    await _refused(run_env, toy, batch, "2 published texts were not compared .*--not-checked")


async def test_each_run_of_the_batch_has_to_have_been_compared(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    batch = await _collect(run_env, toy, toy_api, "A", "B")
    second = await _collect(run_env, toy, toy_api, "C")
    async with run_env.session_factory.begin() as session:
        run = await session.get_one(Run, second)
        run.stats = {k: v for k, v in run.stats.items() if k != "second_reading"}
    await _refused(run_env, toy, batch, f"nothing compared the texts of run {second}")


async def test_a_release_waits_for_a_publish_of_the_source(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    """It counts what is public, so it takes turns with what publishes."""
    import asyncio

    from lawc.pipeline.publish import source_publish_lock

    batch = await _collect(run_env, toy, toy_api, "A")
    async with run_env.session_factory() as session:
        source_id = await session.scalar(select(Run.source_id).where(Run.id == batch))
        assert source_id is not None
        await source_publish_lock(session, source_id)
        going = asyncio.create_task(release_batch(run_env.session_factory, toy, batch, **WHO))
        done, _ = await asyncio.wait({going}, timeout=0.5)
        assert not done and await _releases(run_env) == []
        await session.rollback()
    await asyncio.wait_for(going, 20)
    assert len(await _releases(run_env)) == 1


# --- the command ------------------------------------------------------------------------ #


async def test_the_command_from_held_to_published(
    cli_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    capsys: pytest.CaptureFixture[str],
) -> None:
    """As the owner types it: `lawc release` refuses and names the command; that one records the
    release; then `lawc release` publishes the same run."""
    batch = await _collect(cli_env, toy, toy_api, "A", "B")
    toy_api.items.clear()
    for name in "CD":
        toy_api.add(name)
    assert await cli.main_async(["run", "toy_source"]) == 0
    said = capsys.readouterr()
    held = json.loads(said.out)["run_id"]
    typed = f"lawc batch release toy_source --run {batch} --by NAME --why TEXT"
    assert f"run {held} of toy_source is held" in said.err and f"`{typed}`" in said.err
    assert "until you run `lawc release" not in said.err  # which would refuse

    assert await cli.main_async(["release", str(held)]) == 2
    said = capsys.readouterr()
    assert said.out == "" and f"`{typed}`" in said.err and await _works(cli_env) == 2

    words = ["batch", "release", "toy_source", "--run", str(batch), "--by", "Ann", "--why", "ok"]
    assert await cli.main_async(words) == 0
    released = json.loads(capsys.readouterr().out)
    assert (released["source"], released["run_id"], released["documents"]) == (
        "toy_source",
        batch,
        2,
    )
    assert await cli.main_async(["release", str(held)]) == 0
    assert await _works(cli_env) == 4


@pytest.mark.parametrize(
    ("words", "said"),
    [
        (["nope", "--run", "1", "--by", "Ann", "--why", "ok"], "nope"),
        (["nl_bwb", "--run", "1", "--by", "Ann", "--why", "ok"], "has no first batch"),
        (["toy_source", "--run", "1", "--by", " ", "--why", "ok"], "--by is empty"),
        (["toy_source", "--run", "1", "--by", "Ann", "--why", "ok"], "nothing of toy_source is"),
    ],
)
async def test_a_refusal_ends_with_2_and_says_why(
    cli_env: RunEnvironment, capsys: pytest.CaptureFixture[str], words: list[str], said: str
) -> None:
    assert await cli.main_async(["batch", "release", *words]) == 2
    printed = capsys.readouterr()
    assert printed.out == "" and said in printed.err


@pytest.mark.parametrize("missing", ["--run", "--by", "--why"])
def test_each_option_is_needed(missing: str, capsys: pytest.CaptureFixture[str]) -> None:
    words = {"--run": "1", "--by": "Ann", "--why": "ok"}
    del words[missing]
    with pytest.raises(SystemExit) as ended:
        cli._parser().parse_args(
            ["batch", "release", "toy_source", *(w for pair in words.items() for w in pair)]
        )
    assert ended.value.code == 2 and missing in capsys.readouterr().err


def test_the_help_says_who_gives_the_word(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        cli._parser().parse_args(["batch", "release", "--help"])
    told = " ".join(capsys.readouterr().out.split())
    assert "Only the owner gives the word for it" in told


async def test_a_later_run_that_replaced_a_text_has_to_have_compared_it(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    """The batch was compared, and what is public now is not what it published."""
    batch = await _collect(run_env, toy, toy_api, "A", "B")
    later = await _collect(run_env, toy, toy_api, "B")
    async with run_env.session_factory.begin() as session:
        run = await session.get_one(Run, later)
        run.stats = {k: v for k, v in run.stats.items() if k != "second_reading"}
    await _refused(run_env, toy, batch, f"nothing compared the texts of run {later}")


async def test_a_mark_without_room_counts_for_what_is_public_only(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    """The only text that the run with such a mark read last was taken down since."""
    batch = await _collect(run_env, toy, toy_api, "A", "B")
    other = await _collect(run_env, toy, toy_api, "C")
    await _say(run_env, other, unknown_left_out=3)
    await _refused(run_env, toy, batch, "3 times a text had a mark")
    async with run_env.session_factory.begin() as session:
        gone = await session.scalar(select(Work.id).where(Work.native_id == "C"))
        assert gone is not None
        await takedown(session, work_id=gone)
    await release_batch(run_env.session_factory, toy, batch, **WHO)


# --- the list for who judges the batch -------------------------------------------------- #


async def test_the_batch_is_listed_by_name_with_a_link_each(
    cli_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    capsys: pytest.CaptureFixture[str],
) -> None:
    batch = await _collect(cli_env, toy, toy_api, "A", "B", "C")
    async with cli_env.session_factory.begin() as session:
        gone = await session.scalar(select(Work.id).where(Work.native_id == "C"))
        assert gone is not None
        await takedown(session, work_id=gone)
        await session.execute(
            update(Expression)
            .where(Expression.native_id.startswith("B"))
            .values(title=None, authentic_url="https://toy.example.test/page/B")
        )
        b = await session.scalar(select(Work).where(Work.native_id == "B"))
        assert b is not None
        b.native_id = "0a1b2c3d-0000-11ee-9a5b-01aa75ed71a1"  # as the EU's ids are
    assert await cli.main_async(["batch", "show", "toy_source"]) == 0
    head, first, second = capsys.readouterr().out.splitlines()
    assert head.startswith("toy_source: 2 documents, at most 3") and f"run {batch} (2)" in head
    page = "https://toy.example.test/page/B"
    assert first.startswith(f"a document without a number | {page} | ")
    assert second.startswith("Wet A | https://toy.example.test/") and second.endswith("| 1 version")
    assert await cli.main_async(["batch", "show", "toy_source", "--json"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert (shown["source"], shown["limit"]) == ("toy_source", 3)
    assert shown["published_by"] == [{"run": batch, "documents": 2}]
    nameless, law = shown["documents"]
    assert nameless["name"] == "a document without a number"
    assert nameless["link"] == "https://toy.example.test/page/B"
    assert law["link"].startswith("https://toy.example.test/") and law["versions"] == 1
    assert set(law) == {"name", "link", "type", "versions"}

    await release_batch(cli_env.session_factory, toy, batch, **WHO)
    assert await cli.main_async(["batch", "show", "toy_source"]) == 2
    assert "Ann Example released the first batch" in capsys.readouterr().err


async def test_a_document_is_listed_by_the_title_of_its_newest_version(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    await _collect(run_env, toy, toy_api, "A")
    toy_api.items.clear()
    newer = json.loads(toy_api.document("A"))
    newer |= {"version": "A@2026-06-01", "valid_from": "2026-06-01", "title": "Nieuwe wet A"}
    toy_api.add("A", json.dumps(newer).encode())
    await run_pipeline(run_env, toy, verdicts=DefaultVerdictProvider())
    batch = await show_batch(run_env.session_factory, toy)
    assert [(d.name, d.versions) for d in batch.documents] == [("Nieuwe wet A", 2)]
    assert batch.lines()[1].endswith("| 2 versions")


@pytest.mark.parametrize(
    ("source", "said"),
    [
        ("nope", "nope"),
        ("nl_bwb", "has no first batch"),
        ("toy_source", "nothing of toy_source is published"),
    ],
)
async def test_no_open_batch_is_nothing_to_list(
    cli_env: RunEnvironment, capsys: pytest.CaptureFixture[str], source: str, said: str
) -> None:
    assert await cli.main_async(["batch", "show", source]) == 2
    printed = capsys.readouterr()
    assert printed.out == "" and said in printed.err


async def test_who_released_it_is_in_the_log(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    caplog: pytest.LogCaptureFixture,
) -> None:
    batch = await _collect(run_env, toy, toy_api, "A")
    with caplog.at_level("WARNING", logger="lawc.runs"):
        await release_batch(run_env.session_factory, toy, batch, **WHO)
    (line,) = [vars(r) for r in caplog.records if r.getMessage() == "first batch released"]
    found = {key: line[key] for key in ("source", "run_id", "works", "by", "why")}
    assert found == {"source": "toy_source", "run_id": batch, "works": 1, **WHO}


def test_the_command_logs_as_the_other_one_offs_do() -> None:
    """Without it the line above goes nowhere: only these commands set the log up."""
    assert "batch" in cli.LOGGED_ONE_OFFS
