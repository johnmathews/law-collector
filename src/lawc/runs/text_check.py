"""Does what we show say the same as the source's file? (W88, docs/health.md)

A source can have a second way of reading its files, which shares no code with its reader
(`ReadsTwice`; `eu_cellar` has one). Each run compares every text that it reads with its file, and
writes a row of `text_check` for each one that differs, failed or could not be compared. The
text is published all the same: a person hears of it (docs/health.md).

After a daily run the open rows are compared again, now with the text that is live, for at most
`AGAIN_SECONDS`. A row is settled when nothing differs any more.

**Nothing in here stops, holds or fails a run.** Every error is caught, counted and logged.
"""

import asyncio
import hashlib
import logging
import time
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date
from types import MappingProxyType
from typing import Any, NamedTuple, Protocol, cast

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lawc.blobstore import BlobStore
from lawc.collectors.base import DELETED_KEY, NormalizedDocument, RawSnapshot
from lawc.collectors.marks import ShownText, day_of
from lawc.collectors.registry import RegisteredSource
from lawc.db.models import Expression, Source, Work
from lawc.db.models import RawSnapshot as StoredFile
from lawc.db.models.text_check import CheckState, SettledHow
from lawc.db.repository import Repository, expression_is_visible
from lawc.db.text_check import (
    Finding,
    OpenRow,
    Word,
    note_checked,
    open_rows,
    open_texts,
    record_findings,
    reopen,
    settle,
    settle_unread,
    texts_under,
    word_for,
    worst_of,
    write_unsaved,
)
from lawc.runs.failures import storable

log = logging.getLogger("lawc.runs")

STATS_KEY = "second_reading"
AGAIN_SECONDS = 180.0
"""So long at most a daily run compares open texts again. The others wait for the next day."""
MAX_DETAIL = 1_000
MAX_NAMES = 50
"""So many unknown names a run's row keeps, each with the first document that has it."""
MAX_FILE = 128 * 1024 * 1024
"""A larger file is not compared: the worker has 1 GB for all its work, and the largest file that is
stored has 329 MB, nearly all pictures."""
_FLUSH = 500  # rows kept in memory at most


class Compared(Protocol):
    """What a second reading found."""

    @property
    def kinds(self) -> dict[str, int]:
        """Each kind of difference and how often: empty when the text is right."""

    @property
    def sample(self) -> dict[str, str]:
        """For each kind, a short piece of the text to look for."""

    @property
    def contradicts(self) -> int:
        """How often the file is at odds with itself, with a `sample` under `number`. That is no
        difference."""

    @property
    def other_number(self) -> int:
        """How often we show another number than the title in the file, by a rule of the reader,
        with a `sample` under `other_number`. That is no difference."""

    @property
    def by_name(self) -> int:
        """How many signs we show by their name, as the reader does not know them. They are no
        difference."""

    @property
    def unknown(self) -> dict[str, int]:
        """Names in the file that nobody has seen before. They are no difference."""


class Compares(Protocol):
    def __call__(
        self,
        body: bytes,
        shown: Iterable[ShownText],
        deleted: Collection[str],
        /,
        *,
        on: date,
    ) -> Compared | None: ...


class ReadsTwice(Protocol):
    """A second way of reading a source's files: its `FileChecks`, or its collector class."""

    @property
    def second_reading(self) -> Compares:
        """What differs between the file and the text, or None for a kind of file it cannot read.
        `deleted` names the provisions whose text is our own line, `on` is the day whose wording
        the text has to show (`day_of`)."""

    @property
    def unknown_names(self) -> Callable[[bytes], dict[str, int]]:
        """The unknown names in a file that the reader refused."""

    @property
    def is_known(self) -> Callable[[str], bool]:
        """Whether the code has learned an unknown name of an earlier run."""


