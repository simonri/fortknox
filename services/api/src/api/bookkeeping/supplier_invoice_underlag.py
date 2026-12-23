"""Re-anchoring a supplier invoice's retained source document (port of
src/lib/core/documents/supplier-invoice-underlag.ts: anchorSupplierInvoiceDocument, firstAnchorableEntry and
reanchorOrphanedSupplierInvoiceDocuments, ported early by bookkeeping.api.02 for the voucher DELETE, and
sweepFloatingSupplierInvoiceDocuments, bookkeeping.api.12).

Every missing-underlag surface accepts a referenced supplier-invoice document as underlag only when it is ANCHORED to a
journal entry (only anchored docs sit behind the WORM deletion guards). delete_last_voucher clears journal_entry_id on
every document of the deleted voucher, so a supplier invoice's PDF that hung there is left floating while the
invoice's other verifikat stand; re-anchoring it to one of them keeps "Underlag saknas" from coming back with no way
to resolve it. Anchoring is strictly an improvement (the immutability triggers allow NULL -> uuid), and an anchored
document is never moved. The anchoring never throws: its callers run after a committed booking, so failures are logged.
"""

import json
from collections.abc import Sequence
from typing import Any, TypedDict
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.link_basis import scope_free_link_basis_columns
from api.common.js_error import error_message

log = structlog.get_logger("supplier-invoice-underlag")


async def first_anchorable_entry(
  session: AsyncSession, company_id: UUID | str, candidates: Sequence[str], subject: str, log_context: dict[str, Any] | None = None
) -> str | None:
  """The first of `candidates` (in the caller's order) that can take an underlag now: a posted entry in an open,
  unlocked period. Fails closed (None, logged) when the lock state cannot be read."""
  if not candidates:
    return None
  try:
    async with session.begin_nested():
      rows = (
        (
          await session.execute(
            text("""
              SELECT je.id::text AS id, je.status, fp.is_closed, fp.locked_at FROM journal_entries je
                LEFT JOIN fiscal_periods fp ON fp.id = je.fiscal_period_id
               WHERE je.company_id = :c AND je.id = ANY(CAST(:ids AS uuid[]))
            """),
            {"c": str(company_id), "ids": list(candidates)},
          )
        )
        .mappings()
        .all()
      )
  except Exception as e:
    log.error(f"failed to resolve period lock state for {subject} anchoring", companyId=str(company_id), **(log_context or {}), reason=str(e))  # noqa: TRY400
    return None
  by_id = {r["id"]: r for r in rows}
  for candidate in candidates:
    entry = by_id.get(str(candidate))
    if entry is None or entry["status"] != "posted":
      continue
    if entry["is_closed"] or entry["locked_at"] is not None:
      continue
    return str(candidate)
  return None


async def _pick_anchor_entry(session: AsyncSession, company_id: UUID | str, supplier_invoice_id: str, invoice: dict[str, Any]) -> str | None:
  """The invoice's own verifikat in the order BFL wants the underlag to hang: registration, payment, then the
  partial-payment verifikat oldest first."""
  candidates: list[str] = []

  def push(entry_id: Any) -> None:
    if entry_id and str(entry_id) not in candidates:
      candidates.append(str(entry_id))

  push(invoice["registration_journal_entry_id"])
  push(invoice["payment_journal_entry_id"])
  for (entry_id,) in await session.execute(
    text("""
      SELECT journal_entry_id FROM supplier_invoice_payments
       WHERE company_id = :c AND supplier_invoice_id = :si AND journal_entry_id IS NOT NULL ORDER BY payment_date ASC
    """),
    {"c": str(company_id), "si": supplier_invoice_id},
  ):
    push(entry_id)
  return await first_anchorable_entry(session, company_id, candidates, "supplier invoice", {"supplierInvoiceId": supplier_invoice_id})


class AnchorTrace(TypedDict, total=False):
  # Set when the anchor write failed or something threw, as opposed to nothing needing doing.
  failed: bool


