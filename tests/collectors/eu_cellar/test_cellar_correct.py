"""`lawc reparse eu_cellar --expressions FILE` (W59): published documents read again.

End to end on a private Postgres database. A `sparql` backfill publishes two works through the
mock CELLAR with an older reader, which misreads the documents in `broken` (`misread`):
an OJ C notice in English and Dutch (Formex) and a decision in English (XHTML). The correction
then reads named documents again with today's reader. Its network fails on any call, so every
test also proves that nothing is asked from the EU.
"""

import io
import json
import re
import zipfile
from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

import httpx2
import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from lawc import cli
from lawc.blobstore import InMemoryBlobStore
from lawc.collectors.base import (
    DELETED_KEY,
    NormalizedDocument,
    NormalizedExpression,
    ParseError,
    RawSnapshot,
)
from lawc.collectors.eu_cellar.collector import EuCellarCollector
from lawc.collectors.eu_cellar.sparql import (
    METADATA_ROW_CAP,
    metadata_query,
    modified_query,
    standing_query,
)
from lawc.collectors.registry import RegisteredSource, load_source_package
from lawc.config import get_settings
from lawc.db.models import (
    ChangeEvent,
    Expression,
    FetchState,
    IdentifierAlias,
    Run,
    RunKind,
    RunVerdict,
    Source,
    Tombstone,
    TombstoneReason,
    Work,
)
from lawc.db.models import RawSnapshot as RawSnapshotRow
from lawc.db.repository import Repository
from lawc.db.session import create_session_factory
from lawc.db.text_check import open_texts
from lawc.fetch import ManualClock
from lawc.pipeline import (
    DefaultVerdictProvider,
    ReleaseRefusedError,
    release_run,
    run_pipeline,
)
from lawc.pipeline.service import republish_run
from lawc.pipeline.verdicts import CORRECTS, RunReview, Verdict, VerdictProvider
from lawc.runs import correct
from lawc.runs.correct import correct_expressions
from lawc.runs.reparse import ReparseRefusedError, reparse_run
from lawc.runs.service import RunEnvironment
from lawc.runs.text_check import check_open

if TYPE_CHECKING:
    from tests.collectors.eu_cellar.conftest import CellarApi, Kit

NOTICE = "642e787c-f503-11f1-a9c0-01aa75ed71a1"  # C/2026/6591
DECISION = "f516335b-bd75-43db-bad5-ec03de8b88c2"  # 2006/914/EC
EN, NL, XHTML = f"{NOTICE}.en", f"{NOTICE}.nl", f"{DECISION}.en"
DAY = date(2026, 12, 11)


class NoNetwork(httpx2.AsyncBaseTransport):
    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        msg = f"a correction sent a request: {request.method} {request.url}"
        raise AssertionError(msg)


class Published:
    async def judge(self, review: RunReview) -> Verdict:
        return Verdict(RunVerdict.PUBLISHABLE, "published for the test")


class Held:
    async def judge(self, review: RunReview) -> Verdict:
        return Verdict(RunVerdict.HELD, "held for the test")


def rows(kit: "type[Kit]", work: str, fixture: str, **changed: list[str]) -> list[dict[str, Any]]:
    """What CELLAR says of a work: the fixture's metadata, with some values changed."""
    meta = json.loads((kit.fixtures / f"{fixture}.meta.json").read_bytes())
    metadata: dict[str, list[str]] = {**meta["ref"]["hints"]["metadata"], **changed}
    uri = {"type": "uri", "value": f"{kit.cellar}{work}"}
    return [
        {"work": uri, "k": {"type": "literal", "value": key}, "v": {"type": "literal", "value": v}}
        for key, values in metadata.items()
        for v in values
    ]


def notice(kit: "type[Kit]", **changed: list[str]) -> list[dict[str, Any]]:
    return rows(kit, NOTICE, "oj_c_notice_en", **{"format": ["ENG|fmx4", "NLD|fmx4"], **changed})


def decision(kit: "type[Kit]", **changed: list[str]) -> list[dict[str, Any]]:
    return rows(kit, DECISION, "xhtml_decision_with_agreement_en", **changed)


@pytest.fixture
def api(kit: "type[Kit]") -> "CellarApi":
    page = (kit.fixtures / "xhtml_decision_with_agreement_en.raw.xhtml").read_bytes()
    return kit.Api(
        rows=notice(kit) + decision(kit, format=["ENG|fmx4", "ENG|xhtml"]),  # it has no Formex
        sweeps={
            ("2026-12-11T00:00:00+00:00", kit.first): kit.sweep_rows([NOTICE, DECISION]),
            ("2026-12-12T00:00:00+00:00", kit.first): kit.sweep_rows([NOTICE]),
        },
        files={
            (NOTICE, "ENG", "fmx4"): (kit.fixtures / "oj_c_notice_en.raw.zip").read_bytes(),
            (NOTICE, "NLD", "fmx4"): (kit.fixtures / "oj_c_notice_nl.raw.zip").read_bytes(),
            (DECISION, "ENG", "xhtml"): page,
        },
    )


@pytest.fixture
def database(fresh_database_url: str) -> Iterator[str]:
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("LAWC_DATABASE_URL", fresh_database_url)
        get_settings.cache_clear()
        yield fresh_database_url
    get_settings.cache_clear()


@pytest.fixture
async def env(
    database: str, api: "CellarApi", monkeypatch: pytest.MonkeyPatch, pin_now: Callable[..., None]
) -> AsyncIterator[RunEnvironment]:
    engine = create_async_engine(database, poolclass=NullPool)
    env = RunEnvironment(
        engine=engine,
        session_factory=create_session_factory(engine),
        blobstore=InMemoryBlobStore(),
        transport=api.transport(),
        clock=ManualClock(),
    )
    monkeypatch.setattr(cli, "open_environment", lambda settings: env)
    try:
        yield env
    finally:
        await engine.dispose()


