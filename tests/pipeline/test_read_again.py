"""Two readings of one file (W86).

A source's reader can change. A new version of a law is then read one way, and the published
version before it was read another way. What differs only by the reading is not a change of the
law. So staging reads the version before again, from its stored file, and publishing marks each
difference that is already there as a correction.

In these tests `file` is today's reading of the stored file, and `shown` another reading of it,
the published one.
"""

import itertools
import logging
from collections import Counter
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import select

from lawc.blobstore import BlobIntegrityError, BlobNotFoundError, BlobStoreError
from lawc.collectors.base import (
    NormalizedDocument,
    NormalizedProvision,
    ParseError,
    RawSnapshot,
)
from lawc.collectors.registry import RegisteredSource
from lawc.db.models import ChangeKind, Run
from lawc.pipeline.align import ChangeOp, ProvisionItem, align
from lawc.pipeline.read_again import only_the_reader, what_the_law_changed
from lawc.runs.service import run_source

if TYPE_CHECKING:
    from tests.pipeline.conftest import Article, PipelineHarness

type Item = tuple[RawSnapshot, NormalizedDocument]
GONE = "Deleted by Regulation 9"


def law(harness: "PipelineHarness", version: int, *articles: "Article", **body: Any) -> Item:
    return harness.document(
        "A", version=f"A@{version}", articles=articles, valid_from=f"2026-0{version}-01", **body
    )


def shown(harness: "PipelineHarness", item: Item, *articles: "Article") -> Item:
    """The document as another reader makes it of the same file."""
    _, other = law(harness, 1, *articles)
    return item[0], item[1].model_copy(update={"provisions": other.provisions})


async def announced(harness: "PipelineHarness", first: Item, *then: Item) -> list[tuple[Any, ...]]:
    """(kind, path, correction) of the events of a run with the versions that follow."""
    harness.reads_again = True
    await harness.publish_items(first)
    before = (await harness.events())[-1].id
    await harness.publish_items(*then)
    return [
        (e.kind, e.details.get("path"), e.details.get("correction"))
        for e in await harness.events(before)
    ]


async def test_what_was_already_in_the_file_before_is_a_correction(
    harness: "PipelineHarness",
) -> None:
    oil = ("1", None, "Oil may be sold.")
    file = law(harness, 1, oil, ("2", None, GONE))
    old = shown(harness, file, oil, ("2", None, "Gas may be sold."))

    assert await announced(harness, old, law(harness, 2, oil, ("2", None, GONE))) == [
        (ChangeKind.MODIFIED, "art2", True)
    ]


async def test_a_real_change_beside_it_stays_a_change(harness: "PipelineHarness") -> None:
    oil, coal = ("1", None, "Oil may be sold."), ("3", None, "Coal may be sold.")
    file = law(harness, 1, oil, ("2", None, GONE), coal)
    old = shown(harness, file, oil, ("2", None, "Gas may be sold."), coal)
    new = law(harness, 2, ("1", None, "Oil may be bought."), ("2", None, GONE), ("3", None, GONE))

    assert await announced(harness, old, new) == [
        (ChangeKind.MODIFIED, "art1", False),
        (ChangeKind.MODIFIED, "art2", True),
        (ChangeKind.MODIFIED, "art3", False),
    ]


async def test_both_in_one_article_is_a_change(harness: "PipelineHarness") -> None:
    file = law(harness, 1, ("1", None, "Oil may be sold."))
    old = shown(harness, file, ("1", None, "Oil and gas may be sold."))

    assert await announced(harness, old, law(harness, 2, ("1", None, "Oil may be bought."))) == [
        (ChangeKind.MODIFIED, "art1", False)
    ]


async def test_an_article_that_only_one_reading_has(
    harness: "PipelineHarness",
) -> None:
    one, two = ("1", None, "Oil may be sold."), ("2", None, "The fees are in the annex.")
    three = ("3", None, "Ships fly a flag of their own state.")
    four = ("4", None, "Anyone can lodge an objection within six weeks.")
    file = law(harness, 1, one, three)
    old = shown(harness, file, one, two)

    assert await announced(harness, old, law(harness, 2, one, three, four)) == [
        (ChangeKind.REMOVED, "art2", True),
        (ChangeKind.ADDED, "art3", True),
        (ChangeKind.ADDED, "art4", False),
    ]


