"""Port of src/lib/invoices/__tests__/batch-cash-method-guard.test.ts (6 cases): findCashMethodUnbookedAllocations
against real rows. The TS's queued `{ data: null, error }` is a read the database refuses (failing_reads)."""

from uuid import UUID

import pytest
from api.invoices.batch_cash_method_guard import find_cash_method_unbooked_allocations
from api.models.user import User
from api.tests.banking.match_fakes import insert_supplier_invoice
from api.tests.banking.session_sharing_world import failing_reads
from api.tests.invoicing.conftest import insert_draft_entry, insert_invoice, upsert_settings
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def test_returns_nothing_under_faktureringsmetoden_without_reading_invoices(
  session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  await upsert_settings(session, company, user.id, accounting_method="accrual")
  unbooked = await insert_invoice(session, company, user.id, status="sent", invoice_number="231")
  with failing_reads(session, monkeypatch, "invoices") as refused:
    result = await find_cash_method_unbooked_allocations(session, company, [{"kind": "customer_invoice", "invoice_id": str(unbooked)}])
  assert result == {"ok": True, "unbooked": []}
  assert refused == []


async def test_treats_a_missing_settings_row_as_accrual(session: AsyncSession, company: UUID, user: User) -> None:
  unbooked = await insert_invoice(session, company, user.id, status="sent", invoice_number="231")
  result = await find_cash_method_unbooked_allocations(session, company, [{"kind": "customer_invoice", "invoice_id": str(unbooked)}])
  assert result == {"ok": True, "unbooked": []}


async def test_flags_only_the_customer_invoices_with_no_booking_under_kontantmetoden(session: AsyncSession, company: UUID, user: User) -> None:
  await upsert_settings(session, company, user.id, accounting_method="cash")
  # Booked at issue before a switch to kontantmetoden: 1510 holds a receivable, so the clearing entry is still correct.
  booked = await insert_invoice(session, company, user.id, status="sent", invoice_number="100")
  entry = await insert_draft_entry(session, company, user.id, source_id=booked)
  await session.execute(text("UPDATE invoices SET journal_entry_id = :j WHERE id = :i"), {"j": entry, "i": booked})
  unbooked = await insert_invoice(session, company, user.id, status="sent", invoice_number="231")

  result = await find_cash_method_unbooked_allocations(
    session, company, [{"kind": "customer_invoice", "invoice_id": str(booked)}, {"kind": "customer_invoice", "invoice_id": str(unbooked)}]
  )

  assert result == {"ok": True, "unbooked": [{"kind": "customer_invoice", "id": str(unbooked), "invoice_number": "231"}]}


async def test_flags_supplier_invoices_with_no_registration_voucher_under_kontantmetoden(session: AsyncSession, company: UUID, user: User) -> None:
  await upsert_settings(session, company, user.id, accounting_method="cash")
  si_unbooked = await insert_supplier_invoice(session, company, user.id, supplier_invoice_number="F-9")
  si_booked = await insert_supplier_invoice(session, company, user.id, supplier_invoice_number="F-10")
  entry = await insert_draft_entry(session, company, user.id, source_id=si_booked)
  await session.execute(text("UPDATE supplier_invoices SET registration_journal_entry_id = :j WHERE id = :i"), {"j": entry, "i": si_booked})

  result = await find_cash_method_unbooked_allocations(
    session,
    company,
    [{"kind": "supplier_invoice", "supplier_invoice_id": str(si_unbooked)}, {"kind": "supplier_invoice", "supplier_invoice_id": str(si_booked)}],
  )

  assert result == {"ok": True, "unbooked": [{"kind": "supplier_invoice", "id": str(si_unbooked), "invoice_number": "F-9"}]}


async def test_surfaces_a_settings_lookup_error_so_callers_fail_closed(
  session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  unbooked = await insert_invoice(session, company, user.id, status="sent", invoice_number="231")
  with failing_reads(session, monkeypatch, "company_settings"):
    result = await find_cash_method_unbooked_allocations(session, company, [{"kind": "customer_invoice", "invoice_id": str(unbooked)}])
  assert result["ok"] is False
  assert isinstance(result["error"], DBAPIError)


async def test_surfaces_an_invoice_lookup_error_so_callers_fail_closed(
  session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  await upsert_settings(session, company, user.id, accounting_method="cash")
  unbooked = await insert_invoice(session, company, user.id, status="sent", invoice_number="231")
  with failing_reads(session, monkeypatch, "invoices"):
    result = await find_cash_method_unbooked_allocations(session, company, [{"kind": "customer_invoice", "invoice_id": str(unbooked)}])
  assert result["ok"] is False
  assert isinstance(result["error"], DBAPIError)
