"""Anchoring a customer invoice's archived PDF to its verifikat (port of src/lib/core/documents/customer-invoice-underlag.ts,
whole; bookkeeping.api.11).

Why this exists (support case 2026-09-22): a kontantmetoden company linked a sent invoice to the bank verifikat that
booked its payment ("Koppla befintlig verifikation"). The link advanced the invoice, but the verifikat showed no
underlag, so the user downloaded the invoice PDF and uploaded it again although the archive already held it. Under
kontantmetoden there is no registration verifikat for the send to hang the PDF on, so the archived copy
(invoice_deliveries.document_attachment_id: the exact file the customer received) stays floating until something
anchors it.

Only the archived delivery copy is ever anchored. A re-render from today's rows is a different document, and an
anchored document can never be deleted again, so an invoice without an archived copy is left alone. Anchoring is
strictly an improvement: the document goes behind the WORM deletion guard and the verifikat carries its underlag
(BFL 5 kap 7 §). The immutability trigger allows NULL -> uuid; an already-anchored document is never moved, so
repeating the call (or linking a second payment) is a no-op. Nothing is written to journal_entries or its lines.
"""

import json
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import supplier_invoice_underlag
from api.bookkeeping.delivered_invoice_document import delivered_invoice_document
from api.bookkeeping.link_basis import scope_free_link_basis_columns
from api.bookkeeping.rows import pg_error_message

log = structlog.get_logger("customer-invoice-underlag")


async def _one(session: AsyncSession, sql: str, params: dict[str, Any]) -> dict[str, Any] | None:
  """`.maybeSingle()` with its error unread: the row, or None when there is none or the read failed."""
  try:
    async with session.begin_nested():
      rows = (await session.execute(text(sql), params)).mappings().all()
  except DBAPIError:
    return None
  return dict(rows[0]) if len(rows) == 1 else None


async def anchor_customer_invoice_document(session: AsyncSession, company_id: UUID | str, invoice_id: str, user_id: UUID | str) -> str | None:
  """anchorCustomerInvoiceDocument: anchor the invoice's floating archived PDF to one of its own posted verifikat, the
  registration verifikat (faktureringsmetoden) first, then payment verifikat oldest first. Returns the journal entry
  id it was anchored to, or None when nothing needed doing. Never raises: every caller runs after a committed link,
  so a failure is logged, not surfaced. `user_id` is the member acting: on the service role the delivery history is read
  in their name (delivered_invoice_document)."""
  company = str(company_id)
  try:
    invoice = await _one(
      session,
      "SELECT id, journal_entry_id FROM invoices WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = CAST(:c AS uuid)",
      {"id": invoice_id, "c": company},
    )
    if invoice is None:
      return None

    # The newest completed send that archived its file, whoever in the company sent it. A 'marked_sent' delivery never
    # holds a document (the CHECK constraint forbids it).
    delivered = await delivered_invoice_document(session, company, invoice_id, user_id)
    if delivered.error is not None:
      # The last reader's refusal; when the service reader was asked, the session's rides along.
      refused_session = (
        {"sessionReadCode": delivered.session_error.code, "sessionReadError": delivered.session_error.message} if delivered.session_error is not None else {}
      )
      log.warning(
        "could not read the delivery history; customer invoice document left floating",
        companyId=company,
        invoiceId=invoice_id,
        code=delivered.error.code,
        reason=delivered.error.message,
        **refused_session,
      )
      return None
    document_id = delivered.document_id
    if not document_id:
      return None

    doc = await _one(
      session,
      "SELECT id, journal_entry_id, is_current_version FROM document_attachments WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = CAST(:c AS uuid)",
      {"id": document_id, "c": company},
    )
    # Already anchored (the faktureringsmetoden case: the registration verifikat holds it), superseded, or gone.
    if doc is None or doc["journal_entry_id"] or doc["is_current_version"] is not True:
      return None

    candidates: list[str] = []

    def push(entry_id: Any) -> None:
      if entry_id and str(entry_id) not in candidates:
        candidates.append(str(entry_id))

    push(invoice["journal_entry_id"])
    try:
      async with session.begin_nested():
        payment_rows = (
          await session.execute(
            text("""
              SELECT journal_entry_id FROM invoice_payments
               WHERE company_id = CAST(:c AS uuid) AND invoice_id = CAST(CAST(:id AS text) AS uuid) AND journal_entry_id IS NOT NULL
               ORDER BY payment_date ASC
            """),
            {"c": company, "id": invoice_id},
          )
        ).all()
    except DBAPIError:
      payment_rows = []
    for (entry_id,) in payment_rows:
      push(entry_id)

    entry_id = await supplier_invoice_underlag.first_anchorable_entry(session, company, candidates, "customer invoice", {"invoiceId": invoice_id})
    if not entry_id:
      log.warning("customer invoice document is floating but no verifikat can anchor it", companyId=company, invoiceId=invoice_id, documentId=str(doc["id"]))
      return None

    # The invoice's own document anchored on the invoice's verifikat.
    basis = scope_free_link_basis_columns("system_derived", {"rule_id": "invoice_document_anchor"})
    try:
      async with session.begin_nested():
        # Concurrency guard: never steal a document another writer anchored since the read above.
        updated = (
          await session.execute(
            text("""
              UPDATE document_attachments SET journal_entry_id = CAST(:je AS uuid), link_basis = :link_basis,
                     link_evidence = CAST(CAST(:link_evidence AS text) AS jsonb)
               WHERE id = :id AND company_id = CAST(:c AS uuid) AND journal_entry_id IS NULL AND is_current_version = true
              RETURNING id
            """),
            {"je": entry_id, "id": doc["id"], "c": company, "link_basis": basis["link_basis"], "link_evidence": json.dumps(basis["link_evidence"])},
          )
        ).all()
    except DBAPIError as e:
      log.warning(
        "failed to anchor customer invoice document to verifikat",
        companyId=company,
        invoiceId=invoice_id,
        documentId=str(doc["id"]),
        journalEntryId=entry_id,
        reason=pg_error_message(e),
      )
      return None
    if not updated:
      log.warning(
        "anchor update matched no rows; customer invoice document left floating",
        companyId=company,
        invoiceId=invoice_id,
        documentId=str(doc["id"]),
        journalEntryId=entry_id,
      )
      return None
    return entry_id
  except Exception as e:
    log.warning("anchorCustomerInvoiceDocument threw", companyId=company, invoiceId=invoice_id, reason=str(e))
    return None
