"""Port cases for the documents RPCs that had no pg test of their own in Accounted (db_objects python_service):
arkiv_document_page, arkiv_document_type_counts (with arkiv_document_day and the inline arkiv_effective_doc_type) and
latest_sent_invoice_delivery_document. The expected values follow the SQL in schema/accounted_public_schema.sql."""

import json
from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.documents.archive_folders import arkiv_document_page, arkiv_document_type_counts
from api.documents.repository import RpcError
from api.documents.service import latest_sent_invoice_delivery_document
from api.tests.fixtures.pg import Seeded, insert_fiscal_period, insert_posted_journal_entry, insert_user, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def doc(session: AsyncSession, s: Seeded, *, created_at: str = "2026-03-01T12:00:00Z", **columns: Any) -> UUID:
  document_id = uuid4()
  row: dict[str, Any] = {
    "id": document_id,
    "user_id": s.user_id,
    "company_id": s.company_id,
    "storage_path": f"documents/{s.company_id}/{document_id}.pdf",
    "file_name": "underlag.pdf",
    "file_size_bytes": 10,
    "mime_type": "application/pdf",
    "sha256_hash": uuid4().hex.ljust(64, "0"),
    "admission_state": "admitted",
    "created_at": datetime.fromisoformat(created_at),
    **columns,
  }
  if "extracted_data" in row:
    row["extracted_data"] = json.dumps(row["extracted_data"])
  names = ", ".join(row)
  values = ", ".join(f"CAST(:{k} AS jsonb)" if k == "extracted_data" else f":{k}" for k in row)
  await session.execute(text(f"INSERT INTO document_attachments ({names}) VALUES ({values})"), row)
  return document_id


async def classify(session: AsyncSession, s: Seeded, document_id: UUID, doc_type: str) -> None:
  await session.execute(
    text("""
      INSERT INTO document_classifications
        (company_id, document_id, doc_type, confidence, relevance, relevance_reason, summary, decided_by, rules_version, is_current)
      VALUES (:c, :d, :t, 1, 'relevant', '', '', 'model', 1, true)
    """),
    {"c": s.company_id, "d": document_id, "t": doc_type},
  )