async def test_an_article_that_is_really_gone(harness: "PipelineHarness") -> None:
    one, two = ("1", None, "Oil may be sold."), ("2", None, "The fees are in the annex.")
    file = law(harness, 1, one, two)
    old = shown(harness, file, ("1", None, "Oil and gas may be sold."), two)

    assert await announced(harness, old, law(harness, 2, one)) == [
        (ChangeKind.REMOVED, "art2", False),
        (ChangeKind.MODIFIED, "art1", True),
    ]


@pytest.mark.parametrize("was_there", [True, False], ids=["and gone now", "never there"])
async def test_a_renumbered_article(harness: "PipelineHarness", was_there: bool) -> None:
    text = "Anyone can lodge an objection within six weeks of the notice."
    moved = ("7a", None, text)
    file = law(harness, 1, *([("7", None, text), moved] if was_there else [moved]))
    old = shown(harness, file, ("7", None, text))

    assert await announced(harness, old, law(harness, 2, moved)) == [
        (ChangeKind.RENUMBERED, "art7a", not was_there)
    ]


async def test_two_new_versions_in_one_run(harness: "PipelineHarness") -> None:
    file = law(harness, 1, ("1", None, GONE))
    old = shown(harness, file, ("1", None, "Oil may be sold."))
    second, third = law(harness, 2, ("1", None, GONE)), law(harness, 3, ("1", None, "Oil is back."))

    assert await announced(harness, old, second, third) == [
        (ChangeKind.MODIFIED, "art1", True),
        (ChangeKind.MODIFIED, "art1", False),
    ]


async def test_the_later_of_two_versions_staged_first(harness: "PipelineHarness") -> None:
    file = law(harness, 1, ("1", None, GONE))
    old = shown(harness, file, ("1", None, "Oil may be sold."))
    second, third = law(harness, 2, ("1", None, GONE)), law(harness, 3, ("1", None, "Oil is back."))

    assert await announced(harness, old, third, second) == [
        (ChangeKind.MODIFIED, "art1", True),
        (ChangeKind.MODIFIED, "art1", False),
    ]


async def test_another_law_and_another_language_are_not_the_version_before(
    harness: "PipelineHarness",
) -> None:
    file = law(harness, 1, ("1", None, GONE))
    await harness.publish_items(shown(harness, file, ("1", None, "Oil may be sold.")))
    english = law(harness, 2, ("1", None, GONE), language="en")

    assert await announced(harness, harness.document("B"), english) == [
        (ChangeKind.ADDED, None, None)
    ]


async def test_a_number_in_use_again(harness: "PipelineHarness") -> None:
    """The published reading has two articles 1, `art1` and `art1@2`; today's has one."""
    gas, oil = ("1", None, "Gas may be sold by anyone."), ("1", None, "Oil may be sold.")
    file = law(harness, 1, oil)
    old = shown(harness, file, gas, ("1@2", None, "Oil may be sold."))

    assert await announced(harness, old, law(harness, 2, oil)) == [
        (ChangeKind.REMOVED, "art1", True),
        (ChangeKind.RENUMBERED, "art1", True),
    ]


async def test_a_number_in_use_again_whose_article_the_law_changes(
    harness: "PipelineHarness",
) -> None:
    """An invented law, in a reading with two places for Article 6 and in one with a single place.
    The law changes the article and takes nothing away: `art6@2` goes only by the reading."""
    issue = "weeks from the day of purchase. The day on which it was bought is counted."
    first = ("6", None, f"A ticket for the ferry can be used for 10 {issue}")
    second = f"A ticket for the ferry can be used for 12 {issue}"
    new = "The harbour master decides how long a ticket can be used, and says so on it."
    file = law(harness, 1, ("6", None, second))
    old = shown(harness, file, first, ("6@2", None, second))

    assert await announced(harness, old, law(harness, 2, ("6", None, new))) == [
        (ChangeKind.REMOVED, "art6@2", True),
        (ChangeKind.MODIFIED, "art6", False),
    ]