def misread(document: NormalizedDocument) -> NormalizedDocument:
    """The first provision with another text, and the last one lost if there are more."""
    first, *others = document.provisions
    wrong = first.model_copy(update={"text": f"{first.text} [misread]"})
    return document.model_copy(update={"provisions": (wrong, *others[:-1])})


@dataclass
class Library:
    """The published documents, and what a correction does to them."""

    env: RunEnvironment
    source: RegisteredSource
    api: "CellarApi"
    monkeypatch: pytest.MonkeyPatch
    run_id: int = 0
    real: dict[str, NormalizedDocument] = field(default_factory=dict)
    """What today's reader makes of each collected document."""

    async def collect(
        self,
        *,
        day: date = DAY,
        broken: frozenset[str] = frozenset({EN, NL, XHTML}),
        verdicts: VerdictProvider | None = None,
    ) -> int:
        """One run over CELLAR with the older reader; its id."""
        real = EuCellarCollector.parse

        def older(collector: EuCellarCollector, raw: RawSnapshot) -> NormalizedDocument:
            document = real(collector, raw)
            name = raw.ref.expression_native_id or ""
            self.real[name] = document
            if name not in broken:
                return document
            return misread(document)

        with self.monkeypatch.context() as patch:
            patch.setattr(EuCellarCollector, "parse", older)
            outcome = await run_pipeline(
                self.env,
                self.source,
                kind=RunKind.BACKFILL,
                window=(day, day),
                route="sparql",
                verdicts=verdicts or DefaultVerdictProvider(),
            )
        assert outcome.run.failed == 0, outcome.run
        return outcome.run.run_id

    async def correct(self, *documents: str, verdicts: VerdictProvider | None = None) -> Any:
        self.env.transport, self.env.clock = NoNetwork(), None
        return await correct_expressions(self.env, self.source, documents, verdicts=verdicts)

    async def texts(self, document: str) -> list[tuple[str, str]]:
        """The published provisions of a document, in order."""
        async with self.env.session_factory() as session:
            found = await session.scalar(
                select(Expression.id).where(Expression.native_id == document)
            )
            assert found is not None
            return [(p.path, p.text) for p in await Repository(session).provisions_of(found)]

    def today(self, document: str) -> list[tuple[str, str]]:
        return [(p.path, p.text) for p in self.real[document].provisions]

    async def fields(self) -> dict[str, dict[str, Any]]:
        """Every column of every document and work, but the run that wrote it and when; and
        the works' aliases."""
        async with self.env.session_factory() as session:
            found = [
                *(await session.scalars(select(Expression))),
                *(await session.scalars(select(Work))),
            ]
            aliases = await session.scalars(select(IdentifierAlias))
            named = {f"{a.scheme}:{a.value}": a.work_id for a in aliases}
        return {"aliases": named} | {
            f"{type(row).__name__} {row.native_id}": {
                column.key: getattr(row, column.key)
                for column in row.__mapper__.column_attrs
                if column.key not in {"run_id", "updated_at"}
            }
            for row in found
        }

    async def correct_and_release(self, *documents: str) -> Any:
        outcome = await self.correct(*documents)
        await release_run(self.env.session_factory, outcome.run.run_id)
        return outcome

    async def events(self, run_id: int) -> list[ChangeEvent]:
        async with self.env.session_factory() as session:
            return list(
                await session.scalars(
                    select(ChangeEvent).where(ChangeEvent.run_id == run_id).order_by(ChangeEvent.id)
                )
            )

    async def stats(self, run_id: int) -> dict[str, Any]:
        async with self.env.session_factory() as session:
            run = await session.get_one(Run, run_id)
        return run.stats

    async def requests(self) -> list[tuple[Any, ...]]:
        """What is remembered of each request to the source."""
        async with self.env.session_factory() as session:
            rows = await session.scalars(select(FetchState).order_by(FetchState.url))
            return [(s.url, s.raw_sha256, s.last_outcome, s.last_fetched_at) for s in rows]

    async def count(self, model: Any) -> int:
        async with self.env.session_factory() as session:
            return await session.scalar(select(func.count()).select_from(model)) or 0


@pytest.fixture
async def library(
    env: RunEnvironment,
    eu_cellar: RegisteredSource,
    api: "CellarApi",
    monkeypatch: pytest.MonkeyPatch,
) -> Library:
    library = Library(env, eu_cellar, api, monkeypatch)
    library.run_id = await library.collect()
    return library


# --- what a correction does ----------------------------------------------------------- #


async def test_only_the_text_changes_and_only_after_the_release(library: Library) -> None:
    before = {name: await library.texts(name) for name in (EN, NL, XHTML)}
    assert len(before[XHTML]) == len(library.today(XHTML)) - 1  # one provision was lost
    fields, state = await library.fields(), await library.requests()
    raw_files = await library.count(RawSnapshotRow)

    outcome = await library.correct(EN, NL, XHTML)

    run = outcome.run
    assert (run.discovered, run.parsed, run.failed) == (3, 3, 0), run.error
    assert outcome.publish.verdict is RunVerdict.HELD
    assert {name: await library.texts(name) for name in before} == before
    assert await library.fields() == fields

    released = await release_run(library.env.session_factory, run.run_id)

    assert released.changes.corrections == 3
    assert released.changes.metadata_updates == 0
    for name, misread_texts in before.items():
        after = await library.texts(name)
        assert after == library.today(name), name
        assert after != misread_texts, name
    assert await library.fields() == fields  # every other field and every date
    events = await library.events(run.run_id)
    assert events
    assert all(event.details["correction"] is True for event in events)
    assert all(event.previous_expression_id == event.expression_id for event in events)
    assert await library.requests() == state
    assert await library.count(RawSnapshotRow) == raw_files


