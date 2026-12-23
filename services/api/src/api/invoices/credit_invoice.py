# ruff: noqa: TRY400 (failures are logged at error with the error attached, as the TS log.error did)
"""src/lib/invoices/credit-invoice.ts, in part (ported early by invoicing.delta.03): the guard list and the
issue step every credit door shares. The rest of the file (createCreditNoteDraft, creditInvoice) comes with
invoicing.api.23."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.booking_mode import credit_note_needs_journal_entry
from api.bookkeeping.credit_note_state import is_credit_note_document
from api.bookkeeping.creditable_statuses import is_creditable_invoice_status
from api.companies.entity_type import resolve_company_entity_type
from api.invoices.build_credit_note import credit_note_original_reference
from api.invoices.collection_forward_hook import schedule_collection_forward_drain
from api.invoices.issue_and_book import InvoiceDeliverySnapshotError, IssuePartialFailure, archive_issued_invoice_pdf, record_manual_invoice_delivery
from api.invoices.issue_credit_note import CreditNoteIssueFailure, credit_issue_failure_code, issue_credit_note
from api.invoices.rows import select_one
from api.money import to_double


@dataclass(frozen=True, slots=True)
class CreditRefusal:
  code: str
  details: dict[str, Any] | None = None


def credit_note_refusal(original: Mapping[str, Any]) -> CreditRefusal | None:
  """Why an invoice cannot be credited, or None when it can: the one guard list every door runs, MCP staging included.
  `original` must hold its total: that is how a credit note without a link to its original is recognised."""
  if original.get("document_type") and original["document_type"] != "invoice":
    return CreditRefusal("INVOICE_CREDIT_NOT_INVOICE", {"document_type": original["document_type"]})
  # A credit note is document_type 'invoice' too: crediting it would post a second reversal of the same sale. One
  # imported without a link to its original is recognised by its total below zero, whatever status the import gave it.
  if is_credit_note_document(original):
    return CreditRefusal("INVOICE_CREDIT_NOT_INVOICE", {"reason": "credit_note"})
  if original["status"] == "credited":
    return CreditRefusal("INVOICE_CREDIT_ALREADY_CREDITED")
  # 'partially_paid' is a known gap, not a rule: issue_credit_note flips the original to 'credited' with the same
  # three-status compare-and-set AFTER the reversing verifikat is posted, so widening only this check would strand an
  # immutable voucher. 'draft' and 'cancelled' are refused either way.
  if not is_creditable_invoice_status(original["status"]):
    return CreditRefusal("INVOICE_CREDIT_NOT_SENT", {"current_status": original["status"]})
  # A refused ROT/RUT share booked onto the customer (rot_rut_reclaim) moved kronor from 1513 to 1510 after issue; the
  # credit note reverses the issue-time split. Reverse the reclaim voucher first.
  reclaimed = original.get("deduction_reclaimed_total")
  if to_double(reclaimed or 0) > 0:
    return CreditRefusal("INVOICE_CREDIT_ROT_RUT_RECLAIMED", {"deduction_reclaimed_total": reclaimed})
  # Self-billed originals carry their number in external_invoice_number (#1820).
  if not credit_note_original_reference(original):
    return CreditRefusal("INVOICE_CREDIT_NO_NUMBER")
  return None


@dataclass(slots=True)
class IssueCreditNoteDraftResult:
  """IssueCreditNoteDraftResult: ok with the verifikat and the partial failures, or a registry `code`. With
  INVOICE_CREDIT_REPAIR_REQUIRED, `journal_entry_id` is the verifikat that posted. `original_journal_entry_id` is the
  original's own verifikat when the issue booked it first (accounted#45), also before a failure."""

  ok: bool
  journal_entry_id: str | None = None
  partial_failures: list[IssuePartialFailure] = field(default_factory=list)
  original_journal_entry_id: str | None = None
  code: str | None = None
  details: dict[str, Any] | None = None
  failures: list[CreditNoteIssueFailure] = field(default_factory=list)


