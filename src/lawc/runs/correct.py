"""`lawc reparse <source> --expressions FILE`: read published documents again (W59).

A parser fix changes nothing that is already published: a run reads a document again only
when the source changes it. A correction reads the named documents again with today's parser,
from the raw files they were published from, as a new `backfill` run through `run_pipeline`.
So it is staged and judged as any run, and it is always held (`CORRECTS` in its stats): a
person releases it (`lawc release`), and only then does the text change, all in one transaction.

- **No request leaves.** The run has the re-parse's transport (`StoredResponses`), which has no
  network code. It writes no `fetch_state`, no raw file and no raw file row.
- **Only the text changes.** A correction takes the provisions from the parser, with their kind,
  extent, date and state, and the list of those that a later act deleted (`DELETED_KEY`). Every
  other field of the document and its work comes from the published rows, and it adds no alias.
  Where the parser reads another field differently, the published value is kept, and the
  difference is counted and named (`kept`).
- **The amendments that are not in the text yet** come from the parser too, if this is the newest
  file of the law or the one that the stored list is from (`lawc.pipeline.effects`).
- **The source's metadata** of the work is needed to parse at all. Its answers are stored, one
  for each question: a document is read with the newest answer about its work that was stored
  before the run that published it had finished. It need not be the one it was published with
  (a later run can have replaced that), which is why no field is taken from it.
- **A version that publishing named.** The text of a `first_seen` source that came back is
  published as `X~2`. The source knows it as `X`, and so do its collector and its answers
  (`_Published.source_id`). Its dates are ours as well: they are kept, and are no difference.
- **A newer text is never overwritten.** Publish leaves a document alone when the published
  copy was retrieved after this one, or was written by a later run (`stale`). And an older
  correction cannot be released after a newer one is published.
- **Checked before anything is written** (`ReparseRefusedError`, which names the documents):
  each one is published in one work, not withdrawn, and has a stored answer of its time.
- **A document that cannot be read** is a counted and named failure, and its published text
  stays: the parser refuses it, its raw file is gone (`snapshot_missing`), or its metadata no
  longer puts it in scope, or puts it in another work (`not_rediscovered`). `unread` names
  them.
"""

import logging
from collections import Counter, defaultdict
from collections.abc import AsyncIterator, Iterable, Iterator, Sequence
from dataclasses import dataclass, field, fields, replace
from datetime import UTC, date, datetime
from typing import Any

from prometheus_client import CollectorRegistry
from sqlalchemy import func, select
from sqlalchemy.orm import aliased

from lawc.blobstore import BlobNotFoundError
from lawc.collectors.base import (
    AGAIN,
    DELETED_KEY,
    INTEGRITY_KEY,
    BaseCollector,
    CollectorError,
    DescribesFromStorage,
    DocRef,
    NoFetchState,
    NormalizedDocument,
    NormalizedExpression,
    RawSnapshot,
    Route,
    SourceHttp,
)
from lawc.collectors.registry import RegisteredSource
from lawc.db.models import Expression, FetchState, Run, RunKind, Source, Work
from lawc.db.models import RawSnapshot as RawSnapshotRow
from lawc.db.repository import expression_is_visible
from lawc.fetch.metrics import FetchMetrics
from lawc.pipeline.first_seen import OURS
from lawc.pipeline.service import run_pipeline
from lawc.pipeline.verdicts import CORRECTS, VerdictProvider
from lawc.runs.reparse import (
    MAX_LISTED,
    NOT_REDISCOVERED,
    SNAPSHOT_MISSING,
    ReadOnlyBlobStore,
    ReparseOutcome,
    ReparseRefusedError,
    StoredResponses,
    VirtualClock,
)
from lawc.runs.service import DocumentUnavailableError, RunEnvironment

log = logging.getLogger("lawc.runs.correct")

ID_BATCH = 1000
"""How many document ids one query names."""
MAX_NAMED = 10_000
"""How many documents each list in the run's stats names; the counts are always whole."""
_FROM_THE_FILE = frozenset({"raw_sha256", "source_url", "retrieved_at"})
"""Fields that `CorrectedDocuments.fetch` already takes from the published row."""
_NO_COLUMN = frozenset({"first_seen"})
"""What the reader says to publishing and nobody stores: it comes from the new reading."""
_COLUMNS = {
    name: "source_metadata" if name == "metadata" else name
    for name in NormalizedExpression.model_fields
    if name not in _FROM_THE_FILE | _NO_COLUMN
}
"""The published column of every other field of a document."""