async def test_an_article_that_the_law_moves_to_the_place_of_another(
    harness: "PipelineHarness",
) -> None:
    """The law has no Article 2 any more: its removal is no correction."""
    first, second = "Oil may be sold in the Union today.", "Oil may be sold in the Union tomorrow."
    file = law(harness, 1, ("1", None, first), ("2", None, second))
    old = shown(harness, file, ("1", None, first), ("2", None, f"{second} [and more]"))

    assert await announced(harness, old, law(harness, 2, ("1", None, second))) == [
        (ChangeKind.REMOVED, "art2", False),
        (ChangeKind.MODIFIED, "art1", False),
    ]


async def test_a_change_that_no_other_event_tells(harness: "PipelineHarness") -> None:
    """The law puts back the words that `art6` shows already. Nothing is announced for `art6`,
    so the removal of the words that were in force is what tells of the change."""
    oil, gas = "Oil may be sold.", "The fees are in the annex."
    file = law(harness, 1, ("6", None, gas))
    old = shown(harness, file, ("6", None, oil), ("6@2", None, gas))

    assert await announced(harness, old, law(harness, 2, ("6", None, oil))) == [
        (ChangeKind.REMOVED, "art6@2", False)
    ]
    assert harness.sinks[-1].stats()["read_again"]["already_shown"] == 1


async def test_an_article_whose_place_another_one_takes(harness: "PipelineHarness") -> None:
    """Two articles have the same words, and the published reading of the first is longer. Read
    again, the published Article 2 looks like Article 1, and the law takes Article 1 away. Which
    of the two went cannot be told, so it goes out as a change."""
    words = "Oil may be sold by anyone in the Union today."
    file = law(harness, 1, ("1", None, words), ("2", None, GONE))
    old = shown(harness, file, ("1", None, f"{words} [and more]"), ("2", None, words))

    assert await announced(harness, old, law(harness, 2, ("2", None, GONE))) == [
        (ChangeKind.REMOVED, "art1", False),
        (ChangeKind.MODIFIED, "art2", False),
    ]
    assert harness.sinks[-1].stats()["read_again"]["unclear"] == 1


async def test_words_that_come_back_and_were_never_gone_in_the_published_text(
    harness: "PipelineHarness",
) -> None:
    """Nothing differs for a reader of the published text, so nothing is announced. The run
    counts it."""
    oil = ("1", None, "Oil may be sold.")
    old = shown(harness, law(harness, 1, ("1", None, GONE)), oil)

    assert await announced(harness, old, law(harness, 2, oil)) == []
    assert harness.sinks[-1].stats()["read_again"]["already_shown"] == 1


async def test_a_file_that_gives_one_path_twice(harness: "PipelineHarness") -> None:
    """An odd file is found only when the texts are compared. That does not end the run."""
    oil = NormalizedProvision(path="art1", number="1", text="Oil may be sold.")
    harness.reads = (oil, oil)
    old = shown(harness, law(harness, 1, ("1", None, GONE)), ("1", None, "Gas may be sold."))

    assert await announced(harness, old, law(harness, 2, ("1", None, GONE))) == [
        (ChangeKind.MODIFIED, "art1", False)
    ]
    counts = harness.sinks[-1].stats()["read_again"]
    assert (counts["unread"], counts["differ"], counts["names"]) == (1, 0, ["A@1"])


async def test_what_the_law_drops_after_the_reader_moved_it(harness: "PipelineHarness") -> None:
    gas, oil = ("1", None, "Gas may be sold by anyone."), ("1", None, "Oil may be sold.")
    fees = (None, "The fees are in the annex.")
    file = law(harness, 1, oil, ("1@2", *fees))
    old = shown(harness, file, gas, ("1@2", *oil[1:]), ("1@3", *fees))

    assert await announced(harness, old, law(harness, 2, oil)) == [
        (ChangeKind.REMOVED, "art1", True),
        (ChangeKind.REMOVED, "art1@3", False),
        (ChangeKind.RENUMBERED, "art1", True),
    ]


