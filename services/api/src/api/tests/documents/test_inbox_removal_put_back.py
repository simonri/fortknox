"""Port of src/lib/documents/__tests__/inbox-removal-put-back.test.ts (8 cases): removal_can_be_put_back
(api.documents.inbox_item_state; the web copy's cases are apps/web/src/lib/documents/inbox-removal-put-back.test.ts),
the one answer to "can taking this item out of the inbox be undone?", and deleteInboxItem's dry run that names it. A
removal was promised a way back also for an item that keeps no copy: one without a document writes no decision row. The
dry run reads real rows (the TS answered a queued double)."""

from typing import Any
from uuid import UUID

import pytest
from api.common.logger import create_logger
from api.documents.inbox_item_actions import delete_inbox_item
from api.documents.inbox_item_state import removal_can_be_put_back, with_document_hold
from api.documents.operation_context import OperationContext
from api.tests.documents.conftest import insert_doc
from api.tests.fixtures.pg import Seeded, insert_posted_journal_entry, insert_transaction
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

OPEN: dict[str, Any] = {
  "id": "item-1",
  "status": "received",
  "document_id": "doc-1",
  "matched_transaction_id": None,
  "created_supplier_invoice_id": None,
  "created_journal_entry_id": None,
  "routed_to_arkiv_at": None,
}


class TestRemovalCanBePutBack:
  async def test_is_true_for_an_item_that_carries_a_document_and_that_nothing_holds(self) -> None:
    assert removal_can_be_put_back(OPEN) is True

  async def test_is_false_for_an_item_without_a_document_its_removal_keeps_no_copy(self) -> None:
    # The row a refused attachment leaves: an error, the mail fields, no file.
    assert removal_can_be_put_back({**OPEN, "status": "error", "document_id": None}) is False
    assert removal_can_be_put_back({"status": "received"}) is False

  async def test_is_false_while_something_holds_the_item_its_bank_row_or_a_verifikat_on_its_document(self) -> None:
    assert removal_can_be_put_back({**OPEN, "matched_transaction_id": "tx-1"}) is False
    assert removal_can_be_put_back({**OPEN, "document_journal_entry_id": "je-1"}) is False
    held = with_document_hold({**OPEN, "document_hold": {"journal_entry_id": "je-1", "entry": {"status": "posted"}}})
    assert removal_can_be_put_back(held) is False

  async def test_is_true_when_the_verifikat_that_held_its_document_is_reversed_nothing_books_it_any_more(self) -> None:
    released = with_document_hold({**OPEN, "document_hold": {"journal_entry_id": "je-1", "entry": {"status": "reversed"}}})
    assert removal_can_be_put_back(released) is True

  async def test_does_not_ask_where_the_item_stood_in_the_queue_arkiv_routing_and_a_failed_reading_come_back_too(self) -> None:
    assert removal_can_be_put_back({**OPEN, "routed_to_arkiv_at": "2026-11-01T00:00:00.000Z"}) is True
    assert removal_can_be_put_back({**OPEN, "status": "error"}) is True


def ctx_of(session: AsyncSession, seeded: Seeded) -> OperationContext:
  return OperationContext(session=session, company_id=seeded.company_id, user_id=seeded.user_id, log=create_logger("test"))


async def insert_item(session: AsyncSession, seeded: Seeded, **columns: Any) -> UUID:
  item: dict[str, Any] = {"company_id": seeded.company_id, "user_id": seeded.user_id, "status": "received", "source": "upload", **columns}
  sql = f"INSERT INTO invoice_inbox_items ({', '.join(item)}) VALUES ({', '.join(f':{k}' for k in item)}) RETURNING id"
  return (await session.execute(text(sql), item)).scalar_one()


async def preview(session: AsyncSession, seeded: Seeded, item_id: UUID) -> dict[str, Any]:
  outcome = await delete_inbox_item(ctx_of(session, seeded), str(item_id), dry_run=True)
  assert outcome["ok"] is True and outcome.get("dryRun") is True, outcome
  return outcome["preview"]


class TestDeleteInboxItemDryRunSaysWhetherTheRemovalCanBePutBack:
  async def test_true_for_an_open_item_with_its_document(self, session: AsyncSession, seeded: Seeded) -> None:
    doc = await insert_doc(session, seeded, file_name="faktura.pdf")
    item = await insert_item(session, seeded, document_id=doc)
    out = await preview(session, seeded, item)
    assert (out["document_id"], out["file_name"], out["can_be_put_back"]) == (doc, "faktura.pdf", True)
    assert (out["inbox_item_deleted"], out["document_kept"]) == (True, True)

  async def test_false_without_a_document_when_a_bank_row_has_it_and_when_a_verifikat_holds_its_document(self, session: AsyncSession, seeded: Seeded) -> None:
    without = await insert_item(session, seeded, status="error")
    out = await preview(session, seeded, without)
    assert (out["document_id"], out["can_be_put_back"]) == (None, False)

    tx = await insert_transaction(session, seeded.company_id, seeded.user_id)
    matched = await insert_item(session, seeded, document_id=await insert_doc(session, seeded), matched_transaction_id=tx)
    assert (await preview(session, seeded, matched))["can_be_put_back"] is False

    entry = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    held = await insert_item(session, seeded, document_id=await insert_doc(session, seeded, journal_entry_id=entry))
    assert (await preview(session, seeded, held))["can_be_put_back"] is False

  async def test_true_again_when_that_verifikat_is_reversed(self, session: AsyncSession, seeded: Seeded) -> None:
    entry = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    item = await insert_item(session, seeded, document_id=await insert_doc(session, seeded, journal_entry_id=entry))
    await session.execute(text("UPDATE journal_entries SET status = 'reversed' WHERE id = :id"), {"id": entry})
    assert (await preview(session, seeded, item))["can_be_put_back"] is True
