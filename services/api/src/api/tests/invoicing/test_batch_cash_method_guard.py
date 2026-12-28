"""Port of src/lib/invoices/__tests__/batch-cash-method-guard.test.ts (7 cases): findCashMethodUnbookedAllocations
against real rows. The TS's queued `{ data: null, error }` is a read the database refuses (failing_reads)."""

from collections.abc import Mapping, Sequence
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.auth.read_in_slices import ID_READ_CHUNK
from api.companies.accounting_method import AccountingMethodUnavailableError
from api.invoices import batch_cash_method_guard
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


async def test_refuses_a_missing_settings_row_instead_of_reading_it_as_accrual(session: AsyncSession, company: UUID, user: User) -> None:
  # accounted#58: a missing row used to read as faktureringsmetoden and let a kontantmetod batch clear 1510 for invoices
  # never booked.
  await session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": company})
  unbooked = await insert_invoice(session, company, user.id, status="sent", invoice_number="231")
  result = await find_cash_method_unbooked_allocations(session, company, [{"kind": "customer_invoice", "invoice_id": str(unbooked)}])
  assert result["ok"] is False
  assert isinstance(result["error"], AccountingMethodUnavailableError)
  assert result["error"].code == "SETTINGS_ACCOUNTING_METHOD_MISSING"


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
  assert isinstance(result["error"], AccountingMethodUnavailableError)
  assert result["error"].code == "SETTINGS_ACCOUNTING_METHOD_UNREADABLE"


async def test_surfaces_an_invoice_lookup_error_so_callers_fail_closed(
  session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  await upsert_settings(session, company, user.id, accounting_method="cash")
  unbooked = await insert_invoice(session, company, user.id, status="sent", invoice_number="231")
  with failing_reads(session, monkeypatch, "invoices"):
    result = await find_cash_method_unbooked_allocations(session, company, [{"kind": "customer_invoice", "invoice_id": str(unbooked)}])
  assert result["ok"] is False
  assert isinstance(result["error"], DBAPIError)


async def test_reads_a_batch_larger_than_one_slice_in_slices_and_still_flags_every_unbooked_invoice(
  session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  await upsert_settings(session, company, user.id, accounting_method="cash")
  ids = [str(uuid4()) for _ in range(150)]
  slices: list[int] = []

  async def rows(_session: AsyncSession, _sql: str, params: Mapping[str, Any]) -> Sequence[dict[str, Any]]:
    slices.append(len(params["ids"]))
    return [{"id": id_, "invoice_number": str(i), "journal_entry_id": None} for i, id_ in enumerate(params["ids"])]

  monkeypatch.setattr(batch_cash_method_guard, "_rows", rows)
  result = await find_cash_method_unbooked_allocations(session, company, [{"kind": "customer_invoice", "invoice_id": id_} for id_ in ids])
  assert result["ok"] is True
  assert [u["id"] for u in result["unbooked"]] == ids
  assert slices == [ID_READ_CHUNK, 50]