async def test_a_published_text_that_changed_since_the_run(harness: "PipelineHarness") -> None:
    """A correction released between a run and its own release changes what it compared with."""
    gas, oil = ("1", None, "Gas may be sold by anyone."), ("1", None, "Oil may be sold.")
    file = law(harness, 1, oil)
    harness.reads_again = True
    await harness.publish_items(shown(harness, file, gas, ("1@2", None, "Oil may be sold.")))
    run_id = await harness.run(law(harness, 2, ("2", None, "Ships fly a flag.")))
    await harness.publish_items(file)
    before = (await harness.events())[-1].id

    await harness.publish(run_id)

    assert [
        (e.kind, e.details["path"], e.details["correction"]) for e in await harness.events(before)
    ] == [(ChangeKind.REMOVED, "art1", False), (ChangeKind.ADDED, "art2", False)]


TEXTS = ("oil may be sold by anyone", "gas is for the state", "fees are in annex two")


def _laws(articles: int) -> list[list[ProvisionItem]]:
    """Every law of up to so many articles out of three texts, at paths in order."""
    return [
        [
            ProvisionItem.of(path=f"a{n}", ordinal=n, number=None, heading=None, text=text)
            for n, text in enumerate(texts)
        ]
        for size in range(articles + 1)
        for texts in itertools.product(TEXTS, repeat=size)
    ]


def test_no_real_change_is_ever_called_a_correction() -> None:
    """Over all small laws: one reading `shown`, `file` read again, and the `new` version."""
    laws = _laws(2)
    for shown_, file in itertools.product(_laws(3), laws):
        for new in laws:
            verdict = what_the_law_changed(shown_, file, new)
            events = [op for op in align(shown_, new) if op.op is not ChangeOp.UNCHANGED]
            corrections = [op for op in events if only_the_reader(op, verdict)]
            if file == new:
                assert corrections == events
            elif any(
                shown_[at].text != op.new.text
                if op.new is not None and (at := op.new.ordinal) < len(shown_)
                else op.new is not None or (op.old is not None and op.old in shown_)
                for op in align(file, new)
                if op.op is not ChangeOp.UNCHANGED
            ):  # something of what the law did can be seen from the published text
                assert corrections != events
            if shown_ == file:
                assert not corrections
            before, after = (Counter(item.text for item in side) for side in (file, new))
            had = Counter(item.text for item in shown_)
            for op in corrections:
                # What goes was not in the law before, or is there still in a place of its own,
                # or another event tells what the law made of it.
                if op.new is None and op.old is not None:
                    text = op.old.text
                    stays = after[text] >= before[text] or had[text] > before[text]
                    assert stays or any(e.new is not None for e in events if e not in corrections)
                # What comes was in the law before.
                if op.new is not None:
                    assert before[op.new.text]


@pytest.mark.parametrize(
    "why",
    [
        BlobNotFoundError("gone"),
        BlobIntegrityError("damaged"),
        BlobStoreError("no answer"),
        ParseError("not a law"),
        RecursionError("too deep"),
        ValueError("a number of 5,000 digits"),
    ],
    ids=lambda error: type(error).__name__,
)
async def test_a_file_that_cannot_be_read_again_hides_nothing(
    harness: "PipelineHarness",
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    why: Exception,
) -> None:
    """The run goes on, every difference is a change, and the run's stats name the version."""
    file = law(harness, 1, ("1", None, GONE))
    old = shown(harness, file, ("1", None, "Oil may be sold."))

    async def no_file(sha256: str) -> bytes:
        raise why

    if isinstance(why, BlobStoreError):
        monkeypatch.setattr(harness.env.blobstore, "get", no_file)
    else:
        harness.cannot_read = why

    with caplog.at_level(logging.WARNING, logger="lawc.pipeline"):
        found = await announced(harness, old, law(harness, 2, ("1", None, GONE)))

    assert found == [(ChangeKind.MODIFIED, "art1", False)]
    assert "A@1" in caplog.text
    assert harness.sinks[-1].stats()["read_again"] == {
        "versions": 1,
        "differ": 0,
        "unclear": 0,
        "already_shown": 0,
        "unread": 1,
        "names": ["A@1"],
    }


