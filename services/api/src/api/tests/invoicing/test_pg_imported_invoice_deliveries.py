"""Port of tests/pg/imported-invoice-deliveries.pg.test.ts (#165). The customer-invoice PDF imported from Fortnox is
recorded as an invoice delivery with channel 'import':

- only record_imported_invoice_delivery writes it, for a writable member, with the evidence columns read from the stored
  document;
- one imported original per invoice: a second call answers None;
- the row has no recipients or message, needs its document, and is immutable from its insert; its PDF cannot be deleted;
- payload_shape and channel_check keep every email and manual shape the earlier migrations allowed.

The refusal of an authenticated caller was a missing EXECUTE grant (PLAN 4.1 step 4: no database roles); the RPC is a
Python service no route exposes, and the actor it is given is what it checks.
"""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.invoices.invoice_deliveries import record_imported_invoice_delivery, reserve_invoice_delivery
from api.invoices.issue_and_book import InvoiceDeliverySnapshotError
from api.tests.fixtures.pg import Seeded, insert_company_member, insert_user, refused, scalar, seed_company
from api.tests.invoicing import conftest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SHA = "b" * 64


async def insert_invoice(session: AsyncSession, s: Seeded) -> UUID:
  return await conftest.insert_invoice(
    session, s.company_id, s.user_id, status="sent", invoice_number="F-1", invoice_date=date(2026, 7, 22), due_date=date(2026, 8, 21), moms_ruta="10"
  )


