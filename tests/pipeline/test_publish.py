"""Publishing staged items: works, expressions, provisions, provenance, events, tombstones.

Each test stages items with `PipelineHarness` (no collector run) and publishes them with
a fixed verdict, so it controls every field, the retrieval time above all.
"""

from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from prometheus_client import CollectorRegistry
from sqlalchemy import select

from lawc.db.models import (
    ChangeEvent,
    ChangeKind,
    Expression,
    ExpressionProvision,
    IdentifierAlias,
    Provision,
    ProvisionVersion,
    RunStatus,
    RunVerdict,
    Tombstone,
    TombstoneReason,
    Work,
)
from lawc.db.models.staging import StagedItem, StagedItemKind
from lawc.db.repository import Repository
from lawc.health import HealthEvaluator, HealthMetrics
from lawc.health import evaluator as health_evaluator
from lawc.pipeline import (
    DefaultVerdictProvider,
    RunAlreadyJudgedError,
    RunNotFinishedError,
    UnknownRunError,
    Verdict,
    provision_hash,
    release_run,
    takedown,
)
from lawc.pipeline import publish as publish_module
from lawc.pipeline.apply import Applier
from lawc.pipeline.verdicts import RunReview

if TYPE_CHECKING:
    from tests.pipeline.conftest import FixedVerdict, PipelineHarness

ART1 = ("1", "Toepassing", "Deze wet is van toepassing op alle registers.")
ART2 = ("2", None, "De minister stelt regels over de inrichting van het register.")
ART3 = ("3", None, "Een besluit wordt bekendgemaakt in de Staatscourant binnen twee weken.")
NOW = datetime(2026, 12, 14, 9, 0, tzinfo=UTC)  # the harness's default retrieval time
LATER = NOW + timedelta(days=1)


async def _expressions(harness: "PipelineHarness") -> list[Expression]:
    async with harness.env.session_factory() as session:
        return list((await session.scalars(select(Expression).order_by(Expression.id))).all())


async def _links(harness: "PipelineHarness", expression_id: int) -> list[tuple[str, str, int]]:
    async with harness.env.session_factory() as session:
        rows = await session.execute(
            select(Provision.path, ProvisionVersion.text, ExpressionProvision.provision_version_id)
            .join(Provision, Provision.id == ExpressionProvision.provision_id)
            .join(ProvisionVersion, ProvisionVersion.id == ExpressionProvision.provision_version_id)
            .where(ExpressionProvision.expression_id == expression_id)
            .order_by(ExpressionProvision.ordinal)
        )
        return [(row.path, row.text, row.provision_version_id) for row in rows]


# --- new works and expressions -------------------------------------------------------- #


async def test_a_new_work_is_published_with_provenance_and_one_added_event(
    harness: "PipelineHarness",
) -> None:
    raw, document = harness.document(
        "A",
        version="A@1",
        articles=(ART1, ("2", " Kop ", "  Tweede\xa0 artikel.\u200b ")),
        aliases={"bwb": "BWBR0000001", "eli": "/eli/a"},
        authoritative=True,
        authentic_url="https://example.test/a.pdf",
        published_on="2025-12-20",
        gazette="Stb. 2025, 1",
    )
    outcome = await harness.publish_items((raw, document))

    assert outcome.verdict is RunVerdict.PUBLISHABLE and outcome.published
    assert (outcome.changes.documents, outcome.changes.new_works, outcome.changes.changed) == (
        1,
        1,
        0,
    )
    work = await harness.work("A")
    assert (work.jurisdiction, work.type) == ("XX", "act")
    async with harness.env.session_factory() as session:
        aliases = {
            (a.scheme, a.value) for a in (await session.scalars(select(IdentifierAlias))).all()
        }
    assert aliases == {("bwb", "BWBR0000001"), ("eli", "/eli/a")}

    [expression] = await _expressions(harness)
    assert expression.native_id == "A@1"
    assert expression.raw_sha256 == raw.sha256
    assert expression.source_url == raw.source_url
    assert expression.retrieved_at == NOW
    assert expression.observed_at == NOW
    assert expression.authoritative is True
    assert expression.authentic_url == "https://example.test/a.pdf"
    assert (expression.published_on, expression.gazette_ref) == (date(2025, 12, 20), "Stb. 2025, 1")
    assert (expression.source_format, expression.schema_version) == ("toy-json", "toy-1")
    assert expression.run_id == outcome.run_id

    links = await _links(harness, expression.id)
    assert [(path, text) for path, text, _ in links] == [
        ("art1", ART1[2]),
        ("art2", "Tweede artikel."),
    ]
    async with harness.env.session_factory() as session:
        second = await session.get(ProvisionVersion, links[1][2])
    assert second is not None
    assert (second.number, second.heading) == ("2", "Kop")
    assert second.text_sha256 == provision_hash("2", "Kop", "Tweede artikel.")

    [event] = await harness.events()
    assert (event.kind, event.work_id, event.expression_id) == (
        ChangeKind.ADDED,
        work.id,
        expression.id,
    )
    assert event.provision_id is None and event.previous_expression_id is None
    assert event.run_id == outcome.run_id
    assert event.details == {
        "scope": "work",
        "language": "nl",
        "valid_from": "2026-01-01",
        "expression_native_id": "A@1",
        "provisions": 2,
    }
    run = await harness.the_run(outcome.run_id)
    assert run.verdict is RunVerdict.PUBLISHABLE
    assert run.changed_count == 0
    assert run.stats["publish"]["new_works"] == 1
    assert run.stats["route"] == "changes"  # the run's own stats are kept