async def test_the_second_reading_sees_the_fault_and_its_correction(library: Library) -> None:
    async def open_now() -> list[str]:
        async with library.env.session_factory() as session:
            source_id = await session.scalar(select(Run.source_id).limit(1))
            assert source_id is not None
            return sorted(text.native_id for text in await open_texts(session, source_id))

    async def compared_again() -> list[str]:
        sessions, files = library.env.session_factory, library.env.blobstore
        await check_open(sessions, files, library.source)
        return await open_now()

    found = (await library.stats(library.run_id))["second_reading"]
    assert (found["differs"], found["failed"], found["not_checked"]) == (2, 0, 1)
    assert await open_now() == sorted([EN, NL])  # the XHTML file cannot be compared

    outcome = await library.correct(EN, NL)  # held: nobody sees its text yet
    found = (await library.stats(outcome.run.run_id))["second_reading"]
    assert (found["checked"], found["differs"]) == (2, 0)
    assert await compared_again() == sorted([EN, NL])

    await release_run(library.env.session_factory, outcome.run.run_id)
    assert await compared_again() == []


async def test_a_document_that_reads_the_same_gives_no_event(
    env: RunEnvironment,
    eu_cellar: RegisteredSource,
    api: "CellarApi",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library = Library(env, eu_cellar, api, monkeypatch)
    await library.collect(broken=frozenset({NL}))

    outcome = await library.correct(EN, NL, XHTML)

    changes = outcome.publish.changes
    assert (changes.corrections, changes.unchanged, changes.changed_works) == (1, 2, 1)
    async with env.session_factory() as session:
        dutch = await session.scalar(select(Expression.id).where(Expression.native_id == NL))
    assert dutch is not None
    await release_run(env.session_factory, outcome.run.run_id)
    assert {e.expression_id for e in await library.events(outcome.run.run_id)} == {dutch}


async def test_only_the_named_documents_are_read(library: Library) -> None:
    outcome = await library.correct(EN, EN)  # named twice, read once

    assert outcome.run.discovered == 1
    assert (await library.stats(outcome.run.run_id))["duplicates"] == 0
    assert outcome.publish.changes.documents == 1


@pytest.fixture
async def unchanged(
    env: RunEnvironment,
    eu_cellar: RegisteredSource,
    api: "CellarApi",
    monkeypatch: pytest.MonkeyPatch,
) -> Library:
    """Documents that today's reader reads as they are published."""
    library = Library(env, eu_cellar, api, monkeypatch)
    await library.collect(broken=frozenset())
    return library


async def test_a_correction_is_held_even_when_it_changes_nothing(unchanged: Library) -> None:
    outcome = await unchanged.correct(EN)

    assert outcome.publish.changes.changed_works == 0
    assert outcome.publish.verdict is RunVerdict.HELD
    assert f"lawc release {outcome.run.run_id}" in outcome.publish.reason


async def test_a_correction_whose_publish_died_is_held_when_the_worker_takes_it_up(
    unchanged: Library,
) -> None:
    run_id = (await unchanged.correct(EN)).run.run_id
    async with unchanged.env.session_factory.begin() as session:  # as a killed process leaves it
        await session.execute(
            update(Run).where(Run.id == run_id).values(verdict=None, verdict_reason=None)
        )

    again = await republish_run(
        unchanged.env,
        unchanged.source,
        run_id,
        provider=DefaultVerdictProvider(),
        retention=timedelta(days=3),
    )

    assert again.publish is not None
    assert again.publish.verdict is RunVerdict.HELD


async def test_what_the_run_records(library: Library) -> None:
    outcome = await library.correct(EN, XHTML)

    stats = await library.stats(outcome.run.run_id)
    assert stats["window"] is None  # it collected no days
    counts = {"documents": 2, "answers": 1, "missing": 0, "not_described": 0}
    counts |= {"kept_documents": 0}
    assert stats[CORRECTS] == {**counts, "kept": {}, "unread": [], "kept_in": {}}
    assert outcome.summary()[CORRECTS] == {**counts, "kept": {}, "unread": 0}
    with pytest.raises(ReparseRefusedError, match="is a correction"):
        await reparse_run(library.env, library.source, outcome.run.run_id)


# --- which metadata a document is read with -------------------------------------------- #


async def test_an_answer_from_after_its_run_is_not_used(library: Library, kit: "type[Kit]") -> None:
    library.api.rows = notice(kit, format=["ENG|fmx4"])  # there is no Dutch file any more
    await library.collect(day=DAY + timedelta(days=1), verdicts=Held())

    outcome = await library.correct(EN, NL)

    assert (outcome.run.parsed, outcome.run.failed) == (2, 0)


async def test_the_newest_answer_of_its_time_is_used(
    env: RunEnvironment,
    eu_cellar: RegisteredSource,
    api: "CellarApi",
    kit: "type[Kit]",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library = Library(env, eu_cellar, api, monkeypatch)
    now = api.rows
    api.rows = notice(kit, format=["ENG|fmx4"]) + decision(kit, format=["ENG|xhtml"])
    await library.collect()
    api.rows = now
    await library.collect(day=DAY + timedelta(days=1), verdicts=Published())  # the Dutch is new

    outcome = await library.correct(NL)

    assert (outcome.run.parsed, outcome.run.failed) == (1, 0)


async def test_a_file_older_than_its_run_is_read_with_the_answer_of_the_run(
    library: Library, kit: "type[Kit]"
) -> None:
    """A run that reuses a dead run's files publishes them with the time they were fetched."""
    library.api.rows = notice(kit, title=["ENG|Another title", "NLD|Een andere titel"])
    await library.collect(day=DAY + timedelta(days=1))
    async with library.env.session_factory.begin() as session:
        first = await session.scalar(select(func.min(RawSnapshotRow.created_at)))
        assert first is not None
        old = first - timedelta(days=1)
        await session.execute(update(Expression).values(retrieved_at=old))
    fields = await library.fields()

    outcome = await library.correct(EN)
    await release_run(library.env.session_factory, outcome.run.run_id)

    assert await library.fields() == fields
    assert fields[f"Expression {EN}"]["title"] == "Another title"


OTHER = {
    "title": ["ENG|Another title", "NLD|Een andere titel"],
    "oj_reference": ["C/2026/1"],
    "eli": ["http://data.europa.eu/eli/C/2026/1/oj"],
    "date_publication": ["2026-12-01"],
    "issue_date": ["2026-12-01"],
    "date_end_of_validity": ["2027-12-01"],
    "sector": ["9"],
}


async def test_an_answer_that_is_gone_brings_no_older_field_back(
    library: Library, kit: "type[Kit]"
) -> None:
    """One answer is kept for each question: a later run that is never published can replace
    the one a document was published with, and only an older one is left."""
    library.api.rows = notice(kit, **OTHER)
    await library.collect(day=DAY + timedelta(days=1), verdicts=Published())
    fields = await library.fields()
    library.api.rows = notice(kit, title=["ENG|Never published", "NLD|Nooit"])
    await library.collect(day=DAY + timedelta(days=1), verdicts=Held())

    outcome = await library.correct_and_release(EN)

    assert outcome.publish.changes.corrections == 1
    assert await library.fields() == fields
    found = (await library.stats(outcome.run.run_id))[CORRECTS]
    assert {"title", "gazette_ref", "valid_from", "work.metadata"} <= set(found["kept"])
    assert set(found["kept"].values()) == {1}
    assert found["kept_in"] == {EN: sorted(found["kept"])}


async def test_a_document_corrected_twice_keeps_its_other_fields(
    library: Library, kit: "type[Kit]"
) -> None:
    fields = await library.fields()
    library.api.rows = notice(kit, **OTHER)
    await library.collect(day=DAY + timedelta(days=1), verdicts=Held())

    first = await library.correct_and_release(EN)
    paths = await library.texts(EN)
    second = await library.correct_and_release(EN)

    assert first.publish.changes.corrections == 1
    assert (second.publish.changes.corrections, second.publish.changes.unchanged) == (0, 1)
    assert await library.fields() == fields
    assert await library.texts(EN) == paths


async def test_a_document_older_than_another_of_its_work_does_not_count_the_works_fields(
    library: Library, kit: "type[Kit]"
) -> None:
    """A run sets the fields of a work only from its latest document."""
    library.api.rows = notice(kit, format=["ENG|fmx4"], sector=["9"])
    await library.collect(day=DAY + timedelta(days=1), verdicts=Published())
    fields = await library.fields()

    outcome = await library.correct_and_release(NL)

    assert outcome.publish.changes.corrections == 1
    assert (await library.stats(outcome.run.run_id))[CORRECTS]["kept"] == {}
    assert await library.fields() == fields


async def test_every_other_field_is_kept_and_a_difference_counted(library: Library) -> None:
    """Each has a value the parser does not give; for three the parser finds none at all."""
    odd = {
        "title": "Kept",
        "valid_from": date(2001, 1, 1),
        "valid_to": date(2002, 1, 1),
        "efficacy_from": date(2001, 2, 1),
        "efficacy_to": date(2001, 3, 1),
        "published_on": date(2001, 1, 2),
        "gazette_ref": None,
        "source_declared": True,
        "authoritative": False,
        "authentic_url": "https://example.test/kept",
        "source_format": "kept",
        "schema_version": "kept",
        "source_metadata": {"kept": True},
        "extent": ["XX-N", "XX-S"],
        "source_changed_on": date(2001, 1, 3),
        "state": "no_longer_current",
        "state_since": date(2001, 1, 4),
        "page_url": "https://example.test/page",
    }
    work = {"jurisdiction": "XX", "type": "kept", "source_metadata": {"kept": "too"}}
    config = library.source.config.model_copy(update={"extents": {"XX-N": "N", "XX-S": "S"}})
    library.source = replace(library.source, config=config)
    async with library.env.session_factory.begin() as session:
        found = await session.scalar(select(Expression).where(Expression.native_id == EN))
        assert found is not None
        assert all(getattr(found, name) != value for name, value in odd.items())
        await session.execute(update(Expression).where(Expression.id == found.id).values(**odd))
        await session.execute(update(Work).where(Work.id == found.work_id).values(**work))
    fields = await library.fields()

    outcome = await library.correct_and_release(EN)

    names = {name.replace("source_metadata", "metadata") for name in odd}
    names |= {f"work.{name.replace('source_metadata', 'metadata')}" for name in work}
    identity = {"native_id", "language", "raw_sha256", "source_url", "retrieved_at"}
    identity |= {"first_seen"}  # what a reader tells publishing: it has no column
    assert {n for n in names if "." not in n} == set(NormalizedExpression.model_fields) - identity
    kept = (await library.stats(outcome.run.run_id))[CORRECTS]["kept"]
    assert kept == dict.fromkeys(sorted(names), 1)
    assert await library.fields() == fields
    assert await library.texts(EN) == library.today(EN)


async def test_the_integrity_of_the_download_is_kept(library: Library) -> None:
    """The run records it, not the parser: it is no difference."""
    async with library.env.session_factory.begin() as session:
        found = await session.scalar(select(Expression).where(Expression.native_id == EN))
        assert found is not None
        found.source_metadata = {**found.source_metadata, "integrity": {"status": "verified"}}
    fields = await library.fields()

    outcome = await library.correct_and_release(EN)

    assert (await library.stats(outcome.run.run_id))[CORRECTS]["kept"] == {}
    assert await library.fields() == fields


async def test_the_lists_of_names_are_bounded_and_the_counts_are_not(
    library: Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(correct, "MAX_NAMED", 1)
    async with library.env.session_factory.begin() as session:
        await session.execute(update(Expression).values(title="Another title"))

    outcome = await library.correct(EN, NL, XHTML)

    found = (await library.stats(outcome.run.run_id))[CORRECTS]
    assert (len(found["kept_in"]), found["kept"]) == (1, {"title": 3})
    assert found["kept_documents"] == 3
    assert outcome.summary()[CORRECTS]["kept_documents"] == 3
    assert "and 3 read differently in a field other than the text" in outcome.publish.reason


async def test_one_version_of_a_series_is_corrected_with_its_own_fields(
    library: Library, kit: "type[Kit]"
) -> None:
    """The work of a consolidation is its series, whose id is not the CELLAR id; its versions
    are documents of one work and one language."""
    uuids = ["5f2552c2-cc45-11e6-ad7c-01aa75ed71a1", "d0d0d0d0-0000-4000-8000-000000000679"]
    second_version = {  # invented: the GDPR has one consolidation
        "celex": ["02016R0679-20261201"],
        "date_consolidated": ["2026-12-01"],
        "eli": ["http://data.europa.eu/eli/reg/2016/679/2026-12-01"],
        "id_document": ["celex:02016R0679-20261201", "consolidation:2016R0679/20261201"],
    }
    day = DAY + timedelta(days=1)
    for uuid, changed in zip(uuids, ({}, second_version), strict=True):
        metadata: dict[str, list[str]] = {"format": ["ENG|fmx4"], **changed}
        library.api.rows = rows(kit, uuid, "gdpr_consolidated_en", **metadata)
        library.api.sweeps[(f"{day}T00:00:00+00:00", kit.first)] = kit.sweep_rows([uuid])
        body = (kit.fixtures / "gdpr_consolidated_en.raw.zip").read_bytes()
        library.api.files[(uuid, "ENG", "fmx4")] = body
        await library.collect(day=day, broken=frozenset({f"{uuid}.en"}), verdicts=Published())
        day += timedelta(days=1)
    first, second = (f"{uuid}.en" for uuid in uuids)
    fields, untouched = await library.fields(), await library.texts(second)
    assert {fields[f"Expression {name}"]["work_id"] for name in (first, second)} == {
        fields["Work consolidated:32016R0679"]["id"]
    }

    outcome = await library.correct_and_release(first)

    assert (outcome.run.parsed, outcome.publish.changes.corrections) == (1, 1)
    assert (await library.stats(outcome.run.run_id))[CORRECTS]["kept"] == {}
    assert await library.texts(first) == library.today(first)
    assert await library.texts(second) == untouched
    assert await library.fields() == fields


DELETED = ("Deleted by 32026R0001", "32026R0001")


def without_article_97(kit: "type[Kit]") -> bytes:
    """The GDPR as if a later act had deleted its Article 97 (invented)."""
    source = zipfile.ZipFile(
        io.BytesIO((kit.fixtures / "gdpr_consolidated_en.raw.zip").read_bytes())
    )
    begin = b'<?CLG.MDFO ID="O1" IDREF="C1" ACTION="DELETED" ACTIVE.DOC="32026R0001"?>'
    end = b'<?CLG.MDFC ID="C1" IDREF="O1"?>'
    article = re.compile(rb'<ARTICLE IDENTIFIER="097">.*?</ARTICLE>', re.DOTALL)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name in source.namelist():
            data = article.sub(lambda found: begin + found[0] + end, source.read(name))
            archive.writestr(name, data)
    return buffer.getvalue()


def from_before(document: NormalizedDocument) -> NormalizedDocument:
    """Another reading of the same file, without a list of deleted articles."""
    metadata = {k: v for k, v in document.expression.metadata.items() if k != DELETED_KEY}
    return document.model_copy(
        update={
            "expression": document.expression.model_copy(update={"metadata": metadata}),
            "provisions": tuple(
                p.model_copy(update={"text": "The Commission shall report."})
                if p.path == "art_97"
                else p
                for p in document.provisions
            ),
        }
    )


@pytest.fixture
async def two_versions(
    library: Library, kit: "type[Kit]", monkeypatch: pytest.MonkeyPatch
) -> tuple[str, str]:
    """Two versions of the GDPR with the deletion: the first in another reading, the second in
    today's."""
    monkeypatch.setitem(globals(), "misread", from_before)
    uuids = ["5f2552c2-cc45-11e6-ad7c-01aa75ed71a1", "d0d0d0d0-0000-4000-8000-000000000679"]
    second = {
        "celex": ["02016R0679-20261201"],
        "date_consolidated": ["2026-12-01"],
        "id_document": ["celex:02016R0679-20261201", "consolidation:2016R0679/20261201"],
    }
    first_name, second_name = (f"{uuid}.en" for uuid in uuids)
    day = DAY + timedelta(days=1)
    for uuid, changed in zip(uuids, ({}, second), strict=True):
        metadata: dict[str, list[str]] = {"format": ["ENG|fmx4"], **changed}
        library.api.rows = rows(kit, uuid, "gdpr_consolidated_en", **metadata)
        library.api.sweeps[(f"{day}T00:00:00+00:00", kit.first)] = kit.sweep_rows([uuid])
        library.api.files[(uuid, "ENG", "fmx4")] = without_article_97(kit)
        library.run_id = await library.collect(
            day=day, broken=frozenset({first_name}), verdicts=Published()
        )
        day += timedelta(days=1)
    return first_name, second_name


async def test_the_next_version_does_not_announce_an_old_deletion_as_new(
    library: Library, two_versions: tuple[str, str]
) -> None:
    found = [
        (e.kind.value, e.details["path"], e.details["correction"], e.details["deleted_by"])
        for e in await library.events(library.run_id)
    ]

    assert found == [("modified", "art_97", True, DELETED[1])]


async def test_a_correction_brings_the_list_of_deletions(
    library: Library, two_versions: tuple[str, str]
) -> None:
    first = f"Expression {two_versions[0]}"
    before = await library.fields()
    assert DELETED_KEY not in before[first]["source_metadata"]

    outcome = await library.correct_and_release(two_versions[0])

    after = await library.fields()
    assert (await library.stats(outcome.run.run_id))[CORRECTS]["kept"] == {}
    assert after[first]["source_metadata"].pop(DELETED_KEY) == {"art_97": DELETED[1]}
    assert after == before
    assert dict(await library.texts(two_versions[0]))["art_97"] == DELETED[0]
    [event] = await library.events(outcome.run.run_id)
    assert (event.details["correction"], event.details["deleted_by"]) == (True, DELETED[1])


async def test_a_document_with_only_a_newer_answer_is_refused(
    library: Library, kit: "type[Kit]"
) -> None:
    library.api.rows = notice(kit, title=["ENG|Another title"]) + decision(
        kit, format=["ENG|xhtml"]
    )
    await library.collect(verdicts=Held())  # the same question: its answer replaces the first
    runs = await library.count(Run)

    with pytest.raises(ReparseRefusedError, match="no stored metadata") as refused:
        await library.correct(EN, XHTML)

    assert EN in str(refused.value)
    assert XHTML in str(refused.value)
    assert await library.count(Run) == runs


@pytest.mark.parametrize("moved", [False, True])
async def test_a_document_its_metadata_no_longer_gives_is_a_named_failure(
    library: Library, monkeypatch: pytest.MonkeyPatch, moved: bool
) -> None:
    """Today's collector leaves the document out, or puts it in another work: published there,
    it would be a second copy beside the wrong one."""
    real = EuCellarCollector.described_documents

    async def without_dutch(collector: EuCellarCollector, works: Any) -> Any:
        found = await real(collector, works)
        dutch = [ref for ref in found if ref.expression_native_id == NL]
        elsewhere = [ref.model_copy(update={"native_id": "another"}) for ref in dutch if moved]
        return [ref for ref in found if ref not in dutch] + elsewhere

    monkeypatch.setattr(EuCellarCollector, "described_documents", without_dutch)

    outcome = await library.correct(EN, NL)

    assert (outcome.run.parsed, outcome.run.failed) == (1, 1)
    stats = await library.stats(outcome.run.run_id)
    assert stats["failures"] == {"not_rediscovered": 1}
    [named] = stats["failed_documents"]
    assert (named["expression_native_id"], named["native_id"]) == (NL, NOTICE)
    assert stats[CORRECTS]["not_described"] == 1
    assert await library.count(Work) == 2


# --- documents that are left as they are ------------------------------------------------ #


async def test_a_newer_published_copy_is_left_alone(library: Library) -> None:
    outcome = await library.correct(EN, NL)
    async with library.env.session_factory.begin() as session:  # a daily run in between
        await session.execute(
            update(Expression)
            .where(Expression.native_id == EN)
            .values(retrieved_at=Expression.retrieved_at + timedelta(seconds=1))
        )
    before = await library.texts(EN)

    released = await release_run(library.env.session_factory, outcome.run.run_id)

    assert (released.changes.stale, released.changes.corrections) == (1, 1)
    assert await library.texts(EN) == before


@pytest.mark.parametrize("changed_again", [True, False])
async def test_an_older_correction_is_not_released_after_a_newer_one(
    library: Library, monkeypatch: pytest.MonkeyPatch, changed_again: bool
) -> None:
    """The trial was read with a faulty reader. The newer correction changes the document, or
    finds nothing to change, and then the document does not show that it was read again."""
    if not changed_again:
        await library.correct_and_release(EN)
    right = library.today(EN)
    real = EuCellarCollector.parse

    def faulty(collector: EuCellarCollector, raw: RawSnapshot) -> NormalizedDocument:
        return misread(misread(real(collector, raw)))

    with monkeypatch.context() as patch:
        patch.setattr(EuCellarCollector, "parse", faulty)
        trial = await library.correct(EN)
    newer = await library.correct_and_release(EN)
    assert newer.publish.changes.corrections == int(changed_again)

    with pytest.raises(ReleaseRefusedError, match=f"run {newer.run.run_id}") as refused:
        await release_run(library.env.session_factory, trial.run.run_id)

    assert "newer correction" in str(refused.value)
    assert await library.texts(EN) == right


async def test_corrections_are_released_in_the_order_they_ran(library: Library) -> None:
    first, second = await library.correct(EN), await library.correct(NL)

    for outcome in (first, second):
        released = await release_run(library.env.session_factory, outcome.run.run_id)
        assert released.changes.corrections == 1


@pytest.mark.parametrize("same_source", [True, False])
async def test_only_a_correction_of_the_source_stops_an_older_one(
    library: Library, same_source: bool
) -> None:
    """Not another kind of run, and not a correction of another source."""
    outcome = await library.correct(EN)
    async with library.env.session_factory.begin() as session:
        other = Source(key="other", name="Another source", jurisdiction="EU")
        session.add(other)
        await session.flush()
        this = await session.get_one(Run, outcome.run.run_id)
        run = Run(kind=RunKind.BACKFILL, verdict=RunVerdict.PUBLISHABLE)
        run.source_id = this.source_id if same_source else other.id
        run.stats = {} if same_source else {CORRECTS: {}}
        session.add(run)

    released = await release_run(library.env.session_factory, outcome.run.run_id)

    assert released.changes.corrections == 1


async def test_a_held_run_that_is_no_correction_keeps_its_rules(library: Library) -> None:
    """It collected the document later than the published copy, so its text is the newer one,
    also when a correction of that copy is published before it is released."""
    held = await library.collect(day=DAY + timedelta(days=1), verdicts=Held())
    async with library.env.session_factory.begin() as session:
        await session.execute(
            update(Expression).values(retrieved_at=Expression.retrieved_at - timedelta(days=1))
        )
    await library.correct_and_release(EN)

    released = await release_run(library.env.session_factory, held)

    assert (released.changes.stale, released.changes.corrections) == (0, 1)


async def test_a_document_that_a_later_run_wrote_is_left_alone(library: Library) -> None:
    """A run that reuses stored files publishes them with the time they were fetched."""
    outcome = await library.correct(EN, NL)
    later = (await library.correct(XHTML)).run.run_id
    async with library.env.session_factory.begin() as session:
        await session.execute(
            update(Expression).where(Expression.native_id == EN).values(run_id=later)
        )
    before = await library.texts(EN)

    released = await release_run(library.env.session_factory, outcome.run.run_id)

    assert (released.changes.stale, released.changes.corrections) == (1, 1)
    assert await library.texts(EN) == before


async def test_a_document_todays_reader_refuses_stays_as_it_is(
    library: Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = EuCellarCollector.parse

    def refusing(collector: EuCellarCollector, raw: RawSnapshot) -> NormalizedDocument:
        if raw.ref.language == "nl":
            msg = "the names are on the wrong files"
            raise ParseError(msg)
        return real(collector, raw)

    monkeypatch.setattr(EuCellarCollector, "parse", refusing)
    before = await library.texts(NL)

    monkeypatch.setattr("lawc.runs.service.MAX_FAILED_DOCUMENTS", 1)

    outcome = await library.correct(EN, NL, verdicts=DefaultVerdictProvider())
    assert (outcome.run.parsed, outcome.run.failed) == (1, 1)
    stats = await library.stats(outcome.run.run_id)
    assert stats[CORRECTS]["unread"] == [NL]
    assert "1 of 2 documents could not be read" in outcome.publish.reason
    assert [d["expression_native_id"] for d in stats["failed_documents"]] == [NL]
    released = await release_run(library.env.session_factory, outcome.run.run_id)

    assert released.changes.corrections == 1
    assert await library.texts(NL) == before


async def test_a_raw_file_that_is_gone_is_a_named_failure(library: Library) -> None:
    async with library.env.session_factory() as session:
        sha256 = await session.scalar(
            select(Expression.raw_sha256).where(Expression.native_id == NL)
        )
    store = library.env.blobstore
    assert isinstance(store, InMemoryBlobStore)
    assert sha256 is not None
    kept = InMemoryBlobStore()
    async with library.env.session_factory() as session:
        for stored in await session.scalars(select(RawSnapshotRow.sha256)):
            if stored != sha256:
                await kept.put(await store.get(stored))
    library.env.blobstore = kept

    outcome = await library.correct(EN, NL)

    stats = await library.stats(outcome.run.run_id)
    assert stats["failures"] == {"snapshot_missing": 1}
    assert stats["failed_documents"][0]["expression_native_id"] == NL
    assert stats[CORRECTS]["missing"] == 1
    assert stats[CORRECTS]["unread"] == [NL]


async def test_a_metadata_answer_whose_file_is_gone_is_refused(library: Library) -> None:
    async with library.env.session_factory() as session:
        published = list(await session.scalars(select(Expression.raw_sha256)))
    store, kept = library.env.blobstore, InMemoryBlobStore()
    for sha256 in published:
        await kept.put(await store.get(sha256))
    library.env.blobstore = kept
    runs = await library.count(Run)

    with pytest.raises(ReparseRefusedError, match="metadata is not stored any more") as refused:
        await library.correct(EN)

    assert EN in str(refused.value)
    assert await library.count(Run) == runs


# --- refused before anything is written ------------------------------------------------- #


@pytest.mark.parametrize("whole_work", [True, False])
async def test_a_withdrawn_document_is_refused(library: Library, whole_work: bool) -> None:
    async with library.env.session_factory.begin() as session:
        found = await session.scalar(select(Expression).where(Expression.native_id == NL))
        assert found is not None
        target = {"work_id": found.work_id} if whole_work else {"expression_id": found.id}
        session.add(Tombstone(reason=TombstoneReason.TAKEDOWN, **target))
    runs = await library.count(Run)

    with pytest.raises(ReparseRefusedError, match="withdrawn") as refused:
        await library.correct(NL, XHTML)

    assert NL in str(refused.value)
    assert XHTML not in str(refused.value)
    assert await library.count(Run) == runs


async def test_unknown_documents_are_refused_and_named(
    library: Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(correct, "MAX_LISTED", 2)
    monkeypatch.setattr(correct, "ID_BATCH", 2)
    unknown = [f"00000000-0000-4000-8000-00000000000{n}.en" for n in range(3)]
    runs = await library.count(Run)

    with pytest.raises(ReparseRefusedError, match="3 are not published") as refused:
        await library.correct(EN, *unknown)

    assert unknown[0] in str(refused.value)
    assert unknown[2] not in str(refused.value)
    assert "and 1 more" in str(refused.value)
    assert EN not in str(refused.value)
    assert await library.count(Run) == runs


async def test_an_id_under_two_works_is_refused(library: Library) -> None:
    async with library.env.session_factory.begin() as session:
        found = await session.scalar(select(Expression).where(Expression.native_id == NL))
        work = await session.scalar(select(Work).where(Work.native_id == DECISION))
        assert found is not None
        assert work is not None
        copied = {
            column.key: getattr(found, column.key)
            for column in found.__mapper__.column_attrs
            if column.key not in {"id", "work_id"}
        }
        session.add(Expression(**copied, work_id=work.id))
    runs = await library.count(Run)

    with pytest.raises(ReparseRefusedError, match="under more than one work") as refused:
        await library.correct(EN, NL)

    assert NL in str(refused.value)
    assert EN not in str(refused.value)
    assert await library.count(Run) == runs


@pytest.mark.parametrize(
    ("moved", "words"), [(Work, "not published by eu_cellar"), (FetchState, "no stored metadata")]
)
async def test_another_sources_rows_are_not_used(library: Library, moved: Any, words: str) -> None:
    async with library.env.session_factory.begin() as session:
        other = Source(key="other", name="Another source", jurisdiction="EU")
        session.add(other)
        await session.flush()
        await session.execute(update(moved).values(source_id=other.id))

    with pytest.raises(ReparseRefusedError, match=words):
        await library.correct(EN)


async def test_a_list_longer_than_a_batch_is_read_whole(
    library: Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(correct, "ID_BATCH", 2)

    outcome = await library.correct(EN, NL, XHTML)

    assert outcome.run.parsed == 3


async def test_an_empty_list_is_refused(library: Library) -> None:
    with pytest.raises(ReparseRefusedError, match="names no document"):
        await library.correct()


async def test_a_source_that_cannot_rebuild_its_references_is_refused(
    library: Library,
) -> None:
    toy = load_source_package(Path(__file__).resolve().parents[1] / "toy_source")
    with pytest.raises(ReparseRefusedError, match="toy_source cannot"):
        await correct_expressions(library.env, toy, [EN])


# --- the stored answers ------------------------------------------------------------------ #


def test_only_a_metadata_answer_names_its_works(eu_cellar: RegisteredSource) -> None:
    collector = eu_cellar.create()
    assert isinstance(collector, EuCellarCollector)
    endpoint = eu_cellar.config.endpoint("sparql")
    works = sorted([NOTICE, DECISION])

    def asked(query: str, base: str = endpoint) -> list[str]:
        return list(collector.described_works(f"{base}?{urlencode({'query': query})}"))

    query = metadata_query(works, limit=METADATA_ROW_CAP)
    assert asked(query) == works
    assert asked(query, "https://example.test/sparql") == []
    assert asked(query.replace("DISTINCT", "")) == []  # another form of the question
    assert asked(metadata_query(works[::-1], limit=METADATA_ROW_CAP)) == []  # not asked again so
    assert asked(standing_query(works)) == []
    assert asked(modified_query(datetime(2026, 12, 11, tzinfo=UTC), None)) == []
    assert list(collector.described_works(endpoint)) == []
    assert list(collector.described_works(f"{endpoint}?format=json")) == []


def test_a_batch_larger_than_one_question_is_not_used(
    eu_cellar: RegisteredSource, monkeypatch: pytest.MonkeyPatch
) -> None:
    collector = eu_cellar.create()
    assert isinstance(collector, EuCellarCollector)
    works = sorted([NOTICE, DECISION])
    query = metadata_query(works, limit=METADATA_ROW_CAP)
    url = f"{eu_cellar.config.endpoint('sparql')}?{urlencode({'query': query})}"
    monkeypatch.setattr("lawc.collectors.eu_cellar.collector.METADATA_BATCH", 1)

    assert list(collector.described_works(url)) == []


# --- the command -------------------------------------------------------------------------- #


async def _command(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str, str]:
    capsys.readouterr()
    code = await cli.main_async(["reparse", "eu_cellar", *args])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


async def test_the_command_reads_the_list_from_a_file(
    library: Library, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    library.env.transport, library.env.clock = NoNetwork(), None
    names = tmp_path / "documents.txt"
    names.write_text(f"\ufeff{EN}\n\n  {XHTML}  \n{EN}\n", encoding="utf-8")

    code, out, err = await _command(capsys, "--expressions", str(names))

    assert code == cli.EXIT_OK
    summary = json.loads(out)
    assert summary[CORRECTS]["documents"] == 2
    assert summary["verdict"] == "held"
    assert f"lawc release {summary['run_id']}" in err


async def test_the_command_reads_the_list_from_standard_input(
    library: Library, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    library.env.transport, library.env.clock = NoNetwork(), None
    monkeypatch.setattr("sys.stdin", io.StringIO(f"{NL}\n"))

    code, out, _ = await _command(capsys, "--expressions", "-")

    assert code == cli.EXIT_OK
    assert json.loads(out)[CORRECTS]["documents"] == 1


@pytest.mark.parametrize(
    ("content", "extra", "words"),
    [
        (None, [], "cannot read"),
        (b"\xff\xfe\x00", [], "cannot read"),
        (b"\n", [], "names no document"),
        (b"x.en\n", [], "not published"),
        (b"x.en\n", ["--all"], "--all goes with --run"),
    ],
)
async def test_the_command_refuses_a_bad_list(
    library: Library,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    content: bytes | None,
    extra: list[str],
    words: str,
) -> None:
    names = tmp_path / "documents.txt"
    if content is not None:
        names.write_bytes(content)
    runs = await library.count(Run)

    code, out, err = await _command(capsys, "--expressions", str(names), *extra)

    assert (code, out) == (cli.EXIT_USAGE, "")
    assert words in err
    assert await library.count(Run) == runs


@pytest.mark.parametrize("args", [[], ["--run", "1", "--expressions", "list.txt"]])
async def test_the_command_takes_a_run_or_a_list(
    args: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as stopped:
        await cli.main_async(["reparse", "eu_cellar", *args])

    assert stopped.value.code == cli.EXIT_USAGE
    assert "--expressions" in capsys.readouterr().err