async def issue_credit_note_draft(
  session: AsyncSession,
  *,
  company_id: UUID | str,
  user_id: UUID | str,
  credit_note: dict[str, Any],
  settings: Mapping[str, Any],
  log: Any,
  record_delivery: bool,
) -> IssueCreditNoteDraftResult:
  """issueCreditNoteDraft: compare-and-set the draft to 'sent' (skipped when it already is, the repair of an earlier
  incomplete issue), post the reversing verifikat and flip the original through issue_credit_note, and put it back to draft
  when no verifikat could be posted. Then the PDF is archived as underlag and, when asked, the manual delivery recorded.

  `credit_note` has customer and items joined. `record_delivery` records a manual delivery once this call issued the draft
  ("Markera som skickad"); off where the credit note is issued without being delivered (v1 credit, MCP)."""
  accounting_method = settings.get("accounting_method") or "accrual"
  entity_type = await resolve_company_entity_type(session, company_id, settings.get("entity_type"))
  credit_note_id = str(credit_note["id"])

  original = await select_one(
    session,
    "SELECT id, invoice_number, external_invoice_number, status, journal_entry_id, paid_at, paid_amount, total FROM invoices "
    + "WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
    {"id": str(credit_note["credited_invoice_id"]), "c": str(company_id)},
  )
  if original is None:
    return IssueCreditNoteDraftResult(ok=False, code="INVOICE_CREDIT_ORIGINAL_NOT_FOUND")
  # Self-billed originals carry their number in external_invoice_number (invoice_number is null by design); without the
  # fallback the credit-note PDF loses its ML 17 kap 22 reference to the original (issue #1820).
  original_invoice_number = original.get("invoice_number") if original.get("invoice_number") is not None else original.get("external_invoice_number")

  journal_entry_required = credit_note_needs_journal_entry(accounting_method, original)
  is_recovery = credit_note.get("status") == "sent"
  if is_recovery and original.get("status") == "credited" and (not journal_entry_required or bool(credit_note.get("journal_entry_id"))):
    return IssueCreditNoteDraftResult(ok=False, code="INVOICE_CREDIT_ALREADY_ISSUED")

  # Compare-and-set prevents two concurrent requests from posting two journal entries for the same draft.
  status_flipped = False
  if not is_recovery:
    try:
      async with session.begin_nested():
        flipped = (
          await session.execute(
            text("UPDATE invoices SET status = 'sent' WHERE id = CAST(:i AS uuid) AND company_id = CAST(:c AS uuid) AND status = 'draft' RETURNING id"),
            {"i": credit_note_id, "c": str(company_id)},
          )
        ).all()
    except DBAPIError as e:
      log.error("credit note status update to sent failed", error=str(e.orig))
      return IssueCreditNoteDraftResult(ok=False, code="INVOICE_MARK_SENT_STATUS_FAILED")
    if not flipped:
      return IssueCreditNoteDraftResult(ok=False, code="INVOICE_MARK_SENT_RACE")
    status_flipped = True

  issued = await issue_credit_note(
    session,
    company_id=company_id,
    user_id=user_id,
    credit_note=credit_note,
    original_invoice=original,
    entity_type=entity_type,
    accounting_method=accounting_method,
    defer_invoice_booking=bool(settings.get("defer_invoice_booking")),
    log=log,
  )
  # Issued: when the credited invoice is under collection, a database trigger queued the credit note for the provider.
  schedule_collection_forward_drain(company_id)

  if not issued.complete:
    # If no immutable entry was created, restoring the draft is safe and lets the user fix the period/account issue.
    if status_flipped and issued.journal_entry_required and not issued.journal_entry_id:
      async with session.begin_nested():
        await session.execute(
          text("""
            UPDATE invoices SET status = 'draft'
            WHERE id = CAST(:i AS uuid) AND company_id = CAST(:c AS uuid) AND status = 'sent' AND journal_entry_id IS NULL
          """),
          {"i": credit_note_id, "c": str(company_id)},
        )
    code, details = credit_issue_failure_code(issued)
    return IssueCreditNoteDraftResult(
      ok=False,
      code=code,
      details=details,
      failures=issued.failures,
      journal_entry_id=issued.journal_entry_id,
      original_journal_entry_id=issued.original_journal_entry_id,
    )

  partial_failures = [IssuePartialFailure(step=failure.step, reason=failure.reason) for failure in issued.failures]
  # Credit notes are real invoices (document_type 'invoice'), so this mirrors the invoice path.
  if not credit_note.get("document_type") or credit_note.get("document_type") == "invoice":
    pdf_failure = await archive_issued_invoice_pdf(
      session,
      company_id=company_id,
      user_id=user_id,
      invoice=credit_note,
      settings=settings,
      journal_entry_id=issued.journal_entry_id,
      original_invoice_number=original_invoice_number,
      log=log,
    )
    if pdf_failure:
      partial_failures.append(pdf_failure)

  if status_flipped and record_delivery:
    try:
      await record_manual_invoice_delivery(session, company_id=company_id, user_id=user_id, invoice_id=credit_note_id)
    except InvoiceDeliverySnapshotError as err:
      log.error("failed to record manual invoice delivery", error=str(err))
      partial_failures.append(IssuePartialFailure(step="delivery_history", reason="Utskicket kunde inte sparas i fakturans historik."))

  return IssueCreditNoteDraftResult(
    ok=True,
    journal_entry_id=issued.journal_entry_id,
    partial_failures=partial_failures,
    original_journal_entry_id=issued.original_journal_entry_id,
  )
