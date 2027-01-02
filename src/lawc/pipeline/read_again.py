"""What of a new version's changes was already in the version before (W86).

A source's reader can change, and then reads the same file in another way. Until the published
documents are read again (`lawc reparse --expressions`), the next version of a law, read the
new way, is compared with a text that was read the old way. Its events would then announce as
a change of the law what only the reader changed.

So for each new version, staging reads the file of the published version before it again with
today's reader (`read_version_before`). Three texts then tell the two apart
(`what_the_law_changed`): the published one, the same file read again, and the new version. From
the second to the third is what the law changed. Publishing marks every other difference as a
correction (`only_the_reader`). A difference that cannot be told apart is announced as a change,
and so is every difference when the file cannot be read again: the run's stats count and name
those versions, and go on. That holds for a store that does not answer too: the run has just
put the new version's own file into the same store, so one that is away has failed the document
before it comes here.
"""

import asyncio
import hashlib
import logging
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lawc.blobstore import BlobStore
from lawc.collectors.base import NormalizedDocument, ReadAgain, ReadsStoredText
from lawc.db.models import (
    Expression,
    ExpressionProvision,
    Provision,
    ProvisionVersion,
    Run,
    Work,
)
from lawc.db.repository import expression_not_tombstoned
from lawc.pipeline.align import AlignedProvision, ChangeOp, ProvisionItem, align, provision_items
from lawc.pipeline.first_seen import IN_ORDER, SEEN, version_of

log = logging.getLogger("lawc.pipeline")

_AGAIN = re.compile(r"@\d+$")  # in the path of a number in use again
MAX_NAMED = 100
"""How many versions that could not be read again the run's stats name; the count is whole."""


@dataclass(slots=True)
class ReadCounts:
    """For the run's stats: the versions read again, how many of them read differently, the
    provisions of which nobody can say whether the law or the reader changed them, those that the
    law changed to what was published already (no event tells that), and the versions that could
    not be read. What is unclear or unread goes out as a change."""

    versions: int = 0
    differ: int = 0
    unclear: int = 0
    already_shown: int = 0
    unread: int = 0
    names: list[str] = field(default_factory=list)

    def stats(self) -> dict[str, Any]:
        return {
            "versions": self.versions,
            "differ": self.differ,
            "unclear": self.unclear,
            "already_shown": self.already_shown,
            "unread": self.unread,
            "names": list(self.names),
        }


async def read_version_before(
    session_factory: async_sessionmaker[AsyncSession],
    blobstore: BlobStore,
    reader: ReadsStoredText,
    run_id: int,
    document: NormalizedDocument,
    counts: ReadCounts,
) -> ReadAgain | None:
    """What the law changed since the published version that `document` follows. None without
    one, for a document that is published already, when today's reader reads that version as it
    is published, and when its file cannot be read: every difference is then a change."""
    expression = document.expression
    async with session_factory() as session:
        published = (
            select(*SEEN, Expression.raw_sha256)
            .join(Work, Work.id == Expression.work_id)
            .join(Run, Run.source_id == Work.source_id)
            .where(
                Run.id == run_id,
                Work.native_id == document.work.native_id,
                Expression.language == expression.language,
            )
        )
        if expression.first_seen:
            versions = (await session.execute(published.order_by(*IN_ORDER))).all()
            same = version_of(versions, expression)
        else:
            known = published.where(Expression.native_id == expression.native_id).limit(1)
            same = (await session.execute(known)).first()
        if same is not None:
            return None
        # The order of `Applier._predecessor`, which publishing compares with.
        earlier = published.where(
            Expression.valid_from <= expression.valid_from,
            expression_not_tombstoned(Expression.id),
        ).order_by(
            Expression.valid_from.desc(), Expression.observed_at.desc(), Expression.id.desc()
        )
        before = (await session.execute(earlier.limit(1))).first()
    if before is None:
        return None
    counts.versions += 1
    try:
        body = await blobstore.get(before.raw_sha256)
        # In a thread: the longest texts take seconds, and the worker has other work.
        again = await asyncio.to_thread(_items, reader, body)
        async with session_factory() as session:
            if await _hashes(session, before.id) == {item.path: item.full_hash for item in again}:
                return None
            shown = await _published(session, before.id)
        law = await asyncio.to_thread(
            what_the_law_changed, shown, again, provision_items(document), before.id
        )
    except SQLAlchemyError:
        raise  # the database: every later document would fail too
    except Exception as error:  # as for the document itself: one file never ends the run
        counts.unread += 1
        if len(counts.names) < MAX_NAMED:
            counts.names.append(before.native_id)
        log.warning(
            "the version before %s, %s, cannot be read again: every difference with it is "
            "announced as a change (%s: %s)",
            expression.native_id,
            before.native_id,
            type(error).__name__,
            error,
        )
        return None
    counts.differ += 1
    counts.already_shown += law.already_shown
    counts.unclear += law.unclear
    return law


