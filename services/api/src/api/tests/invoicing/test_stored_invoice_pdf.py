"""render_stored_invoice_pdf (src/lib/invoices/stored-invoice-pdf.ts). The TS has no suite of its own: its doors (the v1
download, gnubok_get_invoice_pdf) mock it. The rows are real and the template is `render_spy`."""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
import structlog
from api.invoices.stored_invoice_pdf import StoredInvoicePdf, StoredInvoicePdfRefused, render_stored_invoice_pdf
from api.models.user import User
from api.public_v1.invoice_columns import INVOICE_PDF_COLUMNS
from api.tests.invoicing.conftest import RenderSpy, insert_customer, insert_invoice, upsert_settings
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

log: Any = structlog.get_logger("test")


async def seed(session: AsyncSession, company: UUID, user: User, **invoice: Any) -> str:
  await upsert_settings(session, company, user.id, company_name="Säljare AB", bankgiro="123-4567")
  if "customer_id" not in invoice:
    invoice["customer_id"] = await insert_customer(session, company, user.id, "Kund AB")
  values = {"status": "sent", "invoice_number": "2621", "invoice_date": date(2026, 7, 21), **invoice}
  return str(await insert_invoice(session, company, user.id, **values))


async def refused(session: AsyncSession, company: UUID, invoice_id: str) -> StoredInvoicePdfRefused:
  result = await render_stored_invoice_pdf(session, company, invoice_id, log)
  assert isinstance(result, StoredInvoicePdfRefused)
  return result


@pytest.mark.asyncio
class TestRenderStoredInvoicePdf:
  async def test_renders_the_invoice_with_its_customer_and_items_in_their_order(
    self, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
  ) -> None:
    invoice_id = await seed(session, company, user)
    for order, description in ((2, "andra"), (1, "första")):
      await session.execute(
        text("""
          INSERT INTO invoice_items (invoice_id, description, quantity, unit, unit_price, line_total, sort_order)
          VALUES (:i, :d, 1, 'st', 100, 100, :o)
        """),
        {"i": UUID(invoice_id), "d": description, "o": order},
      )
    result = await render_stored_invoice_pdf(session, company, invoice_id, log)
    assert isinstance(result, StoredInvoicePdf)
    assert result.buffer == b"pdf-bytes"
    assert result.filename == "Säljare AB x Kund AB Faktura nr 2621 20260721.pdf"
    assert result.invoice["id"] == invoice_id
    assert [item["description"] for item in render_spy.last.items] == ["första", "andra"]
    assert render_spy.last.customer["name"] == "Kund AB"

  async def test_a_credit_note_names_the_invoice_it_credits(self, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy) -> None:
    original = await seed(session, company, user)
    credit = await seed(session, company, user, invoice_number="2622", credited_invoice_id=UUID(original))
    result = await render_stored_invoice_pdf(session, company, credit, log)
    assert isinstance(result, StoredInvoicePdf)
    assert "Kreditfaktura nr 2622" in result.filename
    assert render_spy.last.original_invoice_number == "2621"

  async def test_an_invoice_of_another_company_is_not_found(self, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy) -> None:
    invoice_id = await seed(session, company, user)
    result = await refused(session, uuid4(), invoice_id)
    assert (result.code, result.details) == ("NOT_FOUND", {"resource": "invoice"})

  async def test_an_id_the_database_cannot_read_is_a_database_error(self, session: AsyncSession, company: UUID) -> None:
    result = await refused(session, company, "351")
    assert result.code == "DB_ERROR"
    assert result.error is not None

  async def test_refuses_an_invoice_without_a_customer(self, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy) -> None:
    assert (await refused(session, company, await seed(session, company, user, customer_id=None))).code == "INVOICE_CUSTOMER_MISSING"
    assert render_spy.calls == []

  async def test_refuses_without_company_settings(self, session: AsyncSession, company: UUID, user: User) -> None:
    invoice_id = await seed(session, company, user)
    await session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": company})
    assert (await refused(session, company, invoice_id)).code == "INVOICE_SEND_COMPANY_SETTINGS_MISSING"

  async def test_refuses_a_foreign_invoice_with_no_account_to_pay_to(self, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy) -> None:
    invoice_id = await seed(session, company, user, currency="EUR")
    await upsert_settings(session, company, user.id, invoice_payment_accounts="{}")
    result = await refused(session, company, invoice_id)
    assert (result.code, result.details) == ("INVOICE_SEND_PAYMENT_ACCOUNT_MISSING", {"currency": "EUR"})
    assert render_spy.calls == []

  async def test_a_failed_render_answers_its_own_code(self, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy) -> None:
    render_spy.fail = RuntimeError("font")
    assert (await refused(session, company, await seed(session, company, user))).code == "INVOICE_PDF_RENDER_FAILED"


def test_the_pdf_projection_is_the_v1_routes() -> None:
  """Owner value of public_api.api.11, pinned to src/lib/api/v1/invoice-columns.ts INVOICE_PDF_COLUMNS (RULINGS 1)."""
  assert (
    [column.strip() for column in INVOICE_PDF_COLUMNS.split(",")]
    == """
    id invoice_number customer_id invoice_date due_date delivery_date status document_type currency subtotal vat_amount
    total ore_rounding vat_treatment vat_rate moms_ruta reverse_charge_text your_reference our_reference invoice_marking
    notes credited_invoice_id paid_amount remaining_amount deduction_total deduction_personnummer_last4
    payment_cash_account_id payment_details qr_mode payment_link_url
  """.split()
  )