@dataclass(frozen=True, slots=True)
class _Published:
    """A published document: the raw file it was read from, and where and when that came from."""

    id: int
    native_id: str
    source_id: str
    """The source's own id of the text: `X` for a text that came back as `X~2`."""
    work: str
    """The work's id in the database's `work.native_id`."""
    sha256: str
    blob_key: str
    media_type: str | None
    source_url: str
    retrieved_at: datetime
    known_by: datetime
    """When its run had finished: the source's answers it was read with are older."""


@dataclass(frozen=True, slots=True)
class _Fields:
    """The published fields of a document and its work, by their names in the document."""

    expression: dict[str, Any]
    work: dict[str, Any]
    sets_work: bool
    """Whether a run that read this document would set its work's fields: no document of the
    work was retrieved later."""


@dataclass(frozen=True, slots=True)
class _Answer:
    """A stored answer of the source that describes works."""

    stored_at: datetime
    url: str
    sha256: str
    works: tuple[str, ...]


@dataclass
class CorrectionPlan:
    """The documents to read again, each under the stored answer it is read with."""

    env: RunEnvironment
    documents: dict[str, _Published]
    answers: list[tuple[_Answer, list[str]]]
    missing: int = 0
    not_described: set[str] = field(default_factory=set)
    read: set[str] = field(default_factory=set)
    kept: dict[str, list[str]] = field(default_factory=dict)
    """The fields other than the text that the parser read differently, by document."""

    def _counts(self) -> dict[str, Any]:
        return {
            "documents": len(self.documents),
            "answers": len(self.answers),
            "missing": self.missing,
            "not_described": len(self.not_described),
            "kept_documents": len(self.kept),
            "kept": dict(sorted(Counter(n for names in self.kept.values() for n in names).items())),
        }

    def _unread(self) -> list[str]:
        return [name for name in self.documents if name not in self.read]

    def stats(self) -> dict[str, Any]:
        """What the run records: that it is a correction, and that it collected no window."""
        named = {
            "unread": self._unread()[:MAX_NAMED],
            "kept_in": dict(list(self.kept.items())[:MAX_NAMED]),
        }
        return {"window": None, CORRECTS: {**self._counts(), **named}}

    def summary(self) -> dict[str, Any]:
        """The same for the command's output, with counts in place of the names."""
        return {"window": None, CORRECTS: {**self._counts(), "unread": len(self._unread())}}


