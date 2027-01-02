"""Fixtures for pipeline tests: W3's Postgres fixtures, W5's toy source, and a harness that
stages and publishes runs.

Postgres follows the stack convention (plan §10): the fixtures come from
`tests/runs/conftest.py` (which takes W3's from `tests/db/conftest.py`), loaded by path
and re-exported, so every test gets a private migrated `lawc_test_*` database
(`fresh_database_url`, `run_env`), skipped when Postgres is down and failing instead
under `LAWC_REQUIRE_STACK=1`. Nothing is shared between tests, so they run under
pytest-xdist in any order. No test touches the network: the toy API is a MockTransport.

`PipelineHarness` stages documents and withdrawals for a run it inserts itself, so a
test controls every field (retrieval time, version id, articles) without going through
`run_source`. Hypothesis keeps no example database on disk (`database=None`).
"""

import importlib.util
import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from hypothesis import settings as hypothesis_settings
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from lawc.blobstore.keys import blob_key
from lawc.collectors.base import (
    DocRef,
    DocRefKind,
    NormalizedDocument,
    NormalizedProvision,
    RawSnapshot,
)
from lawc.collectors.registry import RegisteredSource
from lawc.db.models import ChangeEvent, ChangeKind, Run, RunKind, RunStatus, RunVerdict, Work
from lawc.db.models import RawSnapshot as RawSnapshotRow
from lawc.pipeline import PublishOutcome, StagingSink, Verdict, VerdictProvider, publish_run
from lawc.pipeline.verdicts import RunReview
from lawc.runs.service import RunEnvironment, ensure_source

hypothesis_settings.register_profile("lawc", database=None, deadline=None)
hypothesis_settings.load_profile("lawc")

TESTS = Path(__file__).resolve().parents[1]
TOY_HOST = "toy.example.test"
NOW = datetime(2026, 12, 14, 9, 0, tzinfo=UTC)
LATER = NOW + timedelta(days=1)
# When the harness stages items, unless a test says otherwise: after every retrieval time
# the tests use, so a staged withdrawal is never older than the documents before it.
STAGED = NOW + timedelta(days=7)
Article = tuple[str, str | None, str] | tuple[str, str | None, str, dict[str, Any]]
ToyBody = Callable[..., bytes]
DEFAULT_VERSION = "<native_id>@1"