class TestArkivDocumentPage:
  async def test_orders_by_the_document_day_and_reads_the_invoice_date_only_for_invoices_and_receipts(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    receipt = await doc(session, s, doc_type="receipt", extracted_data={"invoice": {"invoiceDate": "2026-05-20T00:00"}})
    bad_date = await doc(session, s, doc_type="receipt", extracted_data={"invoice": {"invoiceDate": "20 maj"}}, created_at="2026-04-02T23:30:00+02:00")
    agreement = await doc(session, s, doc_type="agreement.loan", extracted_data={"invoice": {"invoiceDate": "2026-09-01"}}, created_at="2026-01-05T10:00:00Z")
    page = await arkiv_document_page(session, s.company_id, "in", ["receipt", "agreement.loan"])
    # The upload day is taken in UTC: 23:30 +02:00 is 21:30 UTC the same day.
    assert page == [
      {"id": receipt, "doc_day": "2026-05-20"},
      {"id": bad_date, "doc_day": "2026-04-02"},
      {"id": agreement, "doc_day": "2026-01-05"},
    ]

  async def test_splits_the_modes_and_gives_a_booked_row_its_classification_type(self, session: AsyncSession) -> None:
    s = await seed_company(session)

    entry = await insert_posted_journal_entry(session, s, voucher_number=1, entry_date=date(2026, 6, 10))
    typed = await doc(session, s, doc_type="receipt")
    other_type = await doc(session, s, doc_type="agreement.loan")
    loose = await doc(session, s)
    booked_untyped = await doc(session, s, journal_entry_id=entry)
    booked_classified = await doc(session, s, journal_entry_id=entry)
    await classify(session, s, booked_classified, "supplier_invoice")
    # Not in any folder: a structured archive, another company's document. A held one is in its folder.
    held = await doc(session, s, doc_type="receipt", admission_state="held")
    await doc(session, s, doc_type="receipt", mime_type="application/xml")
    other = await seed_company(session)
    await doc(session, other, doc_type="receipt")

    async def ids(mode: str, types: list[str] | None) -> set[UUID]:
      return {r["id"] for r in await arkiv_document_page(session, s.company_id, mode, types)}

    assert await ids("in", ["receipt", "supplier_invoice"]) == {typed, held, booked_classified}
    assert await ids("not_in", ["receipt"]) == {other_type, booked_classified}
    assert await ids("not_in", None) == {typed, held, other_type, booked_classified}
    assert await ids("untyped", None) == {loose}
    assert await ids("booked", None) == {booked_untyped}
    assert await ids("everything", None) == set()
    # A booked row with no date of its own takes the verifikat's.
    [row] = await arkiv_document_page(session, s.company_id, "booked", None)
    assert row["doc_day"] == "2026-06-10"

  async def test_filters_on_the_year_of_the_document_day_and_clamps_offset_and_limit(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    days = [f"2026-0{m}-01T12:00:00Z" for m in range(1, 8)]
    docs = [await doc(session, s, doc_type="receipt", created_at=d) for d in days]
    await doc(session, s, doc_type="receipt", created_at="2025-12-31T12:00:00Z")
    newest_first = list(reversed(docs))
    assert [r["id"] for r in await arkiv_document_page(session, s.company_id, "in", ["receipt"], 2026)] == newest_first
    assert len(await arkiv_document_page(session, s.company_id, "in", ["receipt"], 2025)) == 1
    assert [r["id"] for r in await arkiv_document_page(session, s.company_id, "in", ["receipt"], 2026, offset=2, limit=2)] == newest_first[2:4]
    assert [r["id"] for r in await arkiv_document_page(session, s.company_id, "in", ["receipt"], 2026, offset=-5, limit=0)] == newest_first[:1]
    assert len(await arkiv_document_page(session, s.company_id, "in", ["receipt"], None, offset=None, limit=None)) == 8
    assert len(await arkiv_document_page(session, s.company_id, "in", ["receipt"], None, limit=1000)) == 8


class TestArkivDocumentTypeCounts:
  async def test_counts_every_folder_by_type_and_booked_for_the_year(self, session: AsyncSession) -> None:
    s = await seed_company(session)

    year_2025 = await insert_fiscal_period(session, s.user_id, s.company_id, period_start=date(2025, 1, 1), period_end=date(2025, 12, 31), name="2025")
    entry = await insert_posted_journal_entry(session, s, voucher_number=1, entry_date=date(2025, 6, 10), fiscal_period_id=year_2025)
    await doc(session, s, doc_type="receipt")
    await doc(session, s, doc_type="receipt")
    await doc(session, s)
    await doc(session, s, journal_entry_id=entry)
    classified = await doc(session, s, journal_entry_id=entry)
    await classify(session, s, classified, "receipt")

    def as_set(rows: list[dict[str, Any]]) -> set[tuple[Any, ...]]:
      return {(r["doc_type"], r["booked"], r["n"]) for r in rows}

    assert as_set(await arkiv_document_type_counts(session, s.company_id)) == {("receipt", False, 2), (None, False, 1), (None, True, 1), ("receipt", True, 1)}
    assert as_set(await arkiv_document_type_counts(session, s.company_id, 2025)) == {(None, True, 1), ("receipt", True, 1)}
    assert as_set(await arkiv_document_type_counts(session, s.company_id, 2026)) == {("receipt", False, 2), (None, False, 1)}


async def insert_invoice(session: AsyncSession, s: Seeded) -> UUID:
  invoice_id = uuid4()
  await session.execute(
    text("""INSERT INTO invoices (id, user_id, company_id, invoice_number, invoice_date, due_date, status)
            VALUES (:id, :u, :c, :n, '2026-06-15', '2026-07-15', 'draft')"""),
    {"id": invoice_id, "u": s.user_id, "c": s.company_id, "n": f"F-{uuid4().hex[:6]}"},
  )
  return invoice_id


async def insert_delivery(session: AsyncSession, s: Seeded, invoice_id: UUID, *, status: str, sent_at: datetime | None, document_id: UUID | None) -> None:
  await session.execute(
    text("""
      INSERT INTO invoice_deliveries
        (company_id, user_id, invoice_id, channel, status, to_addresses, subject, body_text, body_html, document_attachment_id,
         attachment_filename, attachment_content_type, attachment_sha256, sent_at, failed_at)
      VALUES (:c, :u, :i, 'email', :status, ARRAY['kund@example.se'], 'Faktura', 'Hej', '<p>Hej</p>', :d,
              'faktura.pdf', 'application/pdf', :sha, :sent_at, :failed_at)
    """),
    {
      "c": s.company_id,
      "u": s.user_id,
      "i": invoice_id,
      "status": status,
      "d": document_id,
      "sha": "a" * 64,
      "sent_at": sent_at,
      "failed_at": datetime(2026, 6, 20, tzinfo=UTC) if status == "failed" else None,
    },
  )


class TestLatestSentInvoiceDeliveryDocument:
  async def test_returns_the_document_of_the_latest_sent_delivery(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    invoice = await insert_invoice(session, s)
    first, latest = await doc(session, s), await doc(session, s)
    assert await latest_sent_invoice_delivery_document(session, s.user_id, s.company_id, invoice) is None
    await insert_delivery(session, s, invoice, status="sent", sent_at=datetime(2026, 6, 16, tzinfo=UTC), document_id=first)
    await insert_delivery(session, s, invoice, status="sent", sent_at=datetime(2026, 6, 18, tzinfo=UTC), document_id=latest)
    await insert_delivery(session, s, invoice, status="failed", sent_at=None, document_id=None)
    assert await latest_sent_invoice_delivery_document(session, s.user_id, s.company_id, invoice) == latest

  async def test_refuses_a_caller_who_is_not_a_member_with_42501(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    invoice = await insert_invoice(session, s)
    stranger = await insert_user(session)
    with pytest.raises(RpcError, match="^not authorized to find delivered invoice document$") as caught:
      await latest_sent_invoice_delivery_document(session, stranger, s.company_id, invoice)
    assert caught.value.sqlstate == "42501"