class CorrectedDocuments(BaseCollector):
    """The source's collector, reading the plan's documents from storage. Its parse is the
    real one, of which only the provisions are used."""

    def __init__(self, inner: BaseCollector, plan: CorrectionPlan) -> None:
        super().__init__(inner.config, inner.http)
        self.inner = inner
        self.stored = _describes(inner)
        self.plan = plan
        self._published: dict[str, _Fields] = {}  # of the documents fetched and not parsed yet

    def routes(self) -> Sequence[Route]:
        return self.inner.routes()

    def discover(self, since: datetime, *, route: str | None = None) -> AsyncIterator[DocRef]:
        msg = "a correction reads named documents; it discovers nothing"
        raise CollectorError(msg)

    async def backfill(
        self, start: date, end: date, *, route: str | None = None
    ) -> AsyncIterator[DocRef]:
        """The plan's documents, one stored answer at a time. The window is not used."""
        for answer, names in self.plan.answers:
            described = {
                ref.expression_native_id: ref
                for ref in await self.stored.described_documents(answer.works)
            }
            for name in names:
                published = self.plan.documents[name]
                ref = described.get(published.source_id)
                if ref is None or ref.native_id != published.work:
                    ref = self._not_described(name)
                yield ref.model_copy(update={"expression_native_id": name})

    def _not_described(self, name: str) -> DocRef:
        self.plan.not_described.add(name)
        published = self.plan.documents[name]
        return DocRef(native_id=published.work, url=published.source_url, expression_native_id=name)

    async def fetch(self, ref: DocRef) -> RawSnapshot:
        name = ref.expression_native_id or ""
        published = self.plan.documents[name]
        if name in self.plan.not_described:
            reason = "today its stored metadata gives no such document of its work"
            raise DocumentUnavailableError(NOT_REDISCOVERED, reason)
        try:
            body = await self.plan.env.blobstore.get(published.sha256)
        except BlobNotFoundError:
            self.plan.missing += 1
            reason = f"its raw file {published.sha256} is not stored"
            raise DocumentUnavailableError(SNAPSHOT_MISSING, reason) from None
        self._published[name] = await _fields_of(self.plan.env, published)
        known = ref.model_copy(update={"expression_native_id": published.source_id})
        stored = self.stored.stored_snapshot_ref(known, body)
        return RawSnapshot.from_bytes(
            stored.model_copy(update={"expression_native_id": name}),
            body,
            source_url=published.source_url,
            retrieved_at=published.retrieved_at,
            media_type=published.media_type,
            blob_key=published.blob_key,
        )

    def parse(self, raw: RawSnapshot) -> NormalizedDocument:
        name = raw.ref.expression_native_id or ""
        published = self._published.pop(name)
        document = self.inner.parse(self._of_the_source(raw))
        if different := _differences(document, published):
            self.plan.kept[name] = different
        self.plan.read.add(name)
        # The dates are published ones, so publishing has to find this very version.
        expression = {**published.expression, "first_seen": False}
        if DELETED_KEY in document.expression.metadata:  # what is gone belongs to the text
            deleted = document.expression.metadata[DELETED_KEY]
            expression["metadata"] = {**expression["metadata"], DELETED_KEY: deleted}
        return document.model_copy(
            update={
                "work": document.work.model_copy(update={**published.work, "aliases": ()}),
                "expression": document.expression.model_copy(update=expression),
            }
        )

    def declared_schema_version(self, raw: RawSnapshot) -> str | None:
        return self.inner.declared_schema_version(self._of_the_source(raw))

    def _of_the_source(self, raw: RawSnapshot) -> RawSnapshot:
        """The file under the id that the source gave it."""
        name = self.plan.documents[raw.ref.expression_native_id or ""].source_id
        return replace(raw, ref=raw.ref.model_copy(update={"expression_native_id": name}))


@dataclass(frozen=True, slots=True)
class _CorrectionSource(RegisteredSource):
    plan: CorrectionPlan = field(compare=False)

    def create(self, http: SourceHttp | None = None) -> BaseCollector:
        return CorrectedDocuments(RegisteredSource.create(self, http), self.plan)


def _describes(collector: BaseCollector) -> DescribesFromStorage:
    if not isinstance(collector, DescribesFromStorage):
        msg = (
            f"{collector.config.key} cannot read published documents again: its collector "
            "does not make references from stored answers"
        )
        raise ReparseRefusedError(msg)
    return collector


# --- the plan --------------------------------------------------------------------------- #


def _named(names: Iterable[str]) -> str:
    """The first names, and how many more."""
    ordered = sorted(names)
    more = len(ordered) - MAX_LISTED
    return ", ".join(ordered[:MAX_LISTED]) + (f" and {more} more" if more > 0 else "")


def _differences(document: NormalizedDocument, published: _Fields) -> list[str]:
    """The fields other than the text that a run reading this document would change."""

    def same(name: str, new: Any, old: Any) -> bool:
        if name == "metadata":  # the run adds the integrity of a download
            apart = {INTEGRITY_KEY: None, DELETED_KEY: None}  # and the text's own list is taken
            return {**new, **apart} == {**old, **apart}
        return bool(new == old)

    ours = OURS if document.expression.first_seen else ()
    found = [
        name
        for name, old in published.expression.items()
        if name not in ours and not same(name, getattr(document.expression, name), old)
    ]
    if published.sets_work:
        found += [
            f"work.{name}"
            for name, old in published.work.items()
            if not same(name, getattr(document.work, name), old)
        ]
    return sorted(found)