def _items(reader: ReadsStoredText, body: bytes) -> list[ProvisionItem]:
    items = [
        ProvisionItem.of(
            path=provision.path,
            ordinal=ordinal,
            number=provision.number,
            heading=provision.heading,
            text=provision.text,
        )
        for ordinal, provision in enumerate(reader.stored_provisions(body))
    ]
    if not items:  # `parse` refuses such a file: every provision would count as new
        msg = "today's reader finds no text in it"
        raise ValueError(msg)
    return items


async def _hashes(session: AsyncSession, expression_id: int) -> dict[str, str]:
    rows = await session.execute(
        select(Provision.path, ProvisionVersion.text_sha256)
        .select_from(ExpressionProvision)
        .join(Provision, Provision.id == ExpressionProvision.provision_id)
        .join(ProvisionVersion, ProvisionVersion.id == ExpressionProvision.provision_version_id)
        .where(ExpressionProvision.expression_id == expression_id)
    )
    return {path: digest for path, digest in rows}


async def _published(session: AsyncSession, expression_id: int) -> list[ProvisionItem]:
    rows = await session.execute(
        select(
            Provision.path,
            ExpressionProvision.ordinal,
            ProvisionVersion.number,
            ProvisionVersion.heading,
            ProvisionVersion.text,
        )
        .select_from(ExpressionProvision)
        .join(Provision, Provision.id == ExpressionProvision.provision_id)
        .join(ProvisionVersion, ProvisionVersion.id == ExpressionProvision.provision_version_id)
        .where(ExpressionProvision.expression_id == expression_id)
    )
    return [
        ProvisionItem(
            path=row.path,
            ordinal=row.ordinal,
            number=row.number,
            heading=row.heading,
            text=row.text,
        )
        for row in rows
    ]


def text_of(items: Iterable[ProvisionItem]) -> str:
    """A hash of a whole text: its provisions, whatever their order."""
    lines = sorted(f"{item.path}\n{item.full_hash}" for item in items)
    return hashlib.sha256("\n".join(lines).encode()).hexdigest()


def what_the_law_changed(
    shown: Sequence[ProvisionItem],
    again: Sequence[ProvisionItem],
    new: Sequence[ProvisionItem],
    expression_id: int = 0,
) -> ReadAgain:
    """From `shown`, the published text, its file read `again`, and the `new` version."""
    law = [op for op in align(again, new) if op.op is not ChangeOp.UNCHANGED]
    became = {op.old.path: op.new for op in law if op.old is not None}
    published = {item.path: item for item in shown}

    def told(item: ProvisionItem) -> bool:
        """Whether an event says what the law put here: not when it was published already."""
        there = published.get(item.path)
        return there is None or there.full_hash != item.full_hash

    now_at: dict[str, str] = {}  # where a published provision stands in the second reading
    only_shown: list[str] = []
    for op in align(shown, again):
        if op.old is not None and op.new is not None:
            now_at[op.old.path] = op.new.path
        elif op.old is not None:
            only_shown.append(op.old.path)
    gone = {path for path, there in now_at.items() if there in became}
    # What the law changed in its place is told by the event of that place. Not what it moved.
    removed = {
        path
        for path in gone
        if (new_one := became[now_at[path]]) is None
        or new_one.path != now_at[path]
        or not told(new_one)
    }
    # What stands nowhere in the second reading may still be what the law changed: when that
    # is not all accounted for, or has the same words.
    words = {op.old.content_hash: op.old.path for op in law if op.old is not None}
    doubt = {
        path
        for path, item in published.items()
        if item.content_hash in words and now_at.get(path) != words[item.content_hash]
    }
    if became.keys() - set(now_at.values()):
        doubt.update(only_shown)
    # Nor can it be told when another provision stands in the place of one that the law changed.
    # `art6@2` in the place of `art6` is no other one: it is the same number in use again.
    for path, there in now_at.items():
        number = _AGAIN.sub("", path)
        same = number == _AGAIN.sub("", there) and number in published
        if there in became and there != path and not same:
            doubt |= {there} & published.keys()
    changed = {op.new.path for op in law if op.new is not None}
    return ReadAgain(
        expression_id=expression_id,
        text=text_of(shown),
        unchanged=tuple(item.path for item in new if item.path not in changed),
        gone=tuple(sorted(gone | doubt)),
        removed=tuple(sorted(removed | doubt)),
        already_shown=sum(op.new is not None and not told(op.new) for op in law),
        unclear=len(doubt - gone),
    )


def only_the_reader(op: AlignedProvision, law: ReadAgain) -> bool:
    """Whether a difference between the published text and the new version is not the law's:
    what comes was there already, and what goes is still there, was never in the file, or is
    what the law changed into something that another event tells."""
    if op.new is None:
        return op.old is None or op.old.path not in law.removed
    return op.new.path in law.unchanged and (op.old is None or op.old.path not in law.gone)