def second_reader(source: RegisteredSource) -> ReadsTwice | None:
    """The source's second way of reading, if it has one. That in `checks` comes first: it is the
    one that the contract suite breaks files for. One on the class itself is only for `eu_cellar`,
    which has no `checks` yet; the suite refuses it of any other source."""
    cls = source.collector_class
    if cls.checks is not None:
        return cls.checks
    return cast("ReadsTwice", cls) if hasattr(cls, "second_reading") else None


def _too_large(native_id: str, sha256: str, size: int) -> Finding | None:
    """What to write down of a file that is too large to compare. Asked before it is loaded."""
    if size <= MAX_FILE:
        return None
    why = f"the file has {size:,} bytes, more than {MAX_FILE:,}"
    return Finding(native_id, sha256, CheckState.NOT_CHECKED, why)


def _text_hash(shown: Iterable[ShownText]) -> str:
    """Our text in the form in which it is stored, so that a run and a later look at what it
    published agree (`provision_hash`)."""
    # Not at the top: `lawc.pipeline` imports this module.
    from lawc.pipeline.normalize import provision_hash

    whole = hashlib.sha256()
    for unit in shown:
        whole.update(
            f"{unit.path}\n{provision_hash(unit.number, unit.heading, unit.text)}\n".encode()
        )
    return whole.hexdigest()


class _Seen(NamedTuple):
    """What came of one comparison."""

    finding: Finding | None
    """What to write down, or None when the text is right."""
    unknown: Mapping[str, int] = MappingProxyType({})
    by_name: int = 0


def _finding(
    reader: ReadsTwice,
    native_id: str,
    sha256: str,
    body: bytes,
    shown: Collection[ShownText],
    deleted: Collection[str],
    on: date,
) -> _Seen:
    """Compare one document with its file."""
    seen = _compare(reader, native_id, sha256, body, shown, deleted, on)
    return seen._replace(finding=_with_text(seen.finding, shown))


def _with_text(finding: Finding | None, shown: Collection[ShownText]) -> Finding | None:
    """The finding with the text that it speaks of."""
    return None if finding is None else replace(finding, shown_sha256=_text_hash(shown))


def _compare(
    reader: ReadsTwice,
    native_id: str,
    sha256: str,
    body: bytes,
    shown: Collection[ShownText],
    deleted: Collection[str],
    on: date,
) -> _Seen:
    if (large := _too_large(native_id, sha256, len(body))) is not None:
        return _Seen(large)
    try:
        compared = reader.second_reading(body, shown, deleted, on=on)
        if compared is None:
            why = "no second reading for this kind of file"
            return _Seen(Finding(native_id, sha256, CheckState.NOT_CHECKED, why))
        kinds, others = dict(compared.kinds), (dict(compared.unknown), compared.by_name)
        odd = {"number": compared.contradicts, "other_number": compared.other_number}
        odd = {kind: count for kind, count in odd.items() if count}
        if not kinds and odd:
            detail = "; ".join(compared.sample.get(kind, "") for kind in odd)
            detail = storable(detail)[:MAX_DETAIL]
            return _Seen(Finding(native_id, sha256, CheckState.CONTRADICTS, detail, odd), *others)
        if not kinds:
            return _Seen(None, *others)
        detail = "; ".join(f"{kind}: {compared.sample.get(kind, '')}" for kind in kinds)
        detail = storable(detail)[:MAX_DETAIL]
        return _Seen(Finding(native_id, sha256, CheckState.DIFFERS, detail, kinds), *others)
    except Exception as error:  # a fault in the check says nothing about the text
        log.warning("the second reading of %s failed", native_id, exc_info=True)
        why = storable(f"{type(error).__name__}: {error}")[:MAX_DETAIL]
        return _Seen(Finding(native_id, sha256, CheckState.FAILED, why))