async def _fields_of(env: RunEnvironment, document: _Published) -> _Fields:
    async with env.session_factory() as session:
        expression = await session.get_one(Expression, document.id)
        work = await session.get_one(Work, expression.work_id)
        latest = await session.scalar(
            select(func.max(Expression.retrieved_at)).where(Expression.work_id == work.id)
        )
        values = {name: getattr(expression, column) for name, column in _COLUMNS.items()}
        if values["extent"] is not None:  # a list in the database, and a tuple in a document
            values["extent"] = tuple(values["extent"])
        return _Fields(
            expression=values,
            work={
                "jurisdiction": work.jurisdiction,
                "type": work.type,
                "metadata": work.source_metadata,
            },
            sets_work=latest is None or document.retrieved_at >= latest,
        )


def _batches(names: Sequence[str]) -> Iterator[Sequence[str]]:
    for start in range(0, len(names), ID_BATCH):
        yield names[start : start + ID_BATCH]


async def _published(
    env: RunEnvironment, key: str, names: Sequence[str]
) -> tuple[dict[str, _Published], set[str], set[str]]:
    """The named documents of the source, which of them are withdrawn, and which are in more
    than one work."""
    found: dict[str, _Published] = {}
    withdrawn: set[str] = set()
    twice: set[str] = set()
    # `X~2` is ours when the same work has an `X`. Else the source itself gave that id.
    first = aliased(Expression)
    source_id = (
        select(first.native_id)
        .where(
            first.work_id == Expression.work_id,
            first.language == Expression.language,
            first.native_id == func.regexp_replace(Expression.native_id, f"{AGAIN}[0-9]+$", ""),
        )
        .limit(1)
        .scalar_subquery()
    )
    async with env.session_factory() as session:
        for batch in _batches(names):
            rows = await session.execute(
                select(
                    Expression.id,
                    Expression.native_id.label("name"),
                    func.coalesce(source_id, Expression.native_id).label("source_id"),
                    Work.native_id.label("work"),
                    Expression.raw_sha256,
                    RawSnapshotRow.blob_key,
                    RawSnapshotRow.media_type,
                    Expression.source_url,
                    Expression.retrieved_at,
                    func.coalesce(Run.finished_at, Expression.retrieved_at).label("known_by"),
                    expression_is_visible(Expression.id, Work.id).label("visible"),
                )
                .join(Work, Work.id == Expression.work_id)
                .join(Source, Source.id == Work.source_id)
                .join(RawSnapshotRow, RawSnapshotRow.sha256 == Expression.raw_sha256)
                .outerjoin(Run, Run.id == Expression.run_id)
                .where(Source.key == key, Expression.native_id.in_(batch))
            )
            for row in rows:
                document = _Published(
                    id=row.id,
                    native_id=row.name,
                    source_id=row.source_id,
                    work=row.work,
                    sha256=row.raw_sha256,
                    blob_key=row.blob_key,
                    media_type=row.media_type,
                    source_url=row.source_url,
                    retrieved_at=row.retrieved_at,
                    known_by=row.known_by,
                )
                if document.native_id in found:
                    twice.add(document.native_id)
                found[document.native_id] = document
                if not row.visible:
                    withdrawn.add(document.native_id)
    return found, withdrawn, twice


async def _stored_answers(
    env: RunEnvironment, key: str, collector: DescribesFromStorage, works: set[str]
) -> dict[str, list[_Answer]]:
    """The stored answers about each of `works`. An answer's time is when its body was first
    stored: a later request that got the same body says nothing new."""
    answers: dict[str, list[_Answer]] = defaultdict(list)
    async with env.session_factory() as session:
        rows = await session.stream(
            select(FetchState.url, RawSnapshotRow.created_at, RawSnapshotRow.sha256)
            .join(RawSnapshotRow, RawSnapshotRow.sha256 == FetchState.raw_sha256)
            .join(Source, Source.id == FetchState.source_id)
            .where(Source.key == key)
        )
        async for url, stored_at, sha256 in rows:
            described = tuple(collector.described_works(url))
            answer = _Answer(stored_at, url, sha256, described)
            for work in works.intersection(described):
                answers[work].append(answer)
    return answers