async def test_a_second_reading_without_a_text_is_no_reading(harness: "PipelineHarness") -> None:
    """Else each provision would count as put in by the law."""
    harness.reads = ()
    old = shown(harness, law(harness, 1, ("1", None, GONE)), ("1", None, "Oil may be sold."))

    assert await announced(harness, old, law(harness, 2, ("1", None, GONE))) == [
        (ChangeKind.MODIFIED, "art1", False)
    ]
    counts = harness.sinks[-1].stats()["read_again"]
    assert (counts["unread"], counts["unclear"], counts["names"]) == (1, 0, ["A@1"])


async def test_what_the_run_records(harness: "PipelineHarness") -> None:
    oil = ("1", None, "Oil may be sold.")
    same = law(harness, 1, oil)
    await announced(harness, same, law(harness, 2, oil))
    assert harness.sinks[-1].stats()["read_again"] == {
        "versions": 1,
        "differ": 0,
        "unclear": 0,
        "already_shown": 0,
        "unread": 0,
        "names": [],
    }

    file = law(harness, 3, oil)
    await harness.publish_items(shown(harness, file, ("1", None, "Gas may be sold.")))
    await harness.publish_items(law(harness, 4, oil))
    assert harness.sinks[-1].stats()["read_again"] == {
        "versions": 1,
        "differ": 1,
        "unclear": 0,
        "already_shown": 0,
        "unread": 0,
        "names": [],
    }


async def test_what_a_person_should_look_at(
    harness: "PipelineHarness", caplog: pytest.LogCaptureFixture
) -> None:
    raw, document = law(harness, 1)
    with caplog.at_level(logging.WARNING, logger="lawc.pipeline"):
        run_id = await harness.run((raw, document.model_copy(update={"remarks": ("odd: art_1",)})))

    assert harness.sinks[-1].stats()["remarks"] == {
        "kinds": {"odd": 1},
        "first": ["A@1: odd: art_1"],
    }
    assert "A@1: odd: art_1" in caplog.text
    await harness.publish(run_id)  # it is not published, and does not hold the run


def _wrappers(kind: type[RegisteredSource]) -> set[type[RegisteredSource]]:
    found = set(kind.__subclasses__())
    return found.union(*(_wrappers(sub) for sub in found))


def test_no_wrapper_of_a_source_hides_its_reader() -> None:
    """A run that reuses or replays files wraps the source, and `create` then gives another
    collector. The reader is always the source's own."""
    from lawc.runs import correct, reparse, reuse  # noqa: F401 - each defines its wrapper

    wrappers = _wrappers(RegisteredSource)

    assert len(wrappers) >= 3
    for wrapper in wrappers:
        assert "reader" not in vars(wrapper), wrapper
        assert issubclass(wrapper, RegisteredSource)


async def test_the_pipeline_reads_the_version_before_again(
    harness: "PipelineHarness", monkeypatch: pytest.MonkeyPatch
) -> None:
    """`run_pipeline` gives staging the source's own reader and the stored files."""
    from lawc.pipeline import service

    seen: list[Any] = []

    async def spy(*args: Any, sink: Any, **kwargs: Any) -> Any:
        seen.append(sink)
        return await run_source(*args, sink=sink, **kwargs)

    monkeypatch.setattr(service, "run_source", spy)
    toy = harness.source.collector_class

    def stored_provisions(self: Any, body: bytes) -> Sequence[NormalizedProvision]:
        raise ParseError

    monkeypatch.setattr(toy, "stored_provisions", stored_provisions, raising=False)
    await service.run_pipeline(harness.env, harness.source)

    assert seen[0].blobstore is harness.env.blobstore
    assert isinstance(seen[0].reader, toy)
    async with harness.env.session_factory() as session:
        stats = await session.scalar(select(Run.stats).order_by(Run.id.desc()).limit(1))
    assert stats is not None
    assert stats["read_again"]["versions"] == 0
