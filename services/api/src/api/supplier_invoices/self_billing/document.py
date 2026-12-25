"""The document of a stored self-billing invoice: port of src/lib/supplier-invoices/self-billing/document.ts (ported early
by purchasing.api.07). One read behind the dashboard and the v1 download (crm#1367)."""

from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt
from api.bookkeeping.rows import pg_row
from api.supplier_invoices.self_billing.branding import load_self_billing_branding
from api.supplier_invoices.self_billing.render import render_self_billing_pdf, self_billing_pdf_filename
from api.supplier_invoices.self_billing.snapshot import read_self_billing_snapshot

type SelfBillingPdfRefusal = Literal["SI_NOT_FOUND", "SI_SELF_BILL_NOT_SELF_BILLED", "SI_SELF_BILL_DOCUMENT_UNAVAILABLE"]


@dataclass(frozen=True, slots=True)
class SelfBillingPdf:
  buffer: bytes
  filename: str


async def render_stored_self_billing_pdf(session: AsyncSession, company_id: UUID | str, supplier_invoice_id: str) -> SelfBillingPdf | SelfBillingPdfRefusal:
  """Render a self-billing invoice (or its credit note) from the stored row and its frozen snapshot, so the parties, the
  agreement and the clause read as they did when it was issued, whatever has changed on the supplier card or in the
  settings since. The archived copy (the underlag) stays in the document archive."""
  params = {"id": supplier_invoice_id, "c": str(company_id)}
  read = await attempt(
    session,
    """SELECT id, supplier_invoice_number, invoice_date, due_date, delivery_date, currency, subtotal, vat_amount, total, is_credit_note, is_self_billed,
              self_billing_snapshot
         FROM supplier_invoices WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)""",
    params,
  )
  if read.first is None:
    return "SI_NOT_FOUND"
  invoice: dict[str, Any] = pg_row(read.first)
  if not invoice["is_self_billed"]:
    return "SI_SELF_BILL_NOT_SELF_BILLED"
  snapshot = read_self_billing_snapshot(invoice["self_billing_snapshot"])
  if snapshot is None:
    return "SI_SELF_BILL_DOCUMENT_UNAVAILABLE"
  items = await attempt(
    session,
    """SELECT sort_order, description, quantity, unit, unit_price, line_total, vat_rate, vat_amount
         FROM supplier_invoice_items WHERE supplier_invoice_id = CAST(:id AS uuid) ORDER BY sort_order, id""",
    {"id": supplier_invoice_id},
  )
  if items.error is not None:
    return "SI_NOT_FOUND"
  settings = await attempt(
    session,
    "SELECT invoice_primary_color, invoice_accent_color, logo_url, invoice_show_logo FROM company_settings WHERE company_id = CAST(:c AS uuid)",
    {"c": str(company_id)},
  )
  buffer = await render_self_billing_pdf(
    invoice=invoice, items=[pg_row(item) for item in items.rows], snapshot=snapshot, branding=await load_self_billing_branding(settings.first)
  )
  filename = self_billing_pdf_filename(
    number=invoice["supplier_invoice_number"], is_credit_note=invoice["is_credit_note"] is True, seller_name=snapshot["seller"]["name"]
  )
  return SelfBillingPdf(buffer, filename)
