"""Port of src/lib/supplier-invoices/__tests__/create.test.ts (5): the dry-run path of createSupplierInvoice. Every check
runs and the result is the row that would be written, but no ankomstnummer is drawn and nothing is written or booked.

The TS answered each table from a queue and asserted no write method and no RPC was called; here the supplier and the
settings are rows, the registration entry, the claims writer and the arrival-number draw are `Seams` (si_fakes) that
record their calls, and "nothing written" is also read back from the tables.
"""

from typing import Any
from uuid import UUID

import pytest
import structlog
from api.supplier_invoices import create as create_service
from api.tests.purchasing.si_fakes import VALID_UUID, Seams, seams, stub_registration
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio
__all__ = ["seams"]

SUPPLIER_ID = VALID_UUID
log = structlog.get_logger("test")


def body(**overrides: Any) -> dict[str, Any]:
  return {
    "supplier_id": SUPPLIER_ID,
    "supplier_invoice_number": "LF-DRY",
    "invoice_date": "2024-06-01",
    "due_date": "2024-07-01",
    "items": [{"description": "Material", "amount": 1000, "account_number": "4010", "vat_rate": 0.25}],
    **overrides,
  }


async def dry_run(session: AsyncSession, company: UUID, s: Seams, payload: dict[str, Any]) -> create_service.CreateSupplierInvoiceResult:
  return await create_service.create_supplier_invoice(session, company, s.user.id, log, payload, dry_run=True)


async def expect_nothing_written(session: AsyncSession, company: UUID, s: Seams) -> None:
  # No get_next_arrival_number draw, no verifikat, no claim, no row.
  assert s.arrival_calls == 0
  assert s.entry_calls == []
  assert s.claim_calls == []
  for table in ("supplier_invoices", "journal_entries", "expense_claims"):
    count = (await session.execute(text(f"SELECT count(*) FROM {table} WHERE company_id = :c"), {"c": company})).scalar_one()
    assert count == 0, table
  arrival = (await session.execute(text("SELECT next_arrival_number FROM company_settings WHERE company_id = :c"), {"c": company})).scalar_one()
  assert arrival == 7


class TestCreateSupplierInvoiceDryRun:
  async def test_returns_the_preview_under_faktureringsmetoden_and_writes_nothing(self, session: AsyncSession, company: UUID, seams: Seams) -> None:
    await stub_registration(session, company, seams.user, settings={"accounting_method": "accrual", "vat_registered": True}, arrival=7)

    result = await dry_run(session, company, seams, body())

    assert result.ok is True
    assert result.dry_run is True and result.preview is not None
    expected = {
      "supplier_id": SUPPLIER_ID,
      "supplier_invoice_number": "LF-DRY",
      "status": "registered",
      "currency": "SEK",
      "vat_treatment": "standard_25",
      "reverse_charge": False,
      "subtotal": 1000,
      "vat_amount": 250,
      "total": 1250,
      "total_sek": 1250,
      "remaining_amount": 1250,
      "would_create_registration_journal_entry": True,
    }
    assert {k: result.preview[k] for k in expected} == expected
    assert len(result.preview["items"]) == 1
    line = result.preview["items"][0]
    assert (line["account_number"], line["line_total"], line["vat_amount"]) == ("4010", 1000, 250)
    await expect_nothing_written(session, company, seams)

  async def test_would_not_create_a_registration_verifikat_under_kontantmetoden(self, session: AsyncSession, company: UUID, seams: Seams) -> None:
    await stub_registration(session, company, seams.user, settings={"accounting_method": "cash", "vat_registered": True}, arrival=7)

    result = await dry_run(session, company, seams, body())

    assert result.ok and result.dry_run and result.preview is not None
    assert result.preview["would_create_registration_journal_entry"] is False
    await expect_nothing_written(session, company, seams)

  async def test_would_not_create_a_registration_verifikat_when_booking_is_deferred(self, session: AsyncSession, company: UUID, seams: Seams) -> None:
    # #967
    await stub_registration(session, company, seams.user, settings={"accounting_method": "accrual", "defer_invoice_booking": True}, arrival=7)

    result = await dry_run(session, company, seams, body())

    assert result.ok and result.dry_run and result.preview is not None
    assert result.preview["would_create_registration_journal_entry"] is False
    await expect_nothing_written(session, company, seams)

  async def test_a_privately_paid_invoice_would_post_the_utlagg_verifikat_even_under_kontantmetoden(
    self, session: AsyncSession, company: UUID, seams: Seams
  ) -> None:
    # The company is an aktiebolag (make_company's entity_type).
    await stub_registration(session, company, seams.user, settings={"accounting_method": "cash"}, arrival=7)

    result = await dry_run(session, company, seams, body(paid_with_private_funds=True))

    assert result.ok and result.dry_run and result.preview is not None
    expected = {"status": "paid", "paid_with_private_funds": True, "remaining_amount": 0, "would_create_registration_journal_entry": True}
    assert {k: result.preview[k] for k in expected} == expected
    await expect_nothing_written(session, company, seams)

  async def test_surfaces_the_same_period_locked_refusal_a_live_commit_would(self, session: AsyncSession, company: UUID, seams: Seams) -> None:
    await stub_registration(session, company, seams.user, settings={"accounting_method": "accrual", "bookkeeping_locked_through": "2024-12-31"}, arrival=7)

    result = await dry_run(session, company, seams, body())

    assert (result.ok, result.code) == (False, "PERIOD_LOCKED")
    await expect_nothing_written(session, company, seams)