async def test_a_new_language_is_an_added_expression(harness: "PipelineHarness") -> None:
    await harness.publish_items(harness.document("A", version="A@1"))
    await harness.publish_items(harness.document("A", version="A@1", language="en"))
    events = await harness.events()
    assert [(e.kind, e.details["scope"]) for e in events] == [
        (ChangeKind.ADDED, "work"),
        (ChangeKind.ADDED, "expression"),
    ]


async def test_a_new_version_emits_one_event_per_changed_provision(
    harness: "PipelineHarness",
) -> None:
    await harness.publish_items(harness.document("A", version="A@1", articles=(ART1, ART2, ART3)))
    first = await harness.events()
    v1 = (await _expressions(harness))[0]
    v1_links = await _links(harness, v1.id)

    changed = ("2", None, "De minister stelt nadere regels over het register.")
    added = ("5", "Slot", "Deze wet heet: Wet registers.")
    outcome = await harness.publish_items(
        harness.document(
            "A", version="A@2", valid_from="2027-01-01", articles=(ART1, changed, added)
        )
    )
    assert (outcome.changes.new_versions, outcome.changes.changed) == (1, 1)
    v2 = (await _expressions(harness))[1]
    events = await harness.events(after=first[-1].id)
    assert [(e.kind, e.details["path"]) for e in events] == [
        (ChangeKind.REMOVED, "art3"),
        (ChangeKind.MODIFIED, "art2"),
        (ChangeKind.ADDED, "art5"),
    ]
    assert {(e.expression_id, e.previous_expression_id) for e in events} == {(v2.id, v1.id)}
    removed, modified, new = events
    assert modified.previous_provision_version_id == v1_links[1][2]
    assert modified.details["previous_path"] == "art2"
    assert new.previous_provision_version_id is None
    assert removed.provision_version_id is None
    assert removed.previous_provision_version_id == v1_links[2][2]
    assert removed.details["number"] == "3"
    assert all(e.details["valid_from"] == "2027-01-01" for e in events)
    assert [e.details["change_class"] for e in events] == ["removed", "text", "added"]
    assert "change_class" not in first[0].details  # an event about a whole work has none

    v2_links = await _links(harness, v2.id)
    assert v2_links[0][2] == v1_links[0][2]  # article 1 did not change: one shared version
    async with harness.env.session_factory() as session:
        new_version = await session.get(ProvisionVersion, v2_links[1][2])
    assert new_version is not None and new_version.predecessor_id == v1_links[1][2]


@pytest.mark.parametrize(
    ("old", "new", "change_class"),
    [
        ("De boete is € 5.278.", "De boete is € 5.514.", "figures"),
        ("Bedoeld in artikel 3.", "Bedoeld in artikel 4.", "reference"),
        ("De minister meldt het", "De minister meldt het.", "punctuation"),
        ("Het „register”.", "Het “register”.", "formatting"),
        ("De minister meldt het.", "Vervallen", "repealed"),
        ("De minister kan niet weigeren.", "De minister kan weigeren.", "text"),
    ],
)
async def test_an_event_stores_the_class_of_its_change(
    harness: "PipelineHarness", old: str, new: str, change_class: str
) -> None:
    await harness.publish_items(harness.document("A", version="A@1", articles=(("1", None, old),)))
    first = await harness.events()
    await harness.publish_items(
        harness.document("A", version="A@2", valid_from="2027-01-01", articles=(("1", None, new),))
    )
    [event] = await harness.events(after=first[-1].id)
    assert event.kind is ChangeKind.MODIFIED
    assert event.details["change_class"] == change_class


