"""src/lib/invoices/invoice-underlag.ts with invoice-underlag-limits.ts (ported early by invoicing.api.15): the underlag
behind a customer invoice (accounted#42, phase 1), the archived documents an invoice rests on, such as the wholesaler
invoices behind material a contractor invoices onward.

One rule set for every door (the invoice page, v1, MCP and the approval of a staged MCP write). A link is a reference only:

- it never touches the document's own verifikat link (journal_entry_id), so a supplier invoice's underlag stays on the
  supplier invoice's verifikat;
- it can be added or removed in any state of the invoice, since the question usually comes after the invoice went out;
- removing it leaves the document in the archive;
- nothing here is sent to the customer. The files that go out with the invoice are its Bilagor (invoice_attachments.py),
  frozen once it is issued.

A database without the invoice_underlag table answers an empty list on reads and a retryable INVOICE_UNDERLAG_UNAVAILABLE on
writes.
"""

from collections.abc import Sequence
from typing import Annotated, Any, Final
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.business_event_link import is_missing_table_error
from api.bookkeeping.rows import pg_error_code, pg_value
from api.bookkeeping.voucher_series_resolver import format_voucher
from api.common.api_schemas._shared import Uuid
from api.common.zod import ZodModel, max_len, min_len
from api.invoices.rows import select_one
from api.invoices.service import OperationOutcome

# Documents one call may attach.
MAX_UNDERLAG_PER_CALL: Final = 25
# Documents one invoice may rest on: keeps the list (and every read of it) bounded.
MAX_UNDERLAG_PER_INVOICE: Final = 100


class AttachInvoiceUnderlagBody(ZodModel):
  """src/lib/operations/invoice-underlag.ts AttachInvoiceUnderlagBody: the attach body every door takes (the invoice id
  comes from the path)."""

  document_ids: Annotated[list[Uuid], min_len(1), max_len(MAX_UNDERLAG_PER_CALL)]


def _fail(code: str, details: dict[str, Any] | None = None) -> OperationOutcome:
  return OperationOutcome(ok=False, code=code, details=details)


_UNAVAILABLE = _fail("INVOICE_UNDERLAG_UNAVAILABLE")


async def _read_underlag(session: AsyncSession, company_id: UUID | str, invoice_id: str) -> list[dict[str, Any]] | None:
  """The invoice's underlag, oldest link first; None when the table does not exist."""
  try:
    async with session.begin_nested():
      rows = (
        (
          await session.execute(
            text("""
            SELECT u.document_id, u.created_at AS attached_at, d.file_name, d.mime_type, d.file_size_bytes, d.journal_entry_id,
                   d.created_at AS document_created_at, je.id AS entry_id, je.voucher_series, je.voucher_number
              FROM invoice_underlag u
              LEFT JOIN document_attachments d ON d.id = u.document_id
              LEFT JOIN journal_entries je ON je.id = d.journal_entry_id
             WHERE u.company_id = CAST(:c AS uuid) AND u.invoice_id = CAST(:i AS uuid) ORDER BY u.created_at, u.id
          """),
            {"c": str(company_id), "i": invoice_id},
          )
        )
        .mappings()
        .all()
      )
  except DBAPIError as e:
    if is_missing_table_error(pg_error_code(e)):
      return None
    raise
  underlag = []
  for row in rows:
    voucher = format_voucher(row) if row["entry_id"] else None
    underlag.append(
      {
        "document_id": str(row["document_id"]),
        "file_name": row["file_name"] if row["file_name"] is not None else "",
        "mime_type": row["mime_type"],
        "file_size_bytes": row["file_size_bytes"],
        # The verifikat the document is underlag of in its own right, if any. Never changed by a link.
        "journal_entry_id": pg_value(row["journal_entry_id"]),
        "voucher": voucher if voucher and voucher != "-" else None,
        "document_created_at": pg_value(row["document_created_at"]),
        "attached_at": pg_value(row["attached_at"]),
      }
    )
  return underlag


async def _find_invoice(session: AsyncSession, company_id: UUID | str, invoice_id: str) -> dict[str, Any] | None:
  """The company's invoice (a credit note included). A quote, proforma, delivery note or order confirmation is answered as
  not found: underlag is what an invoiced line rests on, and the page shows the section on invoices only."""
  return await select_one(
    session,
    "SELECT id, invoice_number FROM invoices WHERE id = CAST(:i AS uuid) AND company_id = CAST(:c AS uuid) AND document_type = 'invoice'",
    {"i": invoice_id, "c": str(company_id)},
  )


async def list_invoice_underlag(session: AsyncSession, company_id: UUID | str, invoice_id: str) -> OperationOutcome:
  if await _find_invoice(session, company_id, invoice_id) is None:
    return _fail("INVOICE_NOT_FOUND")
  return OperationOutcome(ok=True, data={"invoice_id": invoice_id, "underlag": await _read_underlag(session, company_id, invoice_id) or []})