async def plan_correction(
    env: RunEnvironment, source: RegisteredSource, names: Sequence[str]
) -> CorrectionPlan:
    """The plan for the named documents, or ReparseRefusedError. Reads only."""
    collector = _describes(source.create())
    names = list(dict.fromkeys(names))
    if not names:
        msg = "the list names no document"
        raise ReparseRefusedError(msg)
    documents, withdrawn, twice = await _published(env, source.key, names)
    if unknown := set(names) - set(documents):
        msg = (
            f"of the {len(names)} documents named, {len(unknown)} are not published by "
            f"{source.key}: {_named(unknown)}. A document's id is its `expression.native_id`"
        )
        raise ReparseRefusedError(msg)
    if withdrawn:
        msg = f"{len(withdrawn)} of the documents named are withdrawn: {_named(withdrawn)}"
        raise ReparseRefusedError(msg)
    if twice:
        msg = (
            f"{len(twice)} of the documents named are published under more than one work: "
            f"{_named(twice)}. A correction cannot tell which one is meant"
        )
        raise ReparseRefusedError(msg)

    works = {name: collector.work_of(documents[name].source_id) for name in names}
    stored = await _stored_answers(env, source.key, collector, set(works.values()))
    chosen: dict[_Answer, list[str]] = defaultdict(list)
    without: list[str] = []
    for name in names:
        known_by = documents[name].known_by
        of_its_time = [a for a in stored.get(works[name], []) if a.stored_at <= known_by]
        if of_its_time:
            chosen[max(of_its_time, key=lambda answer: (answer.stored_at, answer.url))].append(name)
        else:
            without.append(name)
    if without:
        msg = (
            f"{len(without)} of the documents named have no stored metadata from before their "
            f"run finished: {_named(without)}. Collect them again instead"
        )
        raise ReparseRefusedError(msg)
    gone = [answer for answer in chosen if await env.blobstore.head(answer.sha256) is None]
    if gone:
        lost = [name for answer in gone for name in chosen[answer]]
        msg = (
            f"the metadata is not stored any more for {len(lost)} of the documents named: "
            f"{_named(lost)}. Collect them again instead"
        )
        raise ReparseRefusedError(msg)
    answers = sorted(chosen.items(), key=lambda item: (item[0].stored_at, item[0].url))
    return CorrectionPlan(env=env, documents=documents, answers=answers)


# --- the command ------------------------------------------------------------------------ #


async def correct_expressions(
    env: RunEnvironment,
    source: RegisteredSource,
    names: Sequence[str],
    *,
    verdicts: VerdictProvider | None = None,
) -> ReparseOutcome:
    """Read the published documents `names` again from storage, as a new run of `source`.

    Raises ReparseRefusedError before anything is written when a document cannot be read
    again, and what `run_pipeline` raises (SourceBusyError while another run of the source
    holds its lock). `verdicts` is `run_pipeline`'s (default: the health rules); a run they
    pass is held.
    """
    plan = await plan_correction(env, source, names)
    source_id = await _source_id(env, source.key)
    now = datetime.now(UTC)
    replay = replace(
        env,
        blobstore=ReadOnlyBlobStore(env.blobstore),
        transport=StoredResponses(env.session_factory, source_id, env.blobstore, now),
        clock=VirtualClock(),  # no source to pace for
        sends_nothing=True,
        fetch_state_store=NoFetchState(),
        fetch_metrics=FetchMetrics(CollectorRegistry()),  # never on /metrics
        extra_stats=plan.stats,
    )
    wrapped = _CorrectionSource(
        **{item.name: getattr(source, item.name) for item in fields(source)}, plan=plan
    )
    log.info(
        "reading %d published documents of %s again from storage",
        len(plan.documents),
        source.key,
        extra={"source": source.key, "answers": len(plan.answers)},
    )
    outcome = await run_pipeline(
        replay,
        wrapped,
        kind=RunKind.BACKFILL,  # its volume is not compared, and it moves no daily start
        window=(now.date(), now.date()),  # a backfill has one; the plan replaces it
        verdicts=verdicts,
    )
    return ReparseOutcome(pipeline=outcome, reparse=plan.summary())


async def _source_id(env: RunEnvironment, key: str) -> int:
    async with env.session_factory() as session:
        return (await session.scalars(select(Source.id).where(Source.key == key))).one()


__all__ = ["CorrectedDocuments", "CorrectionPlan", "correct_expressions", "plan_correction"]