async def test_an_event_goes_out_without_a_class_when_the_rules_fail(
    harness: "PipelineHarness", monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def broken(*args: object, **kwargs: object) -> None:
        raise IndexError("list index out of range")

    await harness.publish_items(harness.document("A", version="A@1", articles=(ART1, ART2)))
    first = await harness.events()
    monkeypatch.setattr("lawc.pipeline.apply.classify", broken)
    await harness.publish_items(
        harness.document("A", version="A@2", valid_from="2027-01-01", articles=(ART1,))
    )
    [event] = await harness.events(after=first[-1].id)
    assert event.kind is ChangeKind.REMOVED
    assert event.details["change_class"] is None
    assert "no class for the change of" in caplog.text


async def test_a_new_version_with_the_same_text_emits_nothing(harness: "PipelineHarness") -> None:
    await harness.publish_items(harness.document("A", version="A@1", articles=(ART1, ART2)))
    before = await harness.events()
    outcome = await harness.publish_items(
        harness.document("A", version="A@2", valid_from="2027-01-01", articles=(ART1, ART2))
    )
    assert outcome.changes.new_versions == 1 and outcome.changes.changed == 0
    assert await harness.events() == before
    v1, v2 = await _expressions(harness)
    assert [link[2] for link in await _links(harness, v1.id)] == [
        link[2] for link in await _links(harness, v2.id)
    ]


# --- existing expressions ------------------------------------------------------------- #


async def test_a_corrected_text_is_changed_in_place(harness: "PipelineHarness") -> None:
    await harness.publish_items(harness.document("A", version="A@1", articles=(ART1, ART2)))
    first = await harness.events()
    fixed = ("2", None, "De minister stelt regels over de inrichting van het openbaar register.")
    outcome = await harness.publish_items(
        harness.document("A", version="A@1", articles=(ART1, fixed), retrieved_at=LATER)
    )
    assert (outcome.changes.corrections, outcome.changes.changed) == (1, 1)
    [expression] = await _expressions(harness)
    assert [text for _, text, _ in await _links(harness, expression.id)] == [ART1[2], fixed[2]]
    [event] = await harness.events(after=first[-1].id)
    assert event.kind is ChangeKind.MODIFIED
    assert event.expression_id == event.previous_expression_id == expression.id
    assert event.details["correction"] is True
    assert event.details["change_class"] == "correction"
    assert expression.retrieved_at == LATER


async def test_metadata_is_updated_in_place_without_events(harness: "PipelineHarness") -> None:
    await harness.publish_items(harness.document("A", version="A@1", articles=(ART1,)))
    [before] = await _expressions(harness)
    events = await harness.events()
    outcome = await harness.publish_items(
        harness.document(
            "A",
            version="A@1",
            articles=(ART1,),
            valid_to="2027-07-01",
            title="Wet A, gewijzigd",
            retrieved_at=LATER,
        )
    )
    assert (outcome.changes.metadata_updates, outcome.changes.changed) == (1, 0)
    assert await harness.events() == events
    [after] = await _expressions(harness)
    assert after.id == before.id
    assert (after.valid_to, after.title) == (date(2027, 7, 1), "Wet A, gewijzigd")
    assert after.observed_at == before.observed_at  # first seen stays first seen
    assert after.retrieved_at == LATER
    assert after.run_id == outcome.run_id


async def test_an_identical_copy_changes_nothing(harness: "PipelineHarness") -> None:
    item = harness.document("A", version="A@1", articles=(ART1,))
    first = await harness.publish_items(item)
    outcome = await harness.publish_items(item)
    assert outcome.changes.unchanged == 1
    [expression] = await _expressions(harness)
    assert expression.run_id == first.run_id


async def test_an_older_copy_never_overwrites_a_newer_one(harness: "PipelineHarness") -> None:
    await harness.publish_items(
        harness.document("A", version="A@1", articles=(ART1,), retrieved_at=LATER)
    )
    events = await harness.events()
    outcome = await harness.publish_items(
        harness.document("A", version="A@1", articles=(ART2,), title="Oud", retrieved_at=NOW)
    )
    assert outcome.changes.stale == 1
    assert await harness.events() == events
    [expression] = await _expressions(harness)
    assert expression.title == "Wet A"
    assert [text for _, text, _ in await _links(harness, expression.id)] == [ART1[2]]


async def test_an_expression_without_a_version_id_is_matched_by_its_start(
    harness: "PipelineHarness",
) -> None:
    await harness.publish_items(harness.document("G", version=None, articles=(ART1,)))
    await harness.publish_items(
        harness.document("G", version=None, articles=(ART1,), title="Nieuw", retrieved_at=LATER)
    )
    [expression] = await _expressions(harness)
    assert expression.native_id is None and expression.title == "Nieuw"


async def test_an_alias_held_by_another_work_is_skipped_and_counted(
    harness: "PipelineHarness",
) -> None:
    await harness.publish_items(harness.document("A", aliases={"celex": "32016R0679"}))
    outcome = await harness.publish_items(harness.document("B", aliases={"celex": "32016R0679"}))
    assert outcome.changes.alias_conflicts == 1
    assert outcome.changes.new_works == 1
    async with harness.env.session_factory() as session:
        [found] = await Repository(session).resolve("32016R0679", "celex")
    assert found.native_id == "A"
    # A's own alias, seen again, is neither a conflict nor a second row.
    again = await harness.publish_items(
        harness.document("A", aliases={"celex": "32016R0679"}, retrieved_at=LATER)
    )
    assert again.changes.alias_conflicts == 0
    assert await harness.count(IdentifierAlias) == 1


# --- withdrawals ---------------------------------------------------------------------- #


async def test_an_expression_can_be_withdrawn_on_its_own(harness: "PipelineHarness") -> None:
    await harness.publish_items(harness.document("A", version="A@1"))
    await harness.publish_items(harness.document("A", version="A@2", valid_from="2027-01-01"))
    published = await harness.events()
    outcome = await harness.publish_items(harness.withdrawal("A", expression_native_id="A@2"))
    assert outcome.changes.withdrawn == 1
    _, v2 = await _expressions(harness)
    [event] = await harness.events(after=published[-1].id)
    assert (event.kind, event.expression_id) == (ChangeKind.WITHDRAWN, v2.id)
    assert event.details == {
        "scope": "expression",
        "reason": "source_withdrawn",
        "note": "Verwijderd",
        "language": "nl",
        "valid_from": "2027-01-01",
    }
    work = await harness.work("A")
    async with harness.env.session_factory() as session:
        repo = Repository(session)
        assert await repo.get_work(work.id) is not None
        assert [e.native_id for e in await repo.expressions_of(work.id)] == ["A@1"]
    again = await harness.publish_items(harness.withdrawal("A", expression_native_id="A@2"))
    assert again.changes.already_withdrawn == 1
    assert len(await harness.events(after=published[-1].id)) == 1


async def test_withdrawing_an_unknown_item_does_nothing(harness: "PipelineHarness") -> None:
    await harness.publish_items(harness.document("A"))
    events = await harness.events()
    outcome = await harness.publish_items(
        harness.withdrawal("nope"), harness.withdrawal("A", expression_native_id="A@9")
    )
    assert outcome.changes.unknown_withdrawals == 2
    assert await harness.events() == events
    assert await harness.count(Tombstone) == 0


async def test_a_withdrawal_can_name_one_language(harness: "PipelineHarness") -> None:
    await harness.publish_items(harness.document("A"), harness.document("A", language="en"))
    published = await harness.events()
    outcome = await harness.publish_items(harness.withdrawal("A", language="en"))
    assert outcome.changes.withdrawn == 1
    [event] = await harness.events(after=published[-1].id)
    assert (event.kind, event.details["scope"], event.details["language"]) == (
        ChangeKind.WITHDRAWN,
        "expression",
        "en",
    )
    async with harness.env.session_factory() as session:
        visible = await Repository(session).expressions_of(published[0].work_id)
    assert [expression.language for expression in visible] == ["nl"]


async def test_a_withdrawn_expression_is_not_brought_back(harness: "PipelineHarness") -> None:
    await harness.publish_items(harness.document("A", version="A@1"))
    await harness.publish_items(harness.withdrawal("A", expression_native_id="A@1"))
    events = await harness.events()
    outcome = await harness.publish_items(
        harness.document("A", version="A@1", title="Terug", retrieved_at=LATER)
    )
    assert outcome.changes.skipped_withdrawn == 1
    assert await harness.events() == events
    [expression] = await _expressions(harness)
    assert expression.title == "Wet A"


async def test_a_withdrawn_work_is_not_brought_back(harness: "PipelineHarness") -> None:
    await harness.publish_items(harness.document("A"))
    await harness.publish_items(harness.withdrawal("A"))
    events = await harness.events()
    outcome = await harness.publish_items(
        harness.document("A", version="A@2", valid_from="2027-01-01", retrieved_at=LATER)
    )
    assert outcome.changes.skipped_withdrawn == 1
    assert await harness.events() == events
    assert len(await _expressions(harness)) == 1


async def test_a_takedown_has_no_run_and_is_idempotent(harness: "PipelineHarness") -> None:
    await harness.publish_items(harness.document("A"))
    work = await harness.work("A")
    async with harness.env.session_factory.begin() as session:
        assert await takedown(session, work_id=work.id, note="request 2026-12-14") is True
    async with harness.env.session_factory.begin() as session:
        assert await takedown(session, work_id=work.id) is False
    [_, event] = await harness.events()
    assert (event.kind, event.run_id) == (ChangeKind.WITHDRAWN, None)
    assert event.details["reason"] == "takedown"
    async with harness.env.session_factory() as session:
        tombstone = await session.scalar(select(Tombstone))
    assert tombstone is not None
    assert (tombstone.reason, tombstone.note) == (TombstoneReason.TAKEDOWN, "request 2026-12-14")
    with pytest.raises(ValueError, match="exactly one"):
        async with harness.env.session_factory.begin() as session:
            await takedown(session)


async def test_an_expression_can_be_taken_down(harness: "PipelineHarness") -> None:
    await harness.publish_items(harness.document("A"))
    [expression] = await _expressions(harness)
    async with harness.env.session_factory.begin() as session:
        assert await takedown(session, expression_id=expression.id) is True
    async with harness.env.session_factory.begin() as session:
        assert await takedown(session, expression_id=expression.id) is False
    [_, event] = await harness.events()
    assert (event.kind, event.expression_id, event.run_id) == (
        ChangeKind.WITHDRAWN,
        expression.id,
        None,
    )
    assert event.details == {
        "scope": "expression",
        "reason": "takedown",
        "note": None,
        "language": "nl",
        "valid_from": "2026-01-01",
    }
    with pytest.raises(LookupError, match="no expression with id 999"):
        async with harness.env.session_factory.begin() as session:
            await takedown(session, expression_id=999)
    with pytest.raises(LookupError, match="no work with id 999"):
        async with harness.env.session_factory.begin() as session:
            await takedown(session, work_id=999)


# --- verdicts and failures ------------------------------------------------------------ #


async def test_a_run_that_is_not_publishable_writes_only_its_verdict(
    harness: "PipelineHarness", fixed_verdict: "type[FixedVerdict]"
) -> None:
    outcome = await harness.publish_items(
        harness.document("A"), provider=fixed_verdict(RunVerdict.HELD, "too many")
    )
    assert (outcome.verdict, outcome.published) == (RunVerdict.HELD, False)
    assert outcome.changes.new_works == 1  # what it would have published
    for model in (Work, Expression, Provision, ProvisionVersion, ChangeEvent):
        assert await harness.count(model) == 0, model
    run = await harness.the_run(outcome.run_id)
    assert (run.verdict, run.verdict_reason) == (RunVerdict.HELD, "too many")
    assert run.stats["publish"]["new_works"] == 1


async def test_events_are_appended_in_staged_order(harness: "PipelineHarness") -> None:
    outcome = await harness.publish_items(
        harness.document("B"), harness.document("A"), harness.withdrawal("B")
    )
    assert outcome.events == 3
    events = await harness.events()
    a, b = await harness.work("A"), await harness.work("B")
    assert [(e.kind, e.work_id) for e in events] == [
        (ChangeKind.ADDED, b.id),
        (ChangeKind.ADDED, a.id),
        (ChangeKind.WITHDRAWN, b.id),
    ]


async def test_an_item_that_cannot_be_applied_quarantines_the_run(
    harness: "PipelineHarness",
) -> None:
    good = harness.document("A")
    run_id = await harness.run(good)
    async with harness.env.session_factory.begin() as session:
        session.add(
            StagedItem(
                run_id=run_id,
                kind=StagedItemKind.DOCUMENT,
                native_id="B",
                raw_sha256=good[0].sha256,
                ref={"native_id": "B", "url": "https://toy.example.test/docs/B.json"},
                document={"work": {"native_id": "B"}},  # not a NormalizedDocument
            )
        )
    outcome = await harness.publish(run_id)
    assert outcome.verdict is RunVerdict.QUARANTINED
    assert "staged item" in outcome.reason and "B" in outcome.reason
    assert await harness.count(Work) == 0
    assert await harness.events() == []


async def test_a_provider_that_fails_quarantines_the_run(harness: "PipelineHarness") -> None:
    class Broken:
        async def judge(self, review: RunReview) -> Verdict:
            raise RuntimeError("baseline query timed out")

    outcome = await harness.publish_items(harness.document("A"), provider=Broken())
    assert outcome.verdict is RunVerdict.QUARANTINED
    assert "baseline query timed out" in outcome.reason
    assert await harness.count(Work) == 0


async def test_a_run_is_judged_once(harness: "PipelineHarness") -> None:
    outcome = await harness.publish_items(harness.document("A"))
    with pytest.raises(RunAlreadyJudgedError, match=f"run {outcome.run_id}"):
        await harness.publish(outcome.run_id)


async def test_only_a_finished_run_is_judged(harness: "PipelineHarness") -> None:
    with pytest.raises(UnknownRunError, match="no run with id 999"):
        await harness.publish(999)
    running = await harness.run(harness.document("A"), status=RunStatus.RUNNING)
    with pytest.raises(RunNotFinishedError, match=f"run {running} is still running"):
        await harness.publish(running)
    assert await harness.count(Work) == 0


async def test_an_unexpected_failure_names_the_staged_item(
    harness: "PipelineHarness", monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(self: object, entry: object) -> None:
        raise RuntimeError("disk full")

    monkeypatch.setattr(Applier, "_withdrawal", broken)
    outcome = await harness.publish_items(harness.document("A"), harness.withdrawal("Z"))
    assert outcome.verdict is RunVerdict.QUARANTINED
    assert "(Z): RuntimeError: disk full" in outcome.reason
    assert await harness.count(Work) == 0


async def test_a_reordering_alone_emits_nothing(harness: "PipelineHarness") -> None:
    await harness.publish_items(harness.document("A", articles=(ART1, ART2)))
    events = await harness.events()
    outcome = await harness.publish_items(
        harness.document("A", articles=(ART2, ART1), retrieved_at=LATER)
    )
    assert (outcome.changes.metadata_updates, outcome.changes.changed) == (1, 0)
    assert await harness.events() == events
    [expression] = await _expressions(harness)
    assert [path for path, _, _ in await _links(harness, expression.id)] == ["art2", "art1"]


async def test_a_document_without_provisions_is_published(harness: "PipelineHarness") -> None:
    outcome = await harness.publish_items(harness.document("A", articles=()))
    assert outcome.changes.new_works == 1
    [event] = await harness.events()
    assert event.details["provisions"] == 0


async def test_the_change_count_is_the_share_numerator(harness: "PipelineHarness") -> None:
    await harness.publish_items(harness.document("A", articles=(ART1,)), harness.document("B"))
    outcome = await harness.publish_items(
        harness.document("A", articles=(ART2,), retrieved_at=LATER), harness.withdrawal("B")
    )
    run = await harness.the_run(outcome.run_id)
    assert run.changed_count == 2
    assert outcome.changes.changed_share == 1.0


async def test_a_daily_run_that_amends_a_small_share_of_the_collection_publishes(
    harness: "PipelineHarness",
) -> None:
    # The sources discover only what changed, so a normal day stages mostly changed
    # documents. The share is measured against the source's published works, not the
    # run's own items: 1 amended work of 4 published is 25%, under the toy's 50%.
    await harness.publish_items(
        *(harness.document(key, articles=(ART1,)) for key in ("A", "B", "C", "D"))
    )
    outcome = await harness.publish_items(
        harness.document("A", articles=(ART2,), retrieved_at=LATER),
        provider=DefaultVerdictProvider(),
    )
    assert (outcome.changes.changed_items, outcome.changes.published_works) == (1, 4)
    assert outcome.changes.changed_share == pytest.approx(0.25)
    assert (outcome.verdict, outcome.published) == (RunVerdict.PUBLISHABLE, True)


async def test_a_run_that_changes_most_of_the_collection_is_held(
    harness: "PipelineHarness",
) -> None:
    await harness.publish_items(
        *(harness.document(key, articles=(ART1,)) for key in ("A", "B", "C", "D"))
    )
    outcome = await harness.publish_items(
        *(harness.document(key, articles=(ART2,), retrieved_at=LATER) for key in ("A", "B", "C")),
        provider=DefaultVerdictProvider(),
    )
    assert outcome.changes.changed_share == pytest.approx(0.75)
    assert (outcome.verdict, outcome.published) == (RunVerdict.HELD, False)
    assert "3 of 4 published works" in outcome.reason


# --- second review (W6): what the run created, history, ties, renumbering in place ---- #


async def test_works_this_run_creates_never_count_as_changed(harness: "PipelineHarness") -> None:
    # One published work. A backfill brings two new works with two versions each (the
    # second compared with the first, created in the same run) and a work it creates and
    # withdraws at once: none of them was published before, so none is a change.
    await harness.publish_items(harness.document("P"))
    outcome = await harness.publish_items(
        *(
            harness.document(
                key, version=f"{key}@{year}", valid_from=f"{year}-01-01", articles=(art,)
            )
            for key in ("N", "M")
            for year, art in ((2025, ART1), (2026, ART2))
        ),
        harness.document("Q"),
        harness.withdrawal("Q"),
        provider=DefaultVerdictProvider(),
    )
    assert (outcome.changes.changed_works, outcome.changes.published_works) == (0, 1)
    assert outcome.changes.changed_share == 0.0
    assert (outcome.verdict, outcome.published) == (RunVerdict.PUBLISHABLE, True)
    # The feed still says what the new versions changed.
    assert outcome.changes.events["removed"] == 2 and outcome.changes.events["added"] == 5


async def test_an_older_observation_never_changes_the_work(harness: "PipelineHarness") -> None:
    await harness.publish_items(harness.document("A", version="A@1", retrieved_at=LATER))
    # A new version, but retrieved before the work was last seen: its work fields are old.
    await harness.publish_items(
        harness.document("A", version="A@2", valid_from="2027-01-01", type="decree")
    )
    work = await harness.work("A")
    assert work.type == "act"
    assert len(await _expressions(harness)) == 2  # the version itself is still kept


async def test_a_backfilled_older_version_emits_no_event(harness: "PipelineHarness") -> None:
    await harness.publish_items(
        harness.document("A", version="A@2024", valid_from="2024-01-01", articles=(ART1,))
    )
    published = await harness.events()
    # Older than every stored version in Dutch: history, not a new language.
    outcome = await harness.publish_items(
        harness.document("A", version="A@2015", valid_from="2015-01-01", articles=(ART2,))
    )
    assert await harness.events() == published
    assert (outcome.changes.historical, outcome.changes.new_expressions) == (1, 0)
    assert len(await _expressions(harness)) == 2


async def test_a_version_tied_with_a_newer_observation_is_stale(
    harness: "PipelineHarness",
) -> None:
    await harness.publish_items(harness.document("A", version="A@1", articles=(ART1,)))
    await harness.publish_items(
        harness.document(
            "A", version="A@3", valid_from="2027-01-01", articles=(ART3,), retrieved_at=LATER
        )
    )
    published = await harness.events()
    # Same start as A@3, but retrieved before it: never diffed against A@3 in reverse.
    outcome = await harness.publish_items(
        harness.document("A", version="A@2", valid_from="2027-01-01", articles=(ART2,))
    )
    assert await harness.events() == published
    assert outcome.changes.stale == 1
    assert [e.native_id for e in await _expressions(harness)] == ["A@1", "A@3"]


async def test_an_identical_copy_records_the_later_retrieval(harness: "PipelineHarness") -> None:
    await harness.publish_items(harness.document("A", articles=(ART1,)))
    events = await harness.events()
    outcome = await harness.publish_items(
        harness.document("A", articles=(ART1,), retrieved_at=LATER)
    )
    assert outcome.changes.unchanged == 1
    assert await harness.events() == events
    [expression] = await _expressions(harness)
    assert (expression.retrieved_at, expression.run_id) == (LATER, outcome.run_id)
    assert expression.observed_at == NOW


async def test_a_new_number_at_the_same_path_is_published_as_renumbered(
    harness: "PipelineHarness",
) -> None:
    await harness.publish_items(harness.document("A", version="A@1", articles=(ART1,)))
    published = await harness.events()
    raw, document = harness.document("A", version="A@2", valid_from="2027-01-01", articles=(ART1,))
    [provision] = document.provisions
    renumbered = document.model_copy(
        update={"provisions": (provision.model_copy(update={"number": "1a"}),)}
    )
    await harness.publish_items((raw, renumbered))
    [event] = await harness.events(after=published[-1].id)
    assert event.kind is ChangeKind.RENUMBERED
    assert (event.details["path"], event.details["previous_path"]) == ("art1", "art1")
    assert (event.details["number"], event.details["previous_number"]) == ("1a", "1")
    assert (event.details["text_changed"], event.details["similarity"]) == (False, 1.0)
    assert event.details["change_class"] == "moved"
    assert event.provision_version_id != event.previous_provision_version_id


# --- the health gauges follow the stored verdict (docs/health.md §7.1) ------------------ #

VERDICT_GAUGE = "lawc_health_run_verdict"
LAST_GOOD_GAUGE = "lawc_health_last_good_run_timestamp_seconds"
QUARANTINES = "lawc_health_quarantines_total"
EARLIER = datetime(2026, 12, 13, 4, 40, tzinfo=UTC)  # the seeded last good run


@pytest.fixture
def gauges(monkeypatch: pytest.MonkeyPatch) -> HealthMetrics:
    """Health metrics on a private registry, standing in for the process-wide ones.

    A provider other than `HealthEvaluator`, and `lawc release`, record into
    `HEALTH_METRICS`; the test swaps it, so nothing is shared between tests or workers.
    The gauges start as after a publishable run that finished at `EARLIER`.
    """
    metrics = HealthMetrics(CollectorRegistry())
    monkeypatch.setattr(health_evaluator, "HEALTH_METRICS", metrics)
    for verdict in RunVerdict:
        metrics.verdict.labels("toy_source", verdict.value).set(
            1 if verdict is RunVerdict.PUBLISHABLE else 0
        )
    metrics.last_good.labels("toy_source").set(EARLIER.timestamp())
    return metrics


def _gauge(metrics: HealthMetrics, name: str, **labels: str) -> float | None:
    return metrics.registry.get_sample_value(name, {"source": "toy_source", **labels})


def _shows(metrics: HealthMetrics) -> list[str]:
    """The verdicts the verdict gauge shows as 1 (exactly one, when it is consistent)."""
    return [v.value for v in RunVerdict if _gauge(metrics, VERDICT_GAUGE, verdict=v.value) == 1]


async def _unappliable_run(harness: "PipelineHarness") -> int:
    good = harness.document("A")
    run_id = await harness.run(good)
    async with harness.env.session_factory.begin() as session:
        session.add(
            StagedItem(
                run_id=run_id,
                kind=StagedItemKind.DOCUMENT,
                native_id="B",
                raw_sha256=good[0].sha256,
                ref={"native_id": "B", "url": "https://toy.example.test/docs/B.json"},
                document={"work": {"native_id": "B"}},  # not a NormalizedDocument
            )
        )
    return run_id


async def test_an_apply_failure_shows_quarantined_and_keeps_the_last_good_run(
    harness: "PipelineHarness", gauges: HealthMetrics
) -> None:
    # The evaluator is never asked: the change set could not be computed.
    evaluator = HealthEvaluator(metrics=gauges)
    outcome = await harness.publish(await _unappliable_run(harness), evaluator)
    assert outcome.verdict is RunVerdict.QUARANTINED
    assert _shows(gauges) == ["quarantined"]
    assert _gauge(gauges, LAST_GOOD_GAUGE) == EARLIER.timestamp()
    assert _gauge(gauges, QUARANTINES, check="apply") == 1


async def test_a_baseline_that_cannot_be_read_shows_quarantined(
    harness: "PipelineHarness", gauges: HealthMetrics, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def down(*args: object, **kwargs: object) -> None:
        raise RuntimeError("baseline query timed out")

    monkeypatch.setattr(health_evaluator, "load_baseline", down)
    outcome = await harness.publish_items(
        harness.document("A"), provider=HealthEvaluator(metrics=gauges)
    )
    assert outcome.verdict is RunVerdict.QUARANTINED
    assert _shows(gauges) == ["quarantined"]
    assert _gauge(gauges, LAST_GOOD_GAUGE) == EARLIER.timestamp()
    assert _gauge(gauges, QUARANTINES, check="provider_error") == 1


async def test_any_provider_that_raises_shows_quarantined(
    harness: "PipelineHarness", gauges: HealthMetrics
) -> None:
    class Broken:
        async def judge(self, review: RunReview) -> Verdict:
            raise RuntimeError("the verdict service is down")

    outcome = await harness.publish_items(harness.document("A"), provider=Broken())
    assert outcome.verdict is RunVerdict.QUARANTINED
    assert _shows(gauges) == ["quarantined"]
    assert _gauge(gauges, LAST_GOOD_GAUGE) == EARLIER.timestamp()
    assert _gauge(gauges, QUARANTINES, check="provider_error") == 1


async def test_a_published_run_advances_the_last_good_run_to_its_finish(
    harness: "PipelineHarness", gauges: HealthMetrics
) -> None:
    outcome = await harness.publish_items(harness.document("A"))  # FixedVerdict: publishable
    run = await harness.the_run(outcome.run_id)
    assert run.finished_at is not None
    assert _shows(gauges) == ["publishable"]
    assert _gauge(gauges, LAST_GOOD_GAUGE) == run.finished_at.timestamp()


async def test_a_publish_that_rolls_back_moves_no_gauge(
    harness: "PipelineHarness",
    gauges: HealthMetrics,
    fixed_verdict: "type[FixedVerdict]",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def lost(*args: object, **kwargs: object) -> None:
        raise ConnectionError("the database went away")

    monkeypatch.setattr(publish_module, "_record", lost)
    with pytest.raises(ConnectionError):
        await harness.publish_items(
            harness.document("A"), provider=fixed_verdict(RunVerdict.QUARANTINED, "bad")
        )
    assert _shows(gauges) == ["publishable"]
    assert _gauge(gauges, LAST_GOOD_GAUGE) == EARLIER.timestamp()
    assert _gauge(gauges, QUARANTINES, check="provider_error") is None


async def test_releasing_the_held_run_shows_publishable_and_advances_the_last_good_run(
    harness: "PipelineHarness", gauges: HealthMetrics, fixed_verdict: "type[FixedVerdict]"
) -> None:
    held = await harness.publish_items(
        harness.document("A"), provider=fixed_verdict(RunVerdict.HELD, "too many")
    )
    assert _shows(gauges) == ["held"]
    assert _gauge(gauges, LAST_GOOD_GAUGE) == EARLIER.timestamp()

    await release_run(harness.env.session_factory, held.run_id)
    run = await harness.the_run(held.run_id)
    assert run.finished_at is not None
    assert _shows(gauges) == ["publishable"]
    assert _gauge(gauges, LAST_GOOD_GAUGE) == run.finished_at.timestamp()


async def test_releasing_an_older_run_leaves_the_newer_runs_verdict(
    harness: "PipelineHarness", gauges: HealthMetrics, fixed_verdict: "type[FixedVerdict]"
) -> None:
    held = await harness.publish_items(
        harness.document("A"), provider=fixed_verdict(RunVerdict.HELD, "too many")
    )
    await harness.publish_items(
        harness.document("B"), provider=fixed_verdict(RunVerdict.QUARANTINED, "blank titles")
    )
    await release_run(harness.env.session_factory, held.run_id)
    run = await harness.the_run(held.run_id)
    assert run.finished_at is not None
    # The newest run is still quarantined, so its alert keeps firing; the data is fresh.
    assert _shows(gauges) == ["quarantined"]
    assert _gauge(gauges, LAST_GOOD_GAUGE) == run.finished_at.timestamp()
