"""src/lib/invoices/invoice-attachments.ts (ported early by invoicing.delta.03 and invoicing.api.15): the files emailed with
a customer invoice after its own PDF (crm#1269).

The files are ordinary documents of the archive linked to the invoice through invoice_attachments. They belong to the
invoice, not to one send: every email delivery of the invoice carries them, in the order they were added. The set changes
only while the invoice is a draft that has never been emailed; after that the database freezes the links and refuses to
delete their documents, because what the customer received with the invoice is räkenskapsinformation (BFL 7 kap)."""

from collections.abc import Sequence
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import Row, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import service as bookkeeping
from api.bookkeeping.rows import pg_error_code, pg_error_message, pg_value
from api.common.invariants.uuid import is_uuid
from api.common.js_regex import js_re
from api.invoices.invoice_attachment_limits import MAX_INVOICE_ATTACHMENTS, MAX_INVOICE_ATTACHMENTS_TOTAL_BYTES
from api.mailer.service import EmailAttachment

type InvoiceAttachmentLoadError = Literal["INVOICE_ATTACHMENTS_TOO_MANY", "INVOICE_ATTACHMENTS_TOO_LARGE", "INVOICE_ATTACHMENT_LOAD_FAILED"]
type InvoiceAttachmentRefusal = Literal[
  "INVOICE_NOT_FOUND",
  "INVOICE_ATTACHMENTS_FIXED",
  "INVOICE_ATTACHMENT_DOCUMENT_NOT_FOUND",
  "INVOICE_ATTACHMENT_NOT_FOUND",
  "INVOICE_ATTACHMENTS_TOO_MANY",
  "INVOICE_ATTACHMENTS_TOO_LARGE",
]

_FIXED_REFUSAL = js_re(r"fixed once the invoice|retention: an issued or emailed invoice")


def _is_fixed_refusal(error: DBAPIError) -> bool:
  """The guard trigger's refusal of a change to an issued or emailed invoice's attachments. The status is checked first;
  this catches a draft emailed before and a send racing the change."""
  return pg_error_code(error) == "23514" and _FIXED_REFUSAL.search(pg_error_message(error)) is not None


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
      "created_at": pg_value(row.created_at),
    }
    for row in await _fetch_attachment_rows(session, company_id, invoice_id)
  ]


async def _check_editable_invoice(session: AsyncSession, company_id: UUID | str, invoice_id: UUID | str) -> InvoiceAttachmentRefusal | None:
  """The invoice exists in the company and its attachments may still change. Only a draft qualifies; the database refuses
  the rest of the fixed cases."""
  status = (
    await session.execute(
      text("SELECT status FROM invoices WHERE id = CAST(:i AS uuid) AND company_id = CAST(:c AS uuid)"), {"i": str(invoice_id), "c": str(company_id)}
    )
  ).scalar_one_or_none()
  if status is None:
    return "INVOICE_NOT_FOUND"
  return "INVOICE_ATTACHMENTS_FIXED" if status != "draft" else None


async def link_invoice_attachments(
  session: AsyncSession, company_id: UUID | str, invoice_id: UUID | str, document_ids: Sequence[str], *, dry_run: bool = False
) -> list[dict[str, Any]] | InvoiceAttachmentRefusal:
  """linkInvoiceAttachments: attach archived documents to a draft invoice. Documents already attached are left as they are,
  so repeating a call is harmless. Every document must be a current version in the same company: an id from another company
  is answered exactly like an id that does not exist. With `dry_run` every check runs and nothing is written; the answer is
  then the set the invoice would carry."""
  wanted = list(dict.fromkeys(document_ids))
  # Nothing asked for: the set as it stands, whatever the invoice's state.
  if not wanted:
    return await list_invoice_attachments(session, company_id, invoice_id)
  # A malformed id cannot name a document (and would fail the lookup as 22P02).
  if not all(is_uuid(id_) for id_ in wanted):
    return "INVOICE_ATTACHMENT_DOCUMENT_NOT_FOUND"

  not_editable = await _check_editable_invoice(session, company_id, invoice_id)
  if not_editable:
    return not_editable

  existing = await list_invoice_attachments(session, company_id, invoice_id)
  attached = {a["document_id"] for a in existing}
  added = [id_ for id_ in wanted if id_ not in attached]
  if not added:
    return existing

  docs = (
    await session.execute(
      text("""
        SELECT id, file_name, mime_type, file_size_bytes, created_at FROM document_attachments
         WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[])) AND is_current_version IS DISTINCT FROM false
      """),
      {"c": str(company_id), "ids": added},
    )
  ).all()
  found = {str(d.id): d for d in docs}
  if any(id_ not in found for id_ in added):
    return "INVOICE_ATTACHMENT_DOCUMENT_NOT_FOUND"

  if len(existing) + len(added) > MAX_INVOICE_ATTACHMENTS:
    return "INVOICE_ATTACHMENTS_TOO_MANY"
  if sum(a["file_size_bytes"] or 0 for a in existing) + sum(found[id_].file_size_bytes or 0 for id_ in added) > MAX_INVOICE_ATTACHMENTS_TOTAL_BYTES:
    return "INVOICE_ATTACHMENTS_TOO_LARGE"

  if dry_run:
    return [
      *existing,
      *(
        {
          "document_id": id_,
          "file_name": found[id_].file_name,
          "mime_type": found[id_].mime_type,
          "file_size_bytes": found[id_].file_size_bytes,
          "created_at": pg_value(found[id_].created_at),
        }
        for id_ in added
      ),
    ]

  # One row at a time, in the order given: created_at orders the email. clock_timestamp() because the TS inserted each row in
  # a transaction of its own, while now() stands still within this one.
  for document_id in added:
    try:
      async with session.begin_nested():
        await session.execute(
          text("""
            INSERT INTO invoice_attachments (company_id, invoice_id, document_id, created_at)
            VALUES (CAST(:c AS uuid), CAST(:i AS uuid), CAST(:d AS uuid), clock_timestamp())
          """),
          {"c": str(company_id), "i": str(invoice_id), "d": document_id},
        )
    except DBAPIError as e:
      # A concurrent call attached the same document: the outcome is the same.
      if pg_error_code(e) == "23505":
        continue
      if _is_fixed_refusal(e):
        return "INVOICE_ATTACHMENTS_FIXED"
      raise

  return await list_invoice_attachments(session, company_id, invoice_id)


async def unlink_invoice_attachment(
  session: AsyncSession, company_id: UUID | str, invoice_id: UUID | str, document_id: UUID | str
) -> InvoiceAttachmentRefusal | None:
  """unlinkInvoiceAttachment: remove an attachment from a draft invoice, or the refusal's code. Only the link goes: the
  document stays in the archive like any other upload."""
  not_editable = await _check_editable_invoice(session, company_id, invoice_id)
  if not_editable:
    return not_editable
  try:
    async with session.begin_nested():
      removed = (
        await session.execute(
          text("""
            DELETE FROM invoice_attachments
             WHERE company_id = CAST(:c AS uuid) AND invoice_id = CAST(:i AS uuid) AND document_id = CAST(:d AS uuid) RETURNING id
          """),
          {"c": str(company_id), "i": str(invoice_id), "d": str(document_id)},
        )
      ).all()
  except DBAPIError as e:
    if _is_fixed_refusal(e):
      return "INVOICE_ATTACHMENTS_FIXED"
    raise
  return None if removed else "INVOICE_ATTACHMENT_NOT_FOUND"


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