@dataclass(slots=True)
class TextChecks:
    """The comparisons of one run, its look-back included."""

    sessions: async_sessionmaker[AsyncSession]
    reader: ReadsTwice
    timezone: str
    """That of the source (`day_of`)."""
    source_id: int
    run_id: int
    counts: Counter[str] = field(default_factory=Counter)
    kinds: Counter[str] = field(default_factory=Counter)
    unknown: dict[str, list[Any]] = field(default_factory=dict)
    unsaved: dict[str, Finding] = field(default_factory=dict)
    """The documents whose row could not be written, all of them: the next comparison starts from
    them (`write_unsaved`)."""
    _waiting: list[Finding] = field(default_factory=list)

    async def document(self, raw: RawSnapshot, document: NormalizedDocument) -> None:
        expression = document.expression
        native_id = expression.native_id or document.work.native_id
        deleted = expression.metadata.get(DELETED_KEY)
        # In a thread: a long text takes seconds, and the worker has other work. Nobody changes
        # `raw` or `document` meanwhile: the run has staged them and waits here.
        finding, unknown, by_name = await asyncio.to_thread(
            _finding,
            self.reader,
            native_id,
            raw.sha256,
            raw.body,
            document.provisions,
            deleted if isinstance(deleted, dict) else (),
            day_of(
                expression.valid_from,
                expression.retrieved_at,
                source_declared=expression.source_declared,
                timezone=self.timezone,
            ),
        )
        self._note_unknown(unknown, native_id)
        self.counts["signs_by_name"] += by_name > 0
        if finding is None:
            self.counts["checked"] += 1
            return
        self.counts["checked"] += finding.state is CheckState.CONTRADICTS
        if finding.state is CheckState.DIFFERS:
            self.counts["checked"] += 1
            self.kinds.update(finding.kinds.keys())
            log.warning(
                "the text differs from its file: %s",
                finding.detail,
                extra={"native_id": native_id, "run_id": self.run_id, "kinds": finding.kinds},
            )
        if finding.state is CheckState.CONTRADICTS:
            self.counts["contradicts"] += "number" in finding.kinds
            self.counts["other_number"] += "other_number" in finding.kinds
        else:
            self.counts[finding.state.value] += 1
        self._waiting.append(finding)
        if len(self._waiting) >= _FLUSH:
            await self.flush()

    async def refused(self, raw: RawSnapshot) -> None:
        """A file that the reader refused: an unknown name in it may be why."""
        try:
            names = await asyncio.to_thread(self.reader.unknown_names, raw.body)
        except Exception:  # the run has recorded already that the file cannot be read
            log.info("the names in %s cannot be read", raw.ref.native_id, exc_info=True)
            return
        self._note_unknown(names, raw.ref.expression_native_id or raw.ref.native_id)

    def _note_unknown(self, names: Mapping[str, int], native_id: str) -> None:
        for name in map(storable, names):
            if name in self.unknown:
                self.unknown[name][0] += 1
            elif len(self.unknown) < MAX_NAMES:
                self.unknown[name] = [1, native_id]
            else:
                self.counts["unknown_left_out"] += 1

    async def flush(self) -> None:
        """Write the rows that wait. They count from when the run is published."""
        waiting, self._waiting = self._waiting, []
        if not waiting:
            return
        try:
            async with self.sessions.begin() as session:
                settled = await record_findings(session, self.source_id, self.run_id, waiting)
            self.counts["settled_before"] += settled
        except Exception:
            self.unsaved = worst_of([*self.unsaved.values(), *waiting])
            log.exception("%d rows of text_check could not be written", len(waiting))

    def stats(self) -> dict[str, Any]:
        """For the run's row: counts, and only the documents that the table does not have.
        `signs_by_name` counts the texts with a sign that we show by its name, `unknown_left_out`
        the times that a text had an unknown name after `unknown` was full."""
        names = ["checked", "differs", "failed", "not_checked", "contradicts", "other_number"]
        names += ["signs_by_name", "settled_before", "unknown_left_out"]
        return {name: self.counts[name] for name in names} | {
            "unsaved": {
                name: [found.raw_sha256, found.state.value] for name, found in self.unsaved.items()
            },
            "kinds": dict(self.kinds),
            "unknown": self.unknown,
        }


