"""Port of tests/pg/sie-undo-releases-invoice-links.pg.test.ts (20261119020000_sie_undo_releases_invoice_links): an undone
SIE import releases the invoices booked on its verifikat (crm#2010).

- a plain undo clears invoices.journal_entry_id and the supplier invoice's registration_journal_entry_id and
  payment_journal_entry_id where they name a verifikat the undo reversed, and changes nothing else on the invoice;
- a replacement (replace_sie_import_job) keeps them: its successor brings the same verifikat back, and the link moves to
  the live copy.

needs_stub: the job protocol and undo_sie_import_chunk are import_export's (python_service RPCs, PortStubs in
api.sie.service); wave 7 runs it.
"""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.sie import service as sie
from api.tests.bookkeeping.sie_jobs import SieJob
from api.tests.fixtures.pg import Seeded, insert_company, insert_company_member, insert_fiscal_period, insert_user
from api.tests.invoicing.conftest import insert_customer, insert_invoice
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [pytest.mark.asyncio, pytest.mark.needs_stub("api.sie.service.start_sie_import_job, api.sie.service.request_sie_import_undo")]


def job_manifest(filename: str = "synthetic-2024.se") -> dict[str, Any]:
  return {
    "input": {"filename": filename, "options": {}, "mappings": [], "fiscalYear": {"start": "2024-01-01", "end": "2024-12-31"}},
    "file_storage_path": filename,
  }


async def seed_2024(session: AsyncSession) -> SieJob:
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id, name="Synthetic SIE AB")
  await insert_company_member(session, company_id, user_id, "owner")
  period_id = await insert_fiscal_period(session, user_id, company_id, name="2024", period_start=date(2024, 1, 1), period_end=date(2024, 12, 31))
  accounts = (uuid4(), uuid4())
  for account_id, number, account_type, account_class, balance in (
    (accounts[0], "1930", "asset", 1, "debit"),
    (accounts[1], "3001", "revenue", 3, "credit"),
  ):
    await session.execute(
      text("""
        INSERT INTO chart_of_accounts (id, company_id, user_id, account_number, account_name, account_type, account_class, normal_balance)
        VALUES (:id, :c, :u, :number, 'Synthetic account', :type, :class, :balance)
      """),
      {"id": account_id, "c": company_id, "u": user_id, "number": number, "type": account_type, "class": account_class, "balance": balance},
    )
  return SieJob(session, Seeded(user_id, company_id, period_id), accounts, worker=uuid4(), id=uuid4())


async def import_year(session: AsyncSession) -> SieJob:
  """A completed 2024 import with two vouchers."""
  job = await seed_2024(session)
  await job.start("d" * 64, job_manifest())
  await job.claimed()
  vouchers = [{**job.voucher(ordinal, "A", ordinal + 1), "date": day} for ordinal, day in enumerate(("2024-03-04", "2024-06-30"))]
  await job.prepare([vouchers], job_manifest())
  await job.commit_chunk(0)
  await sie.complete_sie_import_job(
    session, job.s.company_id, job.id, job.worker, job.attempt, {"success": True, "journalEntriesCreated": 2, "warnings": []}, {}
  )
  return job


async def imported_entries(job: SieJob) -> tuple[UUID, UUID]:
  rows = await job.session.execute(text("SELECT id FROM journal_entries WHERE import_batch_id = :id ORDER BY source_ordinal"), {"id": job.id})
  first, second = rows.scalars()
  return first, second


async def link_invoices(session: AsyncSession, s: Seeded, first: UUID, second: UUID) -> tuple[UUID, UUID]:
  """A customer invoice booked on the import's first verifikat, and a supplier invoice registered on the second and paid on
  the first, as the migration linker leaves them."""
  invoice_id = await insert_invoice(
    session,
    s.company_id,
    s.user_id,
    status="sent",
    invoice_number="SYN-1",
    customer_id=await insert_customer(session, s.company_id, s.user_id, "Synthetic customer", customer_type="swedish_business", country="SE"),
    invoice_date=date(2024, 3, 4),
    due_date=date(2024, 4, 3),
    subtotal=100,
    vat_amount=0,
    total=100,
    paid_amount=0,
    remaining_amount=100,
    journal_entry_id=first,
  )
  supplier_id, supplier_invoice_id = uuid4(), uuid4()
  await session.execute(
    text("""
      INSERT INTO suppliers (id, user_id, company_id, name, supplier_type, country)
      VALUES (:id, :u, :c, 'Synthetic supplier', 'swedish_business', 'SE')
    """),
    {"id": supplier_id, "u": s.user_id, "c": s.company_id},
  )
  await session.execute(
    text("""
      INSERT INTO supplier_invoices (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date,
                                     received_date, status, currency, subtotal, vat_amount, total, paid_amount, remaining_amount, vat_treatment,
                                     reverse_charge, is_credit_note, registration_journal_entry_id, payment_journal_entry_id)
      VALUES (:id, :u, :c, :supplier, 1, 'SYN-S1', '2024-06-30', '2024-07-30', '2024-06-30', 'paid', 'SEK', 100, 0, 100, 100, 0, 'standard_25',
              false, false, :registration, :payment)
    """),
    {"id": supplier_invoice_id, "u": s.user_id, "c": s.company_id, "supplier": supplier_id, "registration": second, "payment": first},
  )
  return invoice_id, supplier_invoice_id


async def invoice_links(session: AsyncSession, invoice_id: UUID, supplier_invoice_id: UUID) -> tuple[tuple[Any, ...], tuple[Any, ...]]:
  """The invoice's (status, booking verifikat) and the supplier invoice's (status, registration, payment verifikat)."""
  invoice = await session.execute(text("SELECT status, journal_entry_id FROM invoices WHERE id = :id"), {"id": invoice_id})
  supplier_invoice = await session.execute(
    text("SELECT status, registration_journal_entry_id, payment_journal_entry_id FROM supplier_invoices WHERE id = :id"), {"id": supplier_invoice_id}
  )
  return tuple(invoice.one()), tuple(supplier_invoice.one())


async def undo_chunk(job: SieJob) -> dict[str, Any] | None:
  return await sie.undo_sie_import_chunk(job.session, job.s.company_id, str(job.id), str(job.worker), job.attempt)


class TestSieImportUndoTheInvoiceRegisterFollowsTheStorno:
  async def test_a_plain_undo_releases_the_invoice_and_supplier_invoice_links_to_the_reversed_verifikat_and_nothing_else(self, session: AsyncSession) -> None:
    job = await import_year(session)
    invoices = await link_invoices(session, job.s, *await imported_entries(job))
    await sie.request_sie_import_undo(session, job.s.company_id, job.id, job.s.user_id)
    await job.claimed()
    assert await undo_chunk(job) == {"reversed": 2, "done": False}

    assert await invoice_links(session, *invoices) == (("sent", None), ("paid", None, None))

  async def test_a_replacement_keeps_the_links_its_successor_brings_the_verifikat_back(self, session: AsyncSession) -> None:
    job = await import_year(session)
    first, second = await imported_entries(job)
    invoices = await link_invoices(session, job.s, first, second)
    await sie.replace_sie_import_job(
      session, job.s.company_id, job.s.user_id, job.s.fiscal_period_id, "corrected-2024.se", "e" * 64, job_manifest("corrected-2024.se"), job.id
    )
    await job.claimed()
    assert await undo_chunk(job) == {"reversed": 2, "done": False}

    assert await invoice_links(session, *invoices) == (("sent", first), ("paid", second, first))
