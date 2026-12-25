"""Port of inbox-delivery.test.ts (5 cases, src/extensions/general/invoice-inbox/__tests__): the invoice-inbox
`file_inbox_delivery` service behind the v1 partner door. The real shared pipeline (upload_and_extract) runs on real rows
with the model and the AI entitlement faked, and the cases pin what a delivery files: an inbox row with source 'upload',
the partner's provenance in channel_context, the declared kind and sender, and nothing booked."""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest
from api.documents.partner_delivery import InboxDeliveryInput, partner_channel_context
from api.models.user import User
from api.supplier_invoices import upload_and_extract as pipeline
from api.supplier_invoices.inbox_delivery import file_inbox_delivery
from api.supplier_invoices.inbox_extension import invoice_inbox_extension
from api.tests.purchasing.conftest import fetch_row
from api.tests.purchasing.inbox_harness import quota
from api.tests.purchasing.test_invoice_inbox_upload_routes import Ai, ai, make_pdf
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

__all__ = ["ai", "quota"]

PDF = make_pdf(1)
CONTEXT = partner_channel_context(key_label="Billo", external_ref="billo-123")


def delivery(company: UUID, user: User) -> InboxDeliveryInput:
  return {
    "user_id": str(user.id),
    "company_id": str(company),
    "file": {"name": "faktura.pdf", "buffer": PDF, "type": "application/pdf"},
    "kind_hint": "supplier_invoice",
    "sender_name": "Leverantören AB",
    "subject": "Faktura 1001",
    "received_at": "2026-10-15T08:00:00.000Z",
    "channel_context": CONTEXT,
  }


async def count(session: AsyncSession, table: str, company: UUID) -> int:
  return (await session.execute(text(f"SELECT count(*) FROM {table} WHERE company_id = :c"), {"c": company})).scalar_one()


async def item(session: AsyncSession, item_id: str) -> dict[str, Any]:
  row = await fetch_row(session, "invoice_inbox_items", item_id)
  assert row is not None
  return row


class TestFileInboxDelivery:
  async def test_is_the_service_the_extension_registers_for_core(self) -> None:
    assert (invoice_inbox_extension.services or {}).get("file_inbox_delivery") is file_inbox_delivery

  async def test_files_a_staged_upload_row_with_the_partner_provenance_kind_and_sender(
    self, session: AsyncSession, company: UUID, user: User, ai: Ai, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    async def left_to_the_worker(*_: Any) -> None:
      return None

    monkeypatch.setattr(pipeline, "schedule_deferred_extraction", left_to_the_worker)
    result = await file_inbox_delivery(session, delivery(company, user))
    row = await item(session, result["inbox_item_id"])
    assert result == {"document_id": str(row["document_id"]), "inbox_item_id": str(row["id"]), "deduplicated": False}
    columns = ("company_id", "user_id", "source", "status", "kind_hint", "email_from", "email_subject", "email_received_at", "channel_context")
    assert {k: row[k] for k in columns} == {
      "company_id": company,
      "user_id": user.id,
      "source": "upload",
      "status": "processing",
      "kind_hint": "supplier_invoice",
      "email_from": "Leverantören AB",
      "email_subject": "Faktura 1001",
      "email_received_at": datetime(2026, 10, 15, 8, tzinfo=UTC),
      "channel_context": {"channel": "partner_api", "intake_source": "partner_api", "partner_key_label": "Billo", "external_ref": "billo-123"},
    }
    # Filed, not booked.
    assert (row["created_supplier_invoice_id"], row["created_journal_entry_id"]) == (None, None)
    document = await fetch_row(session, "document_attachments", result["document_id"])
    assert document is not None and document["upload_source"] == "file_upload"

  async def test_writes_the_same_provenance_on_the_synchronous_path_no_ai_entitlement(self, session: AsyncSession, company: UUID, user: User, ai: Ai) -> None:
    ai.entitled = False
    row = await item(session, (await file_inbox_delivery(session, delivery(company, user)))["inbox_item_id"])
    assert (row["source"], row["status"], row["extraction_skipped"], row["channel_context"]) == ("upload", "received", True, CONTEXT)

  async def test_returns_the_existing_item_for_content_already_in_the_inkorg_and_files_nothing_new(
    self, session: AsyncSession, company: UUID, user: User, ai: Ai
  ) -> None:
    ai.entitled = False
    first = await file_inbox_delivery(session, delivery(company, user))
    again = await file_inbox_delivery(session, delivery(company, user))
    assert again == {**first, "deduplicated": True}
    assert await count(session, "invoice_inbox_items", company) == 1

  async def test_books_nothing_no_supplier_invoice_no_verifikat(self, session: AsyncSession, company: UUID, user: User, ai: Ai) -> None:
    ai.entitled = False
    await file_inbox_delivery(session, delivery(company, user))
    assert [await count(session, table, company) for table in ("supplier_invoices", "journal_entries")] == [0, 0]