# --- the text that is live --------------------------------------------------------- #


class Live(NamedTuple):
    """A live text, compared with its stored file."""

    run_id: int | None
    """The run that stored it."""
    finding: Finding | None
    """None when the text is right."""
    raw_sha256: str
    title: str | None = None
    page: str | None = None
    """The address of the official page, when the source gave one."""
    number: str | None = None
    """What to look for on the official site: a CELEX number or one of the gazette."""
    by_name: int = 0
    """How many signs of its formulas we show by their name."""

    @property
    def right(self) -> bool:
        return self.finding is None or self.finding.state is CheckState.CONTRADICTS

    @property
    def compared(self) -> bool:
        """Whether the comparison was made, whatever it found."""
        return self.right or (self.finding is not None and self.finding.state is CheckState.DIFFERS)


def wrong_in(live: Iterable[Live]) -> list[Finding]:
    """What is not right. A difference comes before a text that could not be compared."""
    wrong = [text.finding for text in live if text.finding is not None and not text.right]
    return sorted(wrong, key=lambda finding: finding.state is not CheckState.DIFFERS)


async def compare_live(
    sessions: async_sessionmaker[AsyncSession],
    blobstore: BlobStore,
    source: RegisteredSource,
    native_id: str,
) -> list[Live]:
    """The live text of a document compared with its stored file. A document that stands under
    two laws has two; one that is not live has none."""
    reader = second_reader(source)
    if reader is None:
        msg = f"{source.key} has no second reading"
        raise ValueError(msg)
    async with sessions() as session:
        rows = (
            await session.execute(
                select(
                    Expression.id,
                    Expression.raw_sha256,
                    StoredFile.size_bytes,
                    Expression.run_id,
                    Expression.source_metadata[DELETED_KEY].label("deleted"),
                    Expression.title,
                    Expression.valid_from,
                    Expression.retrieved_at,
                    Expression.source_declared,
                    Expression.source_metadata["eli"].astext.label("eli"),
                    Expression.authentic_url,
                    Expression.source_metadata["celex"].astext.label("celex"),
                    Expression.gazette_ref,
                )
                .join(Work, Work.id == Expression.work_id)
                .join(Source, Source.id == Work.source_id)
                .join(StoredFile, StoredFile.sha256 == Expression.raw_sha256)
                .where(
                    Source.key == source.key,
                    Expression.id.in_(texts_under(source.key, native_id)),
                    expression_is_visible(Expression.id, Work.id),
                )
                .order_by(Expression.id)
            )
        ).all()
        texts = [(row, await Repository(session).provisions_of(row.id)) for row in rows]
    found: list[Live] = []
    for row, shown in texts:
        large, by_name = _too_large(native_id, row.raw_sha256, row.size_bytes), 0
        if large is not None:
            finding = await asyncio.to_thread(_with_text, large, shown)
        else:
            body = await blobstore.get(row.raw_sha256)
            on = day_of(
                row.valid_from,
                row.retrieved_at,
                source_declared=row.source_declared,
                timezone=source.config.schedule.timezone,
            )
            finding, _, by_name = await asyncio.to_thread(
                _finding, reader, native_id, row.raw_sha256, body, shown, row.deleted or (), on
            )
        page = row.eli or row.authentic_url  # of this version, or else of the act
        number = row.celex or row.gazette_ref
        sha256, title = row.raw_sha256, row.title
        found.append(Live(row.run_id, finding, sha256, title, page, number, by_name))
    return found


class Written(NamedTuple):
    """What `write_down` did."""

    settled: int = 0
    """How many rows."""
    word: Word | None = None
    """What a person said, when that counts for all that was found and no row is open."""


