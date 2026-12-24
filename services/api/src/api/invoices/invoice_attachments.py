"""src/lib/invoices/invoice-attachments.ts, in part (ported early by invoicing.delta.03): the files emailed with a
customer invoice after its own PDF (crm#1269). Linking and unlinking them comes with invoicing.api.24.

The files are ordinary documents of the archive linked to the invoice through invoice_attachments. They belong to the
invoice, not to one send: every email delivery of the invoice carries them, in the order they were added. The set changes
only while the invoice is a draft that has never been emailed; after that the database freezes the links and refuses to
delete their documents, because what the customer received with the invoice is räkenskapsinformation (BFL 7 kap)."""

from collections.abc import Sequence
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import Row, text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import service as bookkeeping
from api.invoices.invoice_attachment_limits import MAX_INVOICE_ATTACHMENTS, MAX_INVOICE_ATTACHMENTS_TOTAL_BYTES
from api.mailer.service import EmailAttachment

type InvoiceAttachmentLoadError = Literal["INVOICE_ATTACHMENTS_TOO_MANY", "INVOICE_ATTACHMENTS_TOO_LARGE", "INVOICE_ATTACHMENT_LOAD_FAILED"]


async def _fetch_attachment_rows(session: AsyncSession, company_id: UUID | str, invoice_id: UUID | str) -> Sequence[Row[Any]]:
  return (
    await session.execute(
      text("""
        SELECT a.document_id, a.created_at, d.file_name, d.mime_type, d.file_size_bytes, d.storage_path FROM invoice_attachments a
          LEFT JOIN document_attachments d ON d.id = a.document_id
         WHERE a.company_id = CAST(:c AS uuid) AND a.invoice_id = CAST(:i AS uuid) ORDER BY a.created_at, a.id
      """),
      {"c": str(company_id), "i": str(invoice_id)},
    )
  ).all()


async def list_invoice_attachments(session: AsyncSession, company_id: UUID | str, invoice_id: UUID | str) -> list[dict[str, Any]]:
  """listInvoiceAttachments: the invoice's attachments, oldest first (the order they are emailed in): {document_id,
  file_name, mime_type, file_size_bytes, created_at}."""
  return [
    {
      "document_id": str(row.document_id),
      "file_name": row.file_name or "",
      "mime_type": row.mime_type,
      "file_size_bytes": row.file_size_bytes,
      "created_at": row.created_at,
    }
    for row in await _fetch_attachment_rows(session, company_id, invoice_id)
  ]


async def load_invoice_email_attachments(
  session: AsyncSession, company_id: UUID | str, invoice_id: UUID | str
) -> list[EmailAttachment] | InvoiceAttachmentLoadError:
  """loadInvoiceEmailAttachments: the invoice's attachments as files, read from the archive, or the refusal's code. Called
  by every send path BEFORE the invoice number is allocated and the invoice issued, so a missing or oversized file stops
  the send while nothing irreversible has happened. The sizes are checked on the bytes actually read, not on the stored
  metadata."""
  rows = await _fetch_attachment_rows(session, company_id, invoice_id)
  if not rows:
    return []
  if len(rows) > MAX_INVOICE_ATTACHMENTS:
    return "INVOICE_ATTACHMENTS_TOO_MANY"
  if sum(row.file_size_bytes or 0 for row in rows) > MAX_INVOICE_ATTACHMENTS_TOTAL_BYTES:
    return "INVOICE_ATTACHMENTS_TOO_LARGE"

  files: list[EmailAttachment] = []
  for row in rows:
    if not row.storage_path:
      return "INVOICE_ATTACHMENT_LOAD_FAILED"
    stored = await bookkeeping.download_document_object(row.storage_path, company_id)
    if stored.data is None:
      return "INVOICE_ATTACHMENT_LOAD_FAILED"
    files.append(EmailAttachment(filename=row.file_name, content=stored.data, content_type=row.mime_type or "application/octet-stream"))

  if sum(len(file.content) for file in files) > MAX_INVOICE_ATTACHMENTS_TOTAL_BYTES:
    return "INVOICE_ATTACHMENTS_TOO_LARGE"
  return files