async def attach_invoice_underlag(
  session: AsyncSession, company_id: UUID | str, invoice_id: str, document_ids: Sequence[str], *, dry_run: bool
) -> OperationOutcome:
  """Link archived documents to an invoice as its underlag. Repeating a call is harmless: a document already linked stays
  linked once. Every document must be a current version in the invoice's company; an id from another company is answered
  exactly like one that does not exist."""
  wanted = list(dict.fromkeys(document_ids))
  invoice = await _find_invoice(session, company_id, invoice_id)
  if invoice is None:
    return _fail("INVOICE_NOT_FOUND")

  existing = await _read_underlag(session, company_id, invoice_id)
  if existing is None:
    return _UNAVAILABLE
  linked = {u["document_id"] for u in existing}
  added = [id_ for id_ in wanted if id_ not in linked]

  found: dict[str, str] = {}
  if added:
    docs = await session.execute(
      # A superseded version is history: link the version that stands.
      text("""
        SELECT id, file_name FROM document_attachments
         WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[])) AND is_current_version IS DISTINCT FROM false
      """),
      {"c": str(company_id), "ids": added},
    )
    found = {str(d.id): d.file_name for d in docs}
  missing = [id_ for id_ in added if id_ not in found]
  if missing:
    return _fail("INVOICE_ATTACHMENT_DOCUMENT_NOT_FOUND", {"document_ids": missing})
  if len(existing) + len(added) > MAX_UNDERLAG_PER_INVOICE:
    return _fail("INVOICE_UNDERLAG_TOO_MANY", {"limit": MAX_UNDERLAG_PER_INVOICE, "current": len(existing)})

  if dry_run:
    return OperationOutcome(
      ok=True,
      dry_run=True,
      preview={
        "invoice_id": invoice["id"],
        "invoice_number": invoice["invoice_number"],
        "attach": [{"document_id": id_, "file_name": found[id_]} for id_ in added],
        "already_attached_document_ids": [id_ for id_ in wanted if id_ in linked],
        "underlag_count_after": len(existing) + len(added),
      },
    )

  # One row at a time, in the order given: created_at orders the list (clock_timestamp(): the TS's inserts were transactions
  # of their own).
  for document_id in added:
    try:
      async with session.begin_nested():
        await session.execute(
          text("""
            INSERT INTO invoice_underlag (company_id, invoice_id, document_id, created_at)
            VALUES (CAST(:c AS uuid), CAST(:i AS uuid), CAST(:d AS uuid), clock_timestamp())
          """),
          {"c": str(company_id), "i": invoice_id, "d": document_id},
        )
    except DBAPIError as e:
      code = pg_error_code(e)
      # A concurrent call linked the same document: the outcome is the same.
      if code == "23505":
        continue
      if is_missing_table_error(code):
        return _UNAVAILABLE
      raise

  return OperationOutcome(
    ok=True,
    data={"invoice_id": invoice["id"], "attached_document_ids": added, "underlag": await _read_underlag(session, company_id, invoice_id) or []},
  )


async def detach_invoice_underlag(session: AsyncSession, company_id: UUID | str, invoice_id: str, document_id: str, *, dry_run: bool) -> OperationOutcome:
  """Remove one document from the invoice's underlag. Only the link goes; the document stays in the archive."""
  invoice = await _find_invoice(session, company_id, invoice_id)
  if invoice is None:
    return _fail("INVOICE_NOT_FOUND")
  existing = await _read_underlag(session, company_id, invoice_id)
  if existing is None:
    return _UNAVAILABLE
  link = next((u for u in existing if u["document_id"] == document_id), None)
  if link is None:
    return _fail("INVOICE_UNDERLAG_NOT_FOUND", {"document_id": document_id})

  if dry_run:
    return OperationOutcome(
      ok=True,
      dry_run=True,
      preview={
        "invoice_id": invoice["id"],
        "invoice_number": invoice["invoice_number"],
        "document_id": link["document_id"],
        "file_name": link["file_name"],
      },
    )

  removed = (
    await session.execute(
      text("""
        DELETE FROM invoice_underlag
         WHERE company_id = CAST(:c AS uuid) AND invoice_id = CAST(:i AS uuid) AND document_id = CAST(:d AS uuid) RETURNING id
      """),
      {"c": str(company_id), "i": invoice_id, "d": document_id},
    )
  ).all()
  # Removed by a concurrent call between the read and the delete.
  if not removed:
    return _fail("INVOICE_UNDERLAG_NOT_FOUND", {"document_id": document_id})
  return OperationOutcome(ok=True, data={"invoice_id": invoice["id"], "document_id": document_id, "detached": True})
