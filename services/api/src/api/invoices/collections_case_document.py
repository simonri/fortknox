"""Port of src/lib/collections/case-document.ts (early, for invoicing.api.16): the invoice PDF that goes to the collections provider
with a handover.

The customer got a document; the provider should see that one. So the archived PDF of the latest successful email send is
preferred, byte for byte. An invoice sent another way (marked sent, Peppol, imported) has no archived send, so its PDF is rendered
once and archived as a system document (no extraction): the case then refers to that archived copy, and a timed-out handover is
retried with exactly the same bytes, which the idempotent call at Connect requires.
"""

import base64
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.document_content import compute_sha256
from api.bookkeeping.document_service import upload_document
from api.bookkeeping.storage_key import download_document_object
from api.invoices.collections_rows import read_row, wire_row
from api.invoices.payment_accounts import invoice_requires_payment_account
from api.invoices.pdf_filename import invoice_pdf_filename
from api.invoices.render_invoice_pdf import render_invoice_pdf_buffer
from api.invoices.rows import select_invoice_with_customer_and_items
from api.mcp.connect_collections_contract import COLLECTIONS_MAX_DOCUMENT_CHARS


@dataclass(frozen=True, slots=True)
class HandoverDocument:
  document_id: str
  filename: str
  sha256: str
  base64: str


class HandoverDocumentError(Exception):
  def __init__(self, code: Literal["COLLECTION_DOCUMENT_UNAVAILABLE", "COLLECTION_DOCUMENT_TOO_LARGE", "COLLECTION_DOCUMENT_CHANGED"], message: str) -> None:
    super().__init__(message)
    self.code = code


def _to_document(document_id: str, filename: str, data: bytes) -> HandoverDocument:
  encoded = base64.b64encode(data).decode("ascii")
  if len(encoded) > COLLECTIONS_MAX_DOCUMENT_CHARS:
    raise HandoverDocumentError("COLLECTION_DOCUMENT_TOO_LARGE", f"invoice PDF is {len(encoded)} base64 characters")
  return HandoverDocument(document_id, filename, compute_sha256(data), encoded)


async def read_archived_document(session: AsyncSession, company_id: Any, document_id: str, expected_sha256: str | None = None) -> HandoverDocument:
  """Read an archived PDF and check it is still the bytes that were recorded."""
  row = await read_row(
    session,
    """SELECT id, storage_path, file_name, sha256_hash FROM document_attachments
       WHERE company_id = CAST(:c AS uuid) AND id = CAST(:i AS uuid)""",
    c=str(company_id),
    i=document_id,
  )
  if row is None:
    raise HandoverDocumentError("COLLECTION_DOCUMENT_UNAVAILABLE", "archived invoice PDF not found")
  found = await download_document_object(row["storage_path"], company_id)
  if found.data is None:
    raise HandoverDocumentError("COLLECTION_DOCUMENT_UNAVAILABLE", f"archived invoice PDF unreadable: {found.error or 'no data'}")
  document = _to_document(row["id"], row["file_name"], found.data)
  if document.sha256 != row["sha256_hash"] or (expected_sha256 and document.sha256 != expected_sha256):
    raise HandoverDocumentError("COLLECTION_DOCUMENT_CHANGED", "archived invoice PDF does not match its recorded hash")
  return document


async def _latest_sent_document_id(session: AsyncSession, company_id: Any, invoice_id: str) -> str | None:
  row = await read_row(
    session,
    """SELECT document_attachment_id FROM invoice_deliveries
       WHERE company_id = CAST(:c AS uuid) AND invoice_id = CAST(:i AS uuid) AND status = 'sent' AND document_attachment_id IS NOT NULL
       ORDER BY sent_at DESC LIMIT 1""",
    c=str(company_id),
    i=invoice_id,
  )
  return row["document_attachment_id"] if row else None


async def _render_and_archive(session: AsyncSession, company_id: Any, invoice_id: str, user_id: str) -> HandoverDocument:
  invoice = await select_invoice_with_customer_and_items(session, invoice_id, company_id)
  company = await read_row(session, "SELECT * FROM company_settings WHERE company_id = CAST(:c AS uuid)", c=str(company_id))
  if invoice is None or company is None or not invoice.get("customer"):
    raise HandoverDocumentError("COLLECTION_DOCUMENT_UNAVAILABLE", "invoice or company settings missing for the PDF")
  customer = invoice["customer"]
  # An issued invoice renders as sent: never stamped as a draft.
  renderable = {**invoice, "status": "sent"}
  # The one render entry point: the same payee, branding and payment QR code as every other surface that prints this invoice.
  rendered = await render_invoice_pdf_buffer(
    invoice=renderable,
    customer=customer,
    items=sorted(invoice.get("items") or [], key=lambda item: item["sort_order"] or 0),
    company=company,
    payment_account_required=invoice_requires_payment_account(renderable),
    payee=renderable.get("payment_details"),
  )
  names = wire_row({key: invoice.get(key) for key in ("id", "invoice_number", "invoice_date", "document_type")})
  filename = invoice_pdf_filename(
    company_name=company["company_name"],
    customer_name=customer.get("name"),
    invoice_number=names["invoice_number"],
    invoice_id=names["id"],
    invoice_date=names["invoice_date"],
    document_type=names["document_type"],
  )
  archived = await upload_document(
    session,
    user_id,
    str(company_id),
    {"name": filename, "buffer": rendered.buffer, "type": "application/pdf"},
    {"upload_source": "system", "extractionOwner": "none"},
  )
  return _to_document(str(archived["id"]), archived["file_name"], rendered.buffer)


async def resolve_handover_document(session: AsyncSession, *, company_id: Any, invoice_id: str, user_id: str) -> HandoverDocument:
  """The PDF for a new handover: the archived send, else a rendered and archived copy."""
  sent_id = await _latest_sent_document_id(session, company_id, invoice_id)
  if sent_id:
    try:
      return await read_archived_document(session, company_id, sent_id)
    except HandoverDocumentError as error:
      # A send whose archive cannot be read falls back to a fresh copy; a copy that fails its own hash check surfaces.
      if error.code != "COLLECTION_DOCUMENT_UNAVAILABLE":
        raise
  return await _render_and_archive(session, company_id, invoice_id, user_id)
