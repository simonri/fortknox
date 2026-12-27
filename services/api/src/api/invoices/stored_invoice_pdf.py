"""src/lib/invoices/stored-invoice-pdf.ts: render a stored invoice as its PDF, the one loader behind the v1 download (GET
/api/v1/companies/{companyId}/invoices/{id}/pdf) and the agent's gnubok_get_invoice_pdf (crm#1593). It reads the invoice
with its customer and items, the company settings and a credit note's original number, and renders through
render_invoice_pdf_buffer, so both surfaces print the same document as the dashboard download.

A fresh render reads today's rows. For an invoice Fortknox emailed, the file the customer received is the archived
delivery (api.invoices.archived_invoice_pdf); callers that can serve that copy do so first and come here only for a
re-render.
"""

from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt
from api.bookkeeping.rows import pg_row
from api.common.port_stub import PortStub
from api.invoices.invoice_customer import invoice_lacks_customer
from api.invoices.payment_accounts import has_required_invoice_payment_account, invoice_requires_payment_account
from api.invoices.pdf_filename import invoice_pdf_filename
from api.invoices.render_invoice_pdf import render_invoice_pdf_buffer
from api.invoices.rows import CUSTOMER_JSON, ITEMS_JSON
from api.public_v1.invoice_columns import INVOICE_PDF_COLUMNS

# The ciphertext is fetched here, for the render only: the template derives the masked personnummer (YYYYMMDD-XXXX) in the
# deduction box from it. It is deliberately not part of INVOICE_PDF_COLUMNS, which pins what the API projects; nothing that
# calls this echoes the row.
_PDF_FETCH_SELECT = f"{INVOICE_PDF_COLUMNS}, deduction_personnummer_encrypted, {CUSTOMER_JSON} AS customer, {ITEMS_JSON} AS items"

type StoredInvoicePdfRefusal = Literal[
  "NOT_FOUND",
  "INVOICE_CUSTOMER_MISSING",
  "INVOICE_SEND_COMPANY_SETTINGS_MISSING",
  "INVOICE_SEND_PAYMENT_ACCOUNT_MISSING",
  "INVOICE_PDF_RENDER_FAILED",
  "DB_ERROR",
]


@dataclass(frozen=True, slots=True)
class StoredInvoicePdf:
  buffer: bytes
  filename: str
  invoice: dict[str, Any]


@dataclass(frozen=True, slots=True)
class StoredInvoicePdfRefused:
  code: StoredInvoicePdfRefusal
  details: dict[str, Any] | None = None
  error: BaseException | None = None
  """DB_ERROR only: the invoice read itself failed, and the caller maps the database error."""


async def render_stored_invoice_pdf(session: AsyncSession, company_id: UUID | str, invoice_id: str, log: Any) -> StoredInvoicePdf | StoredInvoicePdfRefused:
  context = {"invoiceId": invoice_id, "companyId": str(company_id)}
  company_param = {"c": str(company_id)}
  read = await attempt(
    session,
    f"SELECT {_PDF_FETCH_SELECT} FROM invoices i WHERE i.id = CAST(CAST(:id AS text) AS uuid) AND i.company_id = CAST(:c AS uuid)",
    {"id": invoice_id, **company_param},
  )
  if read.error is not None:
    return StoredInvoicePdfRefused("DB_ERROR", error=read.error)
  if read.first is None:
    log.warning("invoice pdf: not found", **context)
    return StoredInvoicePdfRefused("NOT_FOUND", {"resource": "invoice"})
  invoice = pg_row(read.first)

  # No buyer to print (customer deleted, crm#263): refuse instead of a render that raises on the missing customer.
  if invoice_lacks_customer(invoice):
    return StoredInvoicePdfRefused("INVOICE_CUSTOMER_MISSING")

  # company_settings is required by the PDF template (header, bank info, entity-type-driven layout).
  settings = await attempt(session, "SELECT * FROM company_settings WHERE company_id = CAST(:c AS uuid)", company_param)
  if settings.error is not None or settings.first is None:
    log.warning("invoice pdf: company settings missing", **context)
    return StoredInvoicePdfRefused("INVOICE_SEND_COMPANY_SETTINGS_MISSING")
  company = pg_row(settings.first)

  if not has_required_invoice_payment_account(company, invoice):
    return StoredInvoicePdfRefused("INVOICE_SEND_PAYMENT_ACCOUNT_MISSING", {"currency": invoice.get("currency")})

  items = sorted(invoice.get("items") or [], key=lambda item: item.get("sort_order") or 0)

  # Credit-note back-reference per ML 17 kap 22-23 §. Best effort: when the original invoice cannot be read, the template
  # leaves the back-reference out.
  original_invoice_number: str | None = None
  if invoice.get("credited_invoice_id"):
    original = await attempt(
      session,
      "SELECT invoice_number FROM invoices WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
      {"id": invoice["credited_invoice_id"], **company_param},
    )
    if original.first is not None:
      original_invoice_number = original.first["invoice_number"]

  try:
    # Same render path, so the same QR code, as the dashboard download and the sent file.
    rendered = await render_invoice_pdf_buffer(
      invoice=invoice,
      customer=invoice["customer"],
      items=items,
      company=company,
      original_invoice_number=original_invoice_number,
      payment_account_required=invoice_requires_payment_account(invoice),
    )
  except PortStub:
    raise
  except Exception as err:
    log.exception("invoice pdf: render failed", error=str(err), **context)
    return StoredInvoicePdfRefused("INVOICE_PDF_RENDER_FAILED")

  filename = invoice_pdf_filename(
    company_name=company.get("company_name"),
    customer_name=invoice["customer"].get("name"),
    invoice_number=invoice.get("invoice_number"),
    invoice_id=invoice_id,
    invoice_date=invoice.get("invoice_date"),
    document_type=invoice.get("document_type"),
    is_credit_note=bool(invoice.get("credited_invoice_id")),
  )
  return StoredInvoicePdf(rendered.buffer, filename, invoice)
