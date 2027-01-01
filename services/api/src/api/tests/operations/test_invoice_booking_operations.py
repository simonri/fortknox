"""The invoice booking operations run the deferred "Bokför" services (port of src/lib/operations/__tests__/invoice-booking-title.test.ts;
the runs are Python-only: Accounted tests them through its v1 doors and MCP tools)."""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.common.format import format_amount
from api.models.user import User
from api.operations.invoice_booking import INVOICES_BOOK, INVOICES_BULK_BOOK, SUPPLIER_INVOICES_BOOK, book_supplier_invoice_title
from api.tests.banking.categorize_fakes import set_settings
from api.tests.fixtures.pg import insert_fiscal_period
from api.tests.invoicing.test_book_route import INVOICE_ID, journal_entry_id, seed
from api.tests.operations.door import Door
from api.tests.parties.conftest import company
from api.tests.purchasing.si_fakes import insert_si, put
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

__all__ = ["company"]

PREVIEW: dict[str, Any] = {
  "supplier_invoice_id": "11111111-1111-4111-8111-111111111111",
  "supplier_invoice_number": "55012",
  "supplier_name": "Leverantören AB",
  "total": 6250,
  "currency": "SEK",
}


class TestBookSupplierInvoiceTitle:
  def test_names_the_invoice_number_the_supplier_and_the_amount_in_sv_se_format(self) -> None:
    assert book_supplier_invoice_title(PREVIEW) == f"Bokför leverantörsfaktura 55012 (Leverantören AB, {format_amount(6250)} SEK)"
    assert book_supplier_invoice_title({**PREVIEW, "currency": "EUR"}) == f"Bokför leverantörsfaktura 55012 (Leverantören AB, {format_amount(6250)} EUR)"

  def test_is_what_the_staged_operation_is_titled_with_from_the_dry_run_preview(self) -> None:
    assert SUPPLIER_INVOICES_BOOK.mcp is not None and SUPPLIER_INVOICES_BOOK.mcp.stage is not None
    title = SUPPLIER_INVOICES_BOOK.mcp.stage.title({"supplier_invoice_id": PREVIEW["supplier_invoice_id"]}, PREVIEW)
    assert title == book_supplier_invoice_title(PREVIEW)

  def test_leaves_out_what_the_preview_lacks_instead_of_guessing(self) -> None:
    assert book_supplier_invoice_title(None) == "Bokför leverantörsfaktura"
    assert book_supplier_invoice_title({"supplier_invoice_number": "55012"}) == "Bokför leverantörsfaktura 55012"
    assert book_supplier_invoice_title({"supplier_name": "Leverantören AB", "total": "x"}) == "Bokför leverantörsfaktura (Leverantören AB)"


async def entries(session: AsyncSession, company: UUID) -> int:
  count: int = (await session.execute(text("SELECT count(*) FROM journal_entries WHERE company_id = :c"), {"c": company})).scalar_one()
  return count


@pytest.mark.asyncio
class TestCustomerInvoices:
  async def test_book_posts_the_verifikat_and_a_dry_run_writes_nothing(self, session: AsyncSession, company: UUID, user: User) -> None:
    await seed(session, company, user)
    door, body = Door(session, company, user.id), {"invoice_id": str(INVOICE_ID)}
    dry = await door.call(INVOICES_BOOK, body, dry_run=True)
    assert (dry.ok, dry.dry_run, await entries(session, company)) == (True, True, 0)

    booked = await door.call(INVOICES_BOOK, body)
    assert booked.ok, booked
    assert booked.data["journal_entry_id"] == str(await journal_entry_id(session))
    assert (booked.data["invoice"]["id"], booked.data["invoice"]["invoice_number"]) == (str(INVOICE_ID), "1001")
    assert (await door.call(INVOICES_BOOK, body)).code == "INVOICE_BOOK_ALREADY_BOOKED"

  async def test_bulk_book_answers_what_was_booked_and_what_was_not(self, session: AsyncSession, company: UUID, user: User) -> None:
    await seed(session, company, user)
    unknown = str(uuid4())
    outcome = await Door(session, company, user.id).call(INVOICES_BULK_BOOK, {"invoice_ids": [str(INVOICE_ID), unknown]})
    assert outcome.ok, outcome
    assert await journal_entry_id(session) is not None
    assert str(INVOICE_ID) in str(outcome.data) and unknown in str(outcome.data)


@pytest.mark.asyncio
class TestSupplierInvoices:
  async def test_book_posts_the_registration_and_a_dry_run_writes_nothing(self, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_fiscal_period(session, user.id, company)
    await set_settings(session, company, accounting_method="accrual")
    invoice = await insert_si(session, company, user.id, invoice_date=date(2026, 6, 1), due_date=date(2026, 7, 1))
    await put(
      session,
      "supplier_invoice_items",
      {
        "supplier_invoice_id": invoice,
        "sort_order": 0,
        "description": "Konsult",
        "quantity": 1,
        "unit_price": 10000,
        "line_total": 10000,
        "account_number": "6550",
        "vat_rate": 0.25,
        "vat_amount": 2500,
      },
    )
    door, body = Door(session, company, user.id), {"supplier_invoice_id": invoice}
    dry = await door.call(SUPPLIER_INVOICES_BOOK, body, dry_run=True)
    assert (dry.ok, dry.dry_run, await entries(session, company)) == (True, True, 0), dry
    assert dry.preview is not None
    assert "LF-001" in book_supplier_invoice_title(dry.preview)

    booked = await door.call(SUPPLIER_INVOICES_BOOK, body)
    assert booked.ok, booked
    lines = await session.execute(
      text("SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines WHERE journal_entry_id = :e ORDER BY account_number"),
      {"e": booked.data["journal_entry_id"]},
    )
    assert [(row.account_number, int(row.debit_amount), int(row.credit_amount)) for row in lines] == [("2440", 0, 12500), ("2641", 2500, 0), ("6550", 10000, 0)]
    assert booked.data["supplier_invoice"]["id"] == invoice
    assert (await door.call(SUPPLIER_INVOICES_BOOK, body)).code == "SI_BOOK_ALREADY_BOOKED"
