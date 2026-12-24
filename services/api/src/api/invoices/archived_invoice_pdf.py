# ruff: noqa: TRY400 (failures are logged at error with the error attached, as the TS log.error did)
"""src/lib/invoices/archived-invoice-pdf.ts (ported early by invoicing.api.15): the invoice PDF exactly as the customer was
first emailed it, the archived copy of the latest completed email delivery, checked against its stored SHA-256. Never a
re-render: a re-render reads today's invoice, customer and company rows and can be a different document under the same
number.

Used by "Skicka igen" (resend_invoice.py) and by the reminder email, which attaches the same file. An invoice Fortknox
never emailed has no archived copy.

"Skicka igen" reads as the person's own session. The reminder sender runs without one, where the session reader refuses
(42501): it names the company member it sends for instead, and the history is read through
list_invoice_delivery_summaries_for_service.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import service as bookkeeping
from api.bookkeeping.document_content import compute_sha256
from api.invoices import delivery_summaries
from api.invoices.rows import select_one
from api.logging import Logger
from api.parties.rpc import RpcError

# Delivery statuses whose CHECK constraint guarantees `sent_at IS NOT NULL` (invoice-pdf-source.ts).
_COMPLETED_DELIVERY_STATUSES = ("sent", "marked_sent")

type ArchivedInvoicePdfError = Literal["INVOICE_RESEND_NO_ARCHIVED_COPY", "INVOICE_RESEND_ARCHIVE_UNAVAILABLE"]


@dataclass(frozen=True, slots=True)
class ArchivedInvoicePdf:
  delivery_id: str
  delivery_sent_at: str | None
  document_id: str
  sha256_hash: str
  filename: str
  content: bytes


def find_archived_invoice_delivery(deliveries: Sequence[Mapping[str, Any]]) -> Mapping[str, Any] | None:
  """invoice-pdf-source.ts findArchivedInvoiceDelivery: the newest completed delivery (`deliveries` is newest first), when
  it was emailed from here and kept its file. None when that delivery was a manual mark or there is none."""
  latest = next((d for d in deliveries if d["status"] in _COMPLETED_DELIVERY_STATUSES), None)
  if latest is None or latest["status"] != "sent" or not latest.get("document_attachment_id"):
    return None
  return latest


async def load_archived_invoice_pdf(
  session: AsyncSession,
  company_id: UUID | str,
  invoice_id: UUID | str,
  log: Logger,
  *,
  service_actor_user_id: UUID | str | None = None,
  delivery_id: str | None = None,
) -> ArchivedInvoicePdf | ArchivedInvoicePdfError:
  """loadArchivedInvoicePdf. `service_actor_user_id` reads as the service for this company member (the service reader
  refuses anyone else). `delivery_id` names one delivery of the invoice instead of the latest completed email delivery: a
  delivery of another invoice, or one that kept no file, is no archived copy."""
  try:
    if service_actor_user_id:
      history = await delivery_summaries.list_invoice_delivery_summaries_for_service(session, company_id, service_actor_user_id, invoice_id)
    else:
      history = await delivery_summaries.list_invoice_delivery_summaries(session, company_id, invoice_id)
  except RpcError as e:
    log.error("archived invoice PDF: failed to read the delivery history", error=str(e))
    return "INVOICE_RESEND_ARCHIVE_UNAVAILABLE"

  # The history is this invoice's own (the reader filters on it), so a delivery id from anywhere else finds nothing.
  archived: Mapping[str, Any] | None
  if delivery_id:
    named = next((d for d in history if str(d["id"]) == delivery_id), None)
    archived = named if named is not None and named.get("document_attachment_id") else None
  else:
    archived = find_archived_invoice_delivery(history)
  if archived is None:
    return "INVOICE_RESEND_NO_ARCHIVED_COPY"

  document_id = str(archived["document_attachment_id"])
  reason: str | None = None
  document: dict[str, Any] | None = None
  try:
    async with session.begin_nested():
      document = await select_one(
        session,
        "SELECT id, file_name, storage_path, sha256_hash FROM document_attachments WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
        {"id": document_id, "c": str(company_id)},
      )
  except DBAPIError as e:
    reason = str(e)
  if document is None:
    log.error("archived invoice PDF: row not readable", documentId=document_id, reason=reason)
    return "INVOICE_RESEND_ARCHIVE_UNAVAILABLE"

  stored = await bookkeeping.download_document_object(document["storage_path"], company_id)
  if stored.data is None:
    log.error("archived invoice PDF: could not be downloaded", documentId=document["id"])
    return "INVOICE_RESEND_ARCHIVE_UNAVAILABLE"
  # What leaves must be byte for byte what the archive recorded as sent.
  if compute_sha256(stored.data) != document["sha256_hash"]:
    log.error("archived invoice PDF: does not match its stored checksum", documentId=document["id"])
    return "INVOICE_RESEND_ARCHIVE_UNAVAILABLE"

  return ArchivedInvoicePdf(
    delivery_id=str(archived["id"]),
    delivery_sent_at=archived.get("sent_at"),
    document_id=document["id"],
    sha256_hash=document["sha256_hash"],
    filename=archived.get("attachment_filename") or document["file_name"],
    content=stored.data,
  )