async def write_down(
    sessions: async_sessionmaker[AsyncSession],
    source_id: int,
    native_id: str,
    rows: Sequence[OpenRow],
    live: Sequence[Live],
) -> Written:
    """Write down what came of comparing a document's live texts. `rows` are those that were open
    before the comparison began."""
    ids, wrong = [row.id for row in rows], wrong_in(live)
    async with sessions.begin() as session:
        for text in live:
            if text.compared:
                await settle_unread(session, source_id, native_id, text.raw_sha256)
        if not live:
            await note_checked(session, ids, None)
            return Written()
        if not wrong:
            return Written(await settle(session, ids, SettledHow.SAME))
        said = [await word_for(session, source_id, finding) for finding in wrong]
        word = None if None in said else said[0]
        if word is not None:
            # One that failed says nothing of a difference that waits for a person.
            differs = wrong[0].state is CheckState.DIFFERS
            waits = [r.id for r in rows if not differs and r.finding.state is CheckState.DIFFERS]
            settled = await settle(
                session,
                [row for row in ids if row not in waits],
                word.how,
                by=word.by,
                why=word.why,
                at=word.at,
                finding=wrong[0],
            )
            await note_checked(session, waits, None)
            return Written(settled, None if waits else word)
        if ids:
            await note_checked(session, ids, wrong[0])
            return Written()
        for text in live:
            finding = text.finding if text.finding in wrong else None
            if finding is None or text.run_id is None or said[wrong.index(finding)] is not None:
                continue
            await reopen(session, source_id, text.run_id, finding)
        return Written()


async def check_again(
    sessions: async_sessionmaker[AsyncSession],
    blobstore: BlobStore,
    source: RegisteredSource,
    source_id: int,
    native_id: str,
) -> list[Finding]:
    """Compare a live text again and write down what came of it. Returns what is not right."""
    async with sessions() as session:
        rows = await open_rows(session, source_id, native_id)
    try:
        live = await compare_live(sessions, blobstore, source, native_id)
    except Exception:
        # It was tried: tomorrow it comes after the others, or it would take their time each day.
        async with sessions.begin() as session:
            await note_checked(session, [row.id for row in rows], None)
        raise
    written = await write_down(sessions, source_id, native_id, rows, live)
    return [] if written.word is not None else wrong_in(live)


async def check_open(
    sessions: async_sessionmaker[AsyncSession],
    blobstore: BlobStore,
    source: RegisteredSource,
    *,
    seconds: float | None = AGAIN_SECONDS,
) -> dict[str, int]:
    """Compare the source's open texts again, those first that waited longest, until `seconds`
    have gone by. Raises nothing."""
    counts = {"open": 0, "compared": 0, "settled": 0}
    if second_reader(source) is None:
        return counts
    began = time.monotonic()
    try:
        async with sessions() as session:
            source_id = await session.scalar(select(Source.id).where(Source.key == source.key))
        if source_id is None:
            return counts
        async with sessions.begin() as session:
            await write_unsaved(session, source.key, source_id)
            waiting = await open_texts(session, source_id)
        counts["open"] = len(waiting)
        for text in waiting:
            if seconds is not None and time.monotonic() - began > seconds:
                break
            try:
                wrong = await check_again(sessions, blobstore, source, source_id, text.native_id)
            except Exception:  # its rows stay open; the next one may do
                log.warning("%s could not be compared again", text.native_id, exc_info=True)
                continue
            counts["compared"] += 1
            counts["settled"] += not wrong
    except Exception:
        log.exception("the open texts of %s could not be compared again", source.key)
    if counts["open"]:
        log.info("open texts compared again: %s", counts, extra={"source": source.key, **counts})
    return counts


__all__ = [
    "AGAIN_SECONDS",
    "STATS_KEY",
    "Compared",
    "Live",
    "ReadsTwice",
    "ShownText",
    "TextChecks",
    "Written",
    "check_again",
    "check_open",
    "compare_live",
    "second_reader",
    "write_down",
    "wrong_in",
]