def _load_runs_conftest() -> ModuleType:
    path = TESTS / "runs" / "conftest.py"
    spec = importlib.util.spec_from_file_location("lawc_tests_pipeline_run_fixtures", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_runs = _load_runs_conftest()
postgres_available = _runs.postgres_available
template_database = _runs.template_database
fresh_database_url = _runs.fresh_database_url
toy = _runs.toy
toy_api = _runs.toy_api
blobstore = _runs.blobstore
run_env = _runs.run_env


def make_toy_body(
    native_id: str,
    *,
    version: str | None = DEFAULT_VERSION,
    articles: Sequence[Article] = (("1", None, "Deze wet geldt voor iedereen."),),
    valid_from: str = "2026-01-01",
    language: str = "nl",
    **fields: Any,
) -> bytes:
    """A toy-1 document: one article per (number, heading, text), path `art<number>`. A fourth
    item holds what the source says beside the text: `kind`, `extent`, `state`.

    `version` is the expression's native id (default `<native_id>@1`; None for none).

    Extra keyword arguments become fields of the document (`title`, `valid_to`,
    `aliases`, `state`); fields the toy parser ignores (`modified`) change only the bytes.
    With `first_seen=True` the version starts on the day of retrieval.
    """
    body: dict[str, Any] = {
        "schema": "toy-1",
        "id": native_id,
        "version": f"{native_id}@1" if version == DEFAULT_VERSION else version,
        "language": language,
        "title": f"Wet {native_id}",
        "valid_from": valid_from,
        "articles": [
            {"number": number, "heading": heading, "text": text, **(more[0] if more else {})}
            for number, heading, text, *more in articles
        ],
    }
    body.update(fields)
    return json.dumps(body).encode()


@dataclass(frozen=True)
class EventRow:
    """A `change_event` row as plain values, so two reads compare equal."""

    id: int
    kind: ChangeKind
    work_id: int
    expression_id: int | None
    previous_expression_id: int | None
    provision_id: int | None
    provision_version_id: int | None
    previous_provision_version_id: int | None
    run_id: int | None
    details: dict[str, Any]

    @classmethod
    def of(cls, event: ChangeEvent) -> "EventRow":
        return cls(
            id=event.id,
            kind=ChangeKind(event.kind),
            work_id=event.work_id,
            expression_id=event.expression_id,
            previous_expression_id=event.previous_expression_id,
            provision_id=event.provision_id,
            provision_version_id=event.provision_version_id,
            previous_provision_version_id=event.previous_provision_version_id,
            run_id=event.run_id,
            details=dict(event.details),
        )


class FixedVerdict:
    """A verdict provider that always gives one verdict (W10 stands in, in tests)."""

    def __init__(self, verdict: RunVerdict, reason: str = "fixed by the test") -> None:
        self.verdict = verdict
        self.reason = reason
        self.reviews: list[RunReview] = []

    async def judge(self, review: RunReview) -> Verdict:
        self.reviews.append(review)
        return Verdict(self.verdict, self.reason)


@dataclass
class PipelineHarness:
    """Stages items for runs it creates, and publishes them."""

    env: RunEnvironment
    source: RegisteredSource
    now: datetime = NOW  # the default retrieval time of `document`
    later: datetime = LATER
    # Staging reads the version before again (`test_read_again.py`), and what can go wrong.
    reads_again: bool = False
    cannot_read: Exception | None = None
    reads: Sequence[NormalizedProvision] | None = None
    sinks: list[StagingSink] = field(default_factory=list)

    async def source_id(self) -> int:
        return await ensure_source(self.env, self.source)

    def document(
        self,
        native_id: str,
        *,
        retrieved_at: datetime = NOW,
        **body: Any,
    ) -> tuple[RawSnapshot, NormalizedDocument]:
        """A raw snapshot of `make_toy_body(native_id, **body)` and the toy parser's document."""
        data = make_toy_body(native_id, **body)
        version = json.loads(data)["version"]
        ref = DocRef(
            native_id=native_id,
            url=f"https://{TOY_HOST}/docs/{native_id}.json",
            expression_native_id=version,
        )
        raw = RawSnapshot.from_bytes(
            ref,
            data,
            source_url=f"https://{TOY_HOST}/docs/{native_id}.json",
            retrieved_at=retrieved_at,
            media_type="application/json",
        )
        return raw, self.source.create().parse(raw)

    @staticmethod
    def withdrawal(
        native_id: str,
        *,
        expression_native_id: str | None = None,
        language: str | None = None,
        note: str | None = "Verwijderd",
    ) -> DocRef:
        return DocRef(
            native_id=native_id,
            kind=DocRefKind.WITHDRAWN,
            expression_native_id=expression_native_id,
            language=language,
            note=note,
        )

    async def run(
        self,
        *items: tuple[RawSnapshot, NormalizedDocument] | DocRef,
        status: RunStatus = RunStatus.SUCCEEDED,
        kind: RunKind = RunKind.MANUAL,
        staged_at: datetime = STAGED,
    ) -> int:
        """Insert a finished run and stage `items` for it, in order; return its id.

        `staged_at` is the staging time recorded on every item (`staged_item.created_at`).
        """
        source_id = await self.source_id()
        async with self.env.session_factory.begin() as session:
            run = Run(
                source_id=source_id,
                kind=kind,
                status=status,
                finished_at=None if status is RunStatus.RUNNING else func.now(),
                stats={"route": "changes"},
            )
            session.add(run)
            await session.flush()
            run_id = run.id
        sink = StagingSink(
            self.env.session_factory,
            now=lambda: staged_at,
            blobstore=self.env.blobstore if self.reads_again else None,
            reader=self if self.reads_again else None,
        )
        self.sinks.append(sink)
        for item in items:
            if isinstance(item, DocRef):
                await sink.withdrawal(run_id, item)
                continue
            raw, document = item
            await self.store_raw(raw)
            await sink.document(run_id, raw, document)
        return run_id

    def stored_provisions(self, body: bytes) -> Sequence[NormalizedProvision]:
        """What today's reader makes of a stored toy file."""
        if self.cannot_read is not None:
            raise self.cannot_read
        if self.reads is not None:
            return self.reads
        version = json.loads(body)["version"]
        ref = DocRef(native_id="A", url=f"https://{TOY_HOST}/A", expression_native_id=version)
        raw = RawSnapshot.from_bytes(ref, body, source_url=ref.url or "", retrieved_at=NOW)
        return self.source.create().parse(raw).provisions

    async def store_raw(self, raw: RawSnapshot) -> None:
        if self.reads_again:
            await self.env.blobstore.put(raw.body)
        async with self.env.session_factory.begin() as session:
            await session.execute(
                pg_insert(RawSnapshotRow)
                .values(
                    sha256=raw.sha256,
                    blob_key=blob_key(raw.sha256),
                    size_bytes=len(raw.body),
                    media_type=raw.media_type,
                )
                .on_conflict_do_nothing()
            )

    async def publish(self, run_id: int, provider: VerdictProvider | None = None) -> PublishOutcome:
        return await publish_run(
            self.env.session_factory,
            run_id,
            config=self.source.config,
            provider=provider or FixedVerdict(RunVerdict.PUBLISHABLE),
        )

    async def publish_items(
        self,
        *items: tuple[RawSnapshot, NormalizedDocument] | DocRef,
        provider: VerdictProvider | None = None,
        staged_at: datetime = STAGED,
    ) -> PublishOutcome:
        return await self.publish(await self.run(*items, staged_at=staged_at), provider)

    async def events(self, after: int = 0) -> list[EventRow]:
        """The change feed after the cursor `after`, in order."""
        async with self.env.session_factory() as session:
            result = await session.scalars(
                select(ChangeEvent).where(ChangeEvent.id > after).order_by(ChangeEvent.id)
            )
            return [EventRow.of(event) for event in result.all()]

    async def count(self, model: Any) -> int:
        async with self.env.session_factory() as session:
            return int(await session.scalar(select(func.count()).select_from(model)) or 0)

    async def work(self, native_id: str) -> Work:
        async with self.env.session_factory() as session:
            work = await session.scalar(select(Work).where(Work.native_id == native_id))
        assert work is not None, native_id
        return work

    async def the_run(self, run_id: int) -> Run:
        async with self.env.session_factory() as session:
            run = await session.get(Run, run_id)
        assert run is not None
        return run


@pytest.fixture
def harness(run_env: RunEnvironment, toy: RegisteredSource) -> PipelineHarness:
    return PipelineHarness(env=run_env, source=toy)


@pytest.fixture(name="toy_body")
def toy_body_fixture() -> ToyBody:
    """`make_toy_body`, for tests that feed the toy API."""
    return make_toy_body


@pytest.fixture(name="fixed_verdict")
def fixed_verdict_fixture() -> type[FixedVerdict]:
    """The `FixedVerdict` class: a provider that always gives one verdict."""
    return FixedVerdict
