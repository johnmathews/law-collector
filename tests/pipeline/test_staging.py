"""`StagingSink`: a run's documents and withdrawals land in `staged_item`, in order."""

from typing import TYPE_CHECKING

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from lawc.db.models.staging import StagedItem, StagedItemKind
from lawc.pipeline import load_staged
from lawc.pipeline.staging import StagedDocument, StagedWithdrawal

if TYPE_CHECKING:
    from tests.pipeline.conftest import PipelineHarness


async def test_documents_and_withdrawals_are_staged_in_order(harness: "PipelineHarness") -> None:
    raw, document = harness.document("A", version="A@2", aliases={"bwb": "BWBR0001"})
    withdrawal = harness.withdrawal("B", expression_native_id="B@1", language="nl")
    run_id = await harness.run((raw, document), withdrawal)

    async with harness.env.session_factory() as session:
        rows = list((await session.scalars(select(StagedItem).order_by(StagedItem.id))).all())
        staged = await load_staged(session, run_id)

    assert [(row.kind, row.native_id) for row in rows] == [
        (StagedItemKind.DOCUMENT, "A"),
        (StagedItemKind.WITHDRAWAL, "B"),
    ]
    assert rows[0].expression_native_id == "A@2"
    assert rows[0].language == "nl"
    assert rows[0].raw_sha256 == raw.sha256
    assert (rows[1].expression_native_id, rows[1].language) == ("B@1", "nl")
    assert rows[1].raw_sha256 is None and rows[1].document is None

    first, second = staged
    assert isinstance(first, StagedDocument)
    assert first.document == document  # the parsed document survives the JSON round trip
    assert first.raw_sha256 == raw.sha256
    assert first.ref.native_id == "A"
    assert isinstance(second, StagedWithdrawal)
    assert second.ref == withdrawal


async def test_a_document_row_needs_its_raw_snapshot_and_document(
    harness: "PipelineHarness",
) -> None:
    run_id = await harness.run()
    async with harness.env.session_factory() as session:
        session.add(
            StagedItem(
                run_id=run_id, kind=StagedItemKind.DOCUMENT, native_id="A", ref={}, document=None
            )
        )
        with pytest.raises(IntegrityError, match="ck_staged_item_document_fields"):
            await session.flush()