async def insert_document(session: AsyncSession, s: Seeded, sha256: str = SHA) -> UUID:
  document_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO document_attachments (id, user_id, company_id, storage_path, file_name, file_size_bytes, mime_type, sha256_hash)
      VALUES (:id, :u, :c, :path, 'Faktura 1001.pdf', 2048, 'application/pdf', :sha)
    """),
    {"id": document_id, "u": s.user_id, "c": s.company_id, "path": f"documents/{s.user_id}/{document_id}.pdf", "sha": sha256},
  )
  return document_id


async def record_import(
  session: AsyncSession, s: Seeded, invoice_id: UUID, document_id: UUID, *, user_id: UUID | None = None, reference: str | None = None
) -> str | None:
  return await record_imported_invoice_delivery(
    session,
    company_id=s.company_id,
    user_id=user_id or s.user_id,
    invoice_id=invoice_id,
    provider="fortnox",
    provider_message_id=reference or f"invoice:1001:{invoice_id}",
    document_id=document_id,
  )


async def insert_delivery(session: AsyncSession, s: Seeded, invoice_id: UUID, **columns: Any) -> None:
  values = {"company_id": s.company_id, "user_id": s.user_id, "invoice_id": invoice_id, **columns}
  names = [*values, "sent_at"] if columns["status"] != "pending" else [*values]
  params = ", ".join(f":{name}" if name in values else "now()" for name in names)
  await session.execute(text(f"INSERT INTO invoice_deliveries ({', '.join(names)}) VALUES ({params})"), values)


async def seed(session: AsyncSession) -> tuple[Seeded, UUID, UUID]:
  s = await seed_company(session)
  return s, await insert_invoice(session, s), await insert_document(session, s)


async def test_records_the_imported_original_with_the_evidence_read_from_the_stored_document(session: AsyncSession) -> None:
  s, invoice_id, document_id = await seed(session)
  delivery_id = await record_import(session, s, invoice_id, document_id)
  assert delivery_id is not None
  row = dict((await session.execute(text("SELECT * FROM invoice_deliveries WHERE id = CAST(:id AS uuid)"), {"id": delivery_id})).mappings().one())
  expected = {
    "channel": "import",
    "status": "sent",
    "user_id": s.user_id,
    "provider": "fortnox",
    "provider_message_id": f"invoice:1001:{invoice_id}",
    "document_attachment_id": document_id,
    "attachment_filename": "Faktura 1001.pdf",
    "attachment_content_type": "application/pdf",
    "attachment_sha256": SHA,
    "to_addresses": [],
    "cc_addresses": [],
    "bcc_addresses": [],
    "subject": None,
  }
  assert {key: row[key] for key in expected} == expected
  assert row["sent_at"] is not None
  assert row["retention_expires_at"] is not None


async def test_keeps_one_imported_original_per_invoice_a_second_run_gets_none_and_adds_nothing(session: AsyncSession) -> None:
  s, invoice_id, first = await seed(session)
  rerendered = await insert_document(session, s, "c" * 64)
  assert await record_import(session, s, invoice_id, first) is not None
  assert await record_import(session, s, invoice_id, rerendered, reference=f"invoice:1001:{invoice_id}:again") is None
  kept = await session.execute(text("SELECT document_attachment_id FROM invoice_deliveries WHERE invoice_id = :i AND channel = 'import'"), {"i": invoice_id})
  assert kept.scalars().all() == [first]


async def test_refuses_a_viewer_non_members_and_a_document_from_another_company(session: AsyncSession) -> None:
  s, invoice_id, document_id = await seed(session)
  other = await seed_company(session)
  foreign_document = await insert_document(session, other)
  viewer = await insert_user(session)
  await insert_company_member(session, s.company_id, viewer, "viewer")
  for user_id in (viewer, other.user_id):
    with pytest.raises(InvoiceDeliverySnapshotError, match="not a writable company member"):
      await record_import(session, s, invoice_id, document_id, user_id=user_id)
  with pytest.raises(InvoiceDeliverySnapshotError, match="document not found in company"):
    await record_import(session, s, invoice_id, foreign_document)
  assert await scalar(session, "SELECT count(*) FROM invoice_deliveries WHERE invoice_id = :i", i=invoice_id) == 0


async def test_keeps_the_imported_row_immutable_and_its_pdf_undeletable(session: AsyncSession) -> None:
  s, invoice_id, document_id = await seed(session)
  delivery_id = await record_import(session, s, invoice_id, document_id)
  async with refused(session, "immutable"):
    await session.execute(text("UPDATE invoice_deliveries SET provider_message_id = 'changed' WHERE id = CAST(:id AS uuid)"), {"id": delivery_id})
  # The delete trigger swallows the delete and logs it.
  await session.execute(text("DELETE FROM invoice_deliveries WHERE id = CAST(:id AS uuid)"), {"id": delivery_id})
  assert await scalar(session, "SELECT count(*) FROM invoice_deliveries WHERE id = CAST(:id AS uuid)", id=delivery_id) == 1
  async with refused(session, "exact PDF sent with a customer invoice"):
    await session.execute(text("DELETE FROM document_attachments WHERE id = :id"), {"id": document_id})


async def test_refuses_an_import_without_its_document_with_a_message_payload_or_in_another_status(session: AsyncSession) -> None:
  s, invoice_id, document_id = await seed(session)
  imported = {"channel": "import", "status": "sent", "provider": "fortnox"}
  document = {
    "document_attachment_id": document_id,
    "attachment_filename": "Faktura 1001.pdf",
    "attachment_content_type": "application/pdf",
    "attachment_sha256": SHA,
  }
  async with refused(session, "payload_shape"):
    await insert_delivery(session, s, invoice_id, **imported, provider_message_id="invoice:1")
  async with refused(session, "payload_shape"):
    await insert_delivery(
      session, s, invoice_id, **imported, provider_message_id="invoice:2", to_addresses=["customer@example.com"], subject="Faktura", **document
    )
  async with refused(session, "payload_shape"):
    await insert_delivery(session, s, invoice_id, **{**imported, "status": "pending"}, provider_message_id="invoice:3", **document)
  # The same row without the fault is taken.
  await insert_delivery(session, s, invoice_id, **imported, provider_message_id="invoice:4", **document)


async def test_keeps_the_email_and_manual_shapes_and_refuses_any_other_channel(session: AsyncSession) -> None:
  s = await seed_company(session)
  invoice_id = await insert_invoice(session, s)
  # An email reservation (the 'preparing' shape) and a manual mark.
  assert await reserve_invoice_delivery(session, company_id=s.company_id, user_id=s.user_id, invoice_id=invoice_id)
  await insert_delivery(session, s, invoice_id, channel="manual", status="marked_sent")
  async with refused(session, "channel_check"):
    await insert_delivery(session, s, invoice_id, channel="peppol", status="marked_sent")
