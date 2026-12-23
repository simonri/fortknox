"""Ports of src/lib/documents/inbox-extraction/extract-and-mirror.ts and carry-to-queue.ts (documents.api.04, ported
early by documents.delta.01 for the document-extraction handler)."""

from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.js_json import js_stringify, to_js_value
from api.documents import repository


async def extract_and_mirror(
  session: AsyncSession, document_id: str, *, buffer: bytes, mime_type: str, file_name: str, own_company: Any, email_context: Any = None
) -> dict[str, Any]:
  """Read a document's invoice fields and stamp the outcome onto its row (document_attachments extracted_data /
  extracted_at / extraction_model), for the doors where nothing else is written in between: the inbox's "Tolka om",
  the MCP document upload and the document-extraction handler.

  A raise from the extraction is not stamped: it propagates, and the row keeps whatever reading it had (a "Tolka om"
  that crashes must not wipe the reading the user was looking at). The document-extraction handler stamps its own
  failed:exception. `email_context` is the mail the document came with, {subject, receivedAt}."""
  from api.supplier_invoices import service as purchasing
  from api.supplier_invoices.mirror_extraction import mirror_extraction_to_document

  extraction = await purchasing.extract_invoice_fields(
    buffer=buffer, mime_type=mime_type, file_name=file_name, own_company=own_company, email_context=email_context
  )
  await mirror_extraction_to_document(
    session,
    document_id,
    {
      "data": extraction.get("data"),
      "rawText": extraction.get("rawText"),
      "model": extraction.get("model"),
      "skipped": extraction.get("skipped"),
      "failure": extraction.get("failure"),
    },
  )
  return extraction


# whereInboxItemFree (inbox-item-state.ts): no supplier invoice, no verifikat, no bank row.
_FREE = "created_supplier_invoice_id IS NULL AND created_journal_entry_id IS NULL AND matched_transaction_id IS NULL"


async def carry_reading_to_queued_items(
  session: AsyncSession,
  company_id: UUID | str,
  document_id: str,
  reading: dict[str, Any],
  supplier_for: Callable[[], Awaitable[str | None]] | None = None,
) -> list[str]:
  """A document's reading, carried onto the Underlag item filed for it before the reading landed.

  A document that comes in any door but the inbox's own has two readers of document.uploaded running side by side:
  the classifier, which queues a receipt or invoice in Underlag, and the document-extraction reader, which writes the
  reading onto the document row. Whichever finishes second fills the item. Only an item nobody has touched: received,
  still without a reading (a person's fields and a retry's reading are never overwritten), and not booked, registered
  or linked. A document Arkiv typed as a credit note keeps saying so. The supplier card is looked up only when a
  filled item has none, and written only where none was picked. Returns the ids it filled."""
  params = {"c": str(company_id), "d": str(document_id)}
  waiting = await repository.fetch(
    session,
    f"""
      SELECT id FROM invoice_inbox_items
      WHERE company_id = CAST(:c AS uuid) AND document_id = CAST(CAST(:d AS text) AS uuid) AND status = 'received'
        AND extracted_data IS NULL AND {_FREE}
    """,
    params,
  )
  if waiting.error is not None:
    raise RuntimeError(f"queued item select failed: {waiting.error.get('message')}")
  ids = [str(row["id"]) for row in waiting.rows]
  if not ids:
    return []

  doc = await repository.fetch(
    session,
    "SELECT doc_type FROM document_attachments WHERE id = CAST(CAST(:d AS text) AS uuid) AND company_id = CAST(:c AS uuid)",
    params,
  )
  doc_type = doc.first.get("doc_type") if doc.error is None and doc.first is not None else None
  carried = {**reading, "documentKind": "credit_note"} if doc_type == "credit_note" else reading

  filled = await repository.fetch(
    session,
    f"""
      UPDATE invoice_inbox_items SET extracted_data = CAST(:reading AS jsonb), extraction_skipped = false
      WHERE id = ANY(CAST(:ids AS uuid[])) AND company_id = CAST(:c AS uuid) AND status = 'received'
        AND extracted_data IS NULL AND {_FREE}
      RETURNING id, matched_supplier_id
    """,
    {**params, "ids": ids, "reading": js_stringify(to_js_value(carried))},
  )
  if filled.error is not None:
    raise RuntimeError(f"queued item fill failed: {filled.error.get('message')}")

  without_supplier = [str(row["id"]) for row in filled.rows if not row["matched_supplier_id"]]
  if without_supplier and supplier_for is not None:
    supplier_id = await supplier_for()
    if supplier_id:
      matched = await repository.fetch(
        session,
        """
          UPDATE invoice_inbox_items SET matched_supplier_id = CAST(CAST(:s AS text) AS uuid)
          WHERE id = ANY(CAST(:ids AS uuid[])) AND company_id = CAST(:c AS uuid) AND matched_supplier_id IS NULL
        """,
        {"c": str(company_id), "ids": without_supplier, "s": supplier_id},
      )
      if matched.error is not None:
        raise RuntimeError(f"queued item supplier match failed: {matched.error.get('message')}")
  return [str(row["id"]) for row in filled.rows]