async def anchor_supplier_invoice_document(
  session: AsyncSession, company_id: UUID | str, supplier_invoice_id: str, trace: AnchorTrace | None = None
) -> str | None:
  """Anchor the invoice's floating retained document to one of its posted verifikat: the journal entry id it was
  anchored to, or None when nothing needed doing or could be done. A caller that counts failures passes `trace`."""
  try:
    async with session.begin_nested():
      invoice = (
        (
          await session.execute(
            text("""
              SELECT id, document_id, registration_journal_entry_id, payment_journal_entry_id FROM supplier_invoices
               WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c
            """),
            {"id": supplier_invoice_id, "c": str(company_id)},
          )
        )
        .mappings()
        .one_or_none()
      )
      document_id = invoice["document_id"] if invoice is not None else None
      if not document_id:
        return None
      doc = (
        (
          await session.execute(
            text("SELECT id, journal_entry_id, is_current_version FROM document_attachments WHERE id = :id AND company_id = :c"),
            {"id": document_id, "c": str(company_id)},
          )
        )
        .mappings()
        .one_or_none()
      )
      # Already anchored (the normal case), superseded, or gone: leave it alone.
      if doc is None or doc["journal_entry_id"] or doc["is_current_version"] is not True:
        return None
      entry_id = await _pick_anchor_entry(session, company_id, supplier_invoice_id, dict(invoice))  # type: ignore[arg-type]
      if not entry_id:
        log.warning(
          "supplier invoice document is floating but no verifikat can anchor it",
          companyId=str(company_id),
          supplierInvoiceId=supplier_invoice_id,
          documentId=str(doc["id"]),
        )
        return None
      # The supplier invoice's own document anchored on its verifikat.
      basis = scope_free_link_basis_columns("system_derived", {"rule_id": "supplier_invoice_document_anchor"})
      # Concurrency guard: never steal a document that already serves a verifikat.
      updated = (
        await session.execute(
          text("""
            UPDATE document_attachments SET journal_entry_id = CAST(:je AS uuid), link_basis = :basis, link_evidence = CAST(CAST(:evidence AS text) AS jsonb)
             WHERE id = :id AND company_id = :c AND journal_entry_id IS NULL AND is_current_version = true
            RETURNING id
          """),
          {"je": entry_id, "basis": basis["link_basis"], "evidence": json.dumps(basis["link_evidence"]), "id": doc["id"], "c": str(company_id)},
        )
      ).all()
      if not updated:
        log.warning(
          "anchor update matched no rows; document left floating",
          companyId=str(company_id),
          supplierInvoiceId=supplier_invoice_id,
          documentId=str(doc["id"]),
          journalEntryId=entry_id,
        )
        return None
      return entry_id
  except Exception as e:
    if trace is not None:
      trace["failed"] = True
    log.warning("anchorSupplierInvoiceDocument threw", companyId=str(company_id), supplierInvoiceId=supplier_invoice_id, reason=str(e))
    return None


class FloatingDocumentSweepResult(TypedDict):
  # Invoices whose floating retained document was examined.
  candidates: int
  # Documents actually anchored to a verifikat this run.
  anchored: int
  # Documents whose anchor write failed or threw (not the ones no open verifikat can take).
  failed: int


async def sweep_floating_supplier_invoice_documents(session: AsyncSession, *, limit: int = 200) -> FloatingDocumentSweepResult:
  """Prod-wide self-heal for retained supplier-invoice documents left floating although the invoice has a posted
  verifikat: the inline anchoring in the payment routes is best-effort (the booking is already committed), so a
  transient failure there strands the document until something retries; this is that retry, as a standing cron.
  Anchoring a floating document is strictly an improvement and an anchored one is never moved, so re-running is
  idempotent; locked and closed periods are skipped by the entry picker. Cross-company: the candidate scan reads every
  company (Accounted's service-role client), and each anchor is scoped to its invoice's company.

  Raises when the candidate scan fails, so the cron run fails: answered as zero candidates, a broken scan looked like a
  clean night. Newest invoices first: a document no open verifikat can take stays a candidate every night, and without
  an order enough of those could fill the limit ahead of last night's failures."""
  bounded = min(max(limit, 1), 1000)
  try:
    async with session.begin_nested():
      rows = (
        (
          await session.execute(
            text("""
              SELECT si.id::text AS id, si.company_id::text AS company_id
                FROM supplier_invoices si
                JOIN document_attachments d ON d.id = si.document_id
               WHERE si.document_id IS NOT NULL
                 AND (si.payment_journal_entry_id IS NOT NULL OR si.registration_journal_entry_id IS NOT NULL)
                 AND d.journal_entry_id IS NULL
                 AND d.is_current_version = true
               ORDER BY si.created_at DESC, si.id ASC
               LIMIT :limit
            """),
            {"limit": bounded},
          )
        )
        .mappings()
        .all()
      )
  except Exception as e:
    raise RuntimeError(f"floating-document sweep query failed: {error_message(e)}") from e
  anchored = failed = 0
  for row in rows:
    trace: AnchorTrace = {}
    if await anchor_supplier_invoice_document(session, row["company_id"], row["id"], trace):
      anchored += 1
    elif trace.get("failed"):
      failed += 1
  if rows:
    log.info("floating-document sweep complete", candidates=len(rows), anchored=anchored, failed=failed)
  # One line per run, not one per document: each failure is a warning above.
  if failed > 0:
    log.error("floating-document sweep could not anchor some documents", candidates=len(rows), anchored=anchored, failed=failed)
  return {"candidates": len(rows), "anchored": anchored, "failed": failed}


async def reanchor_orphaned_supplier_invoice_documents(session: AsyncSession, company_id: UUID | str, document_ids: Sequence[str]) -> int:
  """Re-anchor the supplier-invoice documents a just-deleted voucher left floating (the document ids that hung on it
  before the delete). Documents of no supplier invoice stay floating on purpose: a receipt uploaded straight to the
  deleted voucher returns to the unlinked pool. Returns the number re-anchored."""
  if not document_ids:
    return 0
  try:
    async with session.begin_nested():
      invoices = [
        str(r[0])
        for r in await session.execute(
          text("SELECT id FROM supplier_invoices WHERE company_id = :c AND document_id = ANY(CAST(:ids AS uuid[]))"),
          {"c": str(company_id), "ids": list(document_ids)},
        )
      ]
  except Exception as e:
    log.warning("reanchorOrphanedSupplierInvoiceDocuments threw", companyId=str(company_id), reason=str(e))
    return 0
  anchored = 0
  for invoice_id in invoices:
    if await anchor_supplier_invoice_document(session, company_id, invoice_id):
      anchored += 1
  return anchored
