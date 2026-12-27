# ruff: noqa: TRY400 (failures are logged at error with the error attached, as the TS log.error did)
"""src/lib/invoices/issue-credit-note.ts (ported early by invoicing.api.01, at head by invoicing.delta.03): the bookkeeping half
of issuing a kreditfaktura. The original's own verifikat first when a deferred original was never booked (accounted#45);
the reversing verifikat when the original reached the ledger (creditNoteNeedsJournalEntry), found
again instead of posted twice on a retry; the link to the credit note (CAS on status sent); the accrual schedules of
the original cancelled (faktureringsmetoden); the original marked credited, with nothing left to pay; its befarad
kundförlust reserve released; credit_note.created emitted. Every step is idempotent, so a sent credit note with incomplete
bookkeeping can be repaired without a second immutable voucher.

`complete` False with `repair_required` means a verifikat exists that the rows do not yet reflect: the caller must not
roll the credit note back to draft.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.accruals_service import cancel_schedules_for_source
from api.bookkeeping.booking_mode import credit_books_original_first, credit_note_needs_journal_entry
from api.bookkeeping.invoice_entries import create_credit_note_journal_entry
from api.bookkeeping.link_stamp import link_basis_columns
from api.bookkeeping.voucher_series_resolver import format_voucher
from api.common.db_error import DatabaseError, db_error
from api.common.error_messages import get_error_message
from api.common.port_stub import PortStub
from api.common.structured_errors import get_error_entry
from api.events.bus import event_bus
from api.events.types import CreditNoteCreated, event
from api.invoices.book_service import Outcome, book_invoice
from api.invoices.customer_loss_doubtful import release_doubtful_reserve_after_change
from api.invoices.rot_rut_payout_recognition import get_deduction_share_booked_by_payout
from api.public_v1 import service as public_v1

_log = structlog.get_logger("invoice.credit-note")


@dataclass(frozen=True, slots=True)
class CreditNoteIssueFailure:
  """`code` is a registered error code the doors answer with instead of the generic issue code."""

  step: str
  reason: str
  code: str | None = None
  details: dict[str, Any] | None = None


@dataclass(slots=True)
class IssueCreditNoteResult:
  """`original_journal_entry_id` is the original's own verifikat when this call booked it first (accounted#45)."""

  complete: bool
  journal_entry_id: str | None
  journal_entry_required: bool
  repair_required: bool
  failures: list[CreditNoteIssueFailure] = field(default_factory=list)
  original_journal_entry_id: str | None = None


def credit_issue_failure_code(issue: IssueCreditNoteResult) -> tuple[str, dict[str, Any]]:
  """creditIssueFailureCode: the (code, details) a door answers an incomplete issue with. A refusal that carries its own
  code (the original could not be booked, accounted#45) names the fix; anything else is the generic incomplete or repair
  code."""
  coded = next((failure for failure in issue.failures if failure.code), None)
  failure_steps = [failure.step for failure in issue.failures]
  if coded is not None and coded.code in ("INVOICE_CREDIT_ORIGINAL_PERIOD_LOCKED", "INVOICE_CREDIT_ORIGINAL_BOOK_FAILED"):
    return coded.code, {**(coded.details or {}), "failure_steps": failure_steps}
  return "INVOICE_CREDIT_REPAIR_REQUIRED" if issue.repair_required else "INVOICE_CREDIT_ISSUE_INCOMPLETE", {"failure_steps": failure_steps}


def _registered_message(code: str) -> str:
  entry = get_error_entry(code)
  return entry.message_sv if entry else code


def original_booking_refusal(original_invoice_id: str, failure: Outcome) -> CreditNoteIssueFailure:
  """originalBookingRefusal: the credit refusal for an original the Bokför step would not book (accounted#45). A lock on
  the original's invoice date gets its own code, which names the fix; every other refusal carries the Bokför step's own code
  in details.original_booking_code. Shared by the credit door's dry-run preflight and the issue step."""
  if failure.code == "PERIOD_LOCKED":
    code = "INVOICE_CREDIT_ORIGINAL_PERIOD_LOCKED"
    return CreditNoteIssueFailure(
      step="original_booking", reason=_registered_message(code), code=code, details={"original_invoice_id": original_invoice_id, **(failure.details or {})}
    )
  code = "INVOICE_CREDIT_ORIGINAL_BOOK_FAILED"
  error_code = getattr(failure.error, "code", None)
  # A typed bookkeeping error names the concrete cause (a missing account, an archived dimension); the registered message
  # names the next step.
  cause = _failure_reason(failure.error) if failure.error is not None else ""
  message = _registered_message(code)
  return CreditNoteIssueFailure(
    step="original_booking",
    reason=f"{message} {cause}" if cause else message,
    code=code,
    details={
      "original_invoice_id": original_invoice_id,
      "original_booking_code": error_code if isinstance(error_code, str) else failure.code,
      **(failure.details or {}),
    },
  )


async def _book_original_before_credit(
  session: AsyncSession, *, company_id: UUID | str, user_id: UUID | str, credit_note: Mapping[str, Any], original_invoice_id: str, log: Any
) -> str | None | CreditNoteIssueFailure:
  """bookOriginalBeforeCredit: book a deferred original before its credit (accounted#45) through the explicit Bokför step:
  the same guards, the invoice's own date, PERIOD_LOCKED before anything is written. The credit note's own date is checked
  first, so a lock there never leaves the original booked by a credit that cannot post. The verifikat id, or the failure;
  never raises but a PortStub."""
  credit_date = str(credit_note["invoice_date"])[:10]
  credit_id = str(credit_note["id"])
  try:
    lock = await public_v1.check_period_lock(session, company_id, credit_date)
    if lock.get("locked") or lock.get("reason") == "no_fiscal_period":
      return CreditNoteIssueFailure(
        step="journal_entry",
        reason="Kreditfakturans datum ligger i en låst eller stängd period, eller utanför räkenskapsåren.",
        details={"reason": lock.get("reason"), "invoice_date": credit_date},
      )
    async with session.begin_nested():
      outcome = await book_invoice(session, company_id=company_id, user_id=user_id, log=log, invoice_id=original_invoice_id)
    if outcome.ok:
      return None if outcome.dry_run else str(outcome.data["journal_entry_id"])
    if outcome.code == "INVOICE_BOOK_ALREADY_BOOKED":
      # Booked by a concurrent Bokför since the original was read: reverse that verifikat.
      booked = (
        await session.execute(
          text("SELECT journal_entry_id FROM invoices WHERE id = CAST(:i AS uuid) AND company_id = CAST(:c AS uuid)"),
          {"i": original_invoice_id, "c": str(company_id)},
        )
      ).scalar_one_or_none()
      return str(booked) if booked else None
    log.warning(
      "original invoice could not be booked before its credit note",
      originalInvoiceId=original_invoice_id,
      creditNoteId=credit_id,
      code=outcome.code,
    )
    return original_booking_refusal(original_invoice_id, outcome)
  except PortStub:
    raise
  except Exception as error:
    log.error(
      "booking the original invoice before its credit note failed",
      error=repr(error),
      originalInvoiceId=original_invoice_id,
      creditNoteId=credit_id,
    )
    return original_booking_refusal(original_invoice_id, Outcome(ok=False, code="INVOICE_BOOK_FAILED"))


async def mark_original_invoice_credited(session: AsyncSession, company_id: UUID | str, original_invoice_id: str) -> tuple[bool, DatabaseError | None]:
  """markOriginalInvoiceCredited: the kundreskontra side of a credit, compare-and-set on the statuses a credit may leave.
  One write for every door that credits an invoice. (moved, error): `moved` is False when the write failed or no row was in
  one of those statuses.

  The same write settles what the customer still owed on it (crm#1886): both doors credit the whole invoice, so nothing is
  left to pay."""
  try:
    async with session.begin_nested():
      updated = (
        await session.execute(
          text("""
            UPDATE invoices SET status = 'credited', remaining_amount = 0
            WHERE id = CAST(:i AS uuid) AND company_id = CAST(:c AS uuid) AND status IN ('sent', 'paid', 'overdue') RETURNING id
          """),
          {"i": original_invoice_id, "c": str(company_id)},
        )
      ).all()
  except DBAPIError as e:
    return False, db_error(e, None)
  return len(updated) > 0, None


def _failure_reason(error: Any) -> str:
  message = get_error_message(error, context="invoice")
  return message if isinstance(message, str) else ""


async def _original_voucher_ref(session: AsyncSession, company_id: UUID | str, journal_entry_id: Any, log: Any) -> str | None:
  if not journal_entry_id:
    return None
  try:
    async with session.begin_nested():
      row = (
        (
          await session.execute(
            text("SELECT voucher_series, voucher_number FROM journal_entries WHERE id = CAST(:j AS uuid) AND company_id = CAST(:c AS uuid)"),
            {"j": str(journal_entry_id), "c": str(company_id)},
          )
        )
        .mappings()
        .first()
      )
  except DBAPIError as e:
    log.warning("failed to load original voucher reference for credit note", error=str(e.orig))
    return None
  if row is None or not row["voucher_series"] or row["voucher_number"] is None:
    return None
  # Written into the credit note's verifikationstext ("avser verifikation B-8"): ledger text keeps the hyphen every earlier
  # credit note carries.
  return format_voucher(row, separator="-")


async def _existing_credit_journal_entry(session: AsyncSession, company_id: UUID | str, credit_note: Mapping[str, Any]) -> str | None:
  if credit_note.get("journal_entry_id"):
    return str(credit_note["journal_entry_id"])
  async with session.begin_nested():
    found = (
      await session.execute(
        text("""
          SELECT id FROM journal_entries
          WHERE company_id = CAST(:c AS uuid) AND source_type = 'credit_note' AND source_id = CAST(:s AS uuid) AND status = 'posted'
        """),
        {"c": str(company_id), "s": str(credit_note["id"])},
      )
    ).all()
  if len(found) > 1:
    raise RuntimeError("JSON object requested, multiple (or no) rows returned")
  return str(found[0][0]) if found else None


async def issue_credit_note(
  session: AsyncSession,
  *,
  company_id: UUID | str,
  user_id: UUID | str,
  credit_note: Mapping[str, Any],
  original_invoice: Mapping[str, Any],
  entity_type: str,
  accounting_method: str,
  defer_invoice_booking: bool,
  log: Any = _log,
) -> IssueCreditNoteResult:
  """`defer_invoice_booking` is company_settings.defer_invoice_booking (#967): with it, an original that was never booked is
  booked first (accounted#45, credit_books_original_first)."""
  failures: list[CreditNoteIssueFailure] = []
  journal_entry_required = credit_note_needs_journal_entry(accounting_method, original_invoice)
  books_original_first = credit_books_original_first({"accounting_method": accounting_method, "defer_invoice_booking": defer_invoice_booking}, original_invoice)
  original_invoice_id = str(original_invoice["id"])
  original_entry_id = original_invoice.get("journal_entry_id")
  booked_original_id: str | None = None
  journal_entry_id: str | None = None

  def result(complete: bool, repair_required: bool = False) -> IssueCreditNoteResult:
    return IssueCreditNoteResult(complete, journal_entry_id, journal_entry_required, repair_required, failures, booked_original_id)

  issued = {**credit_note, "status": "sent"}
  customer = credit_note.get("customer")
  customer_name = customer.get("name") if isinstance(customer, Mapping) else None

  if journal_entry_required:
    try:
      journal_entry_id = await _existing_credit_journal_entry(session, company_id, issued)
      # The credit reverses the original's verifikat, so a deferred original that was never booked is booked first, on its own
      # date (accounted#45). A refusal there refuses the credit: never a reversal of a sale the books do not have. An existing
      # credit verifikat (a repair) means this already happened.
      if not journal_entry_id and books_original_first:
        booked = await _book_original_before_credit(
          session, company_id=company_id, user_id=user_id, credit_note=credit_note, original_invoice_id=original_invoice_id, log=log
        )
        if isinstance(booked, CreditNoteIssueFailure):
          failures.append(booked)
          return result(False)
        original_entry_id = booked
        booked_original_id = booked

      if not journal_entry_id:
        voucher_ref = await _original_voucher_ref(session, company_id, original_entry_id, log)
        # Kontantmetodens two steps: an original whose payment booked only the customer's share is credited for that share and
        # for what its payout booked of Skatteverket's, nothing more.
        deduction_booked_sek = None
        if accounting_method == "cash" and any(item.get("deduction_type") for item in credit_note.get("items") or []):
          share = await get_deduction_share_booked_by_payout(
            session, company_id, {"id": original_invoice_id, "journal_entry_id": original_entry_id}, str(credit_note["invoice_date"])[:10]
          )
          if share.code:
            failures.append(CreditNoteIssueFailure(step="journal_entry", reason=_registered_message(share.code), code=share.code, details=share.details))
            return result(False)
          deduction_booked_sek = share.booked_sek
        async with session.begin_nested():
          entry = await create_credit_note_journal_entry(
            session,
            company_id,
            user_id,
            issued,
            entity_type,
            customer_name or None,
            voucher_ref,
            # The posting port's event: the person (or the approved operation) credited the invoice.
            lambda: {"link_basis": link_basis_columns("user_created")},
            {"deductionBookedSek": deduction_booked_sek},
          )
        journal_entry_id = str(entry["id"]) if entry else None
    except PortStub:
      raise
    except Exception as error:
      try:
        journal_entry_id = await _existing_credit_journal_entry(session, company_id, issued)
      except Exception as recovery_error:
        log.error("failed to recover credit note journal entry after create conflict", error=repr(recovery_error), creditNoteId=str(credit_note["id"]))
      if not journal_entry_id:
        log.error("failed to create or recover credit note journal entry on issue", error=repr(error), creditNoteId=str(credit_note["id"]))
        failures.append(CreditNoteIssueFailure(step="journal_entry", reason=_failure_reason(error)))

    if not journal_entry_id:
      if not failures:
        failures.append(CreditNoteIssueFailure(step="journal_entry", reason="Ingen öppen bokföringsperiod hittades för kreditfakturans datum."))
      if booked_original_id:
        # The original's verifikat stands (a sent invoice belongs in the books either way); a retry finds it and posts only
        # the credit.
        failures[-1] = replace(failures[-1], reason=f"{failures[-1].reason} Originalfakturan har bokförts. Försök kreditera igen.")
      return result(False)

    if (str(credit_note["journal_entry_id"]) if credit_note.get("journal_entry_id") else None) != journal_entry_id:
      linked: list[Any] = []
      try:
        async with session.begin_nested():
          linked = (
            await session.execute(
              text("""
                UPDATE invoices SET journal_entry_id = CAST(:j AS uuid)
                WHERE id = CAST(:i AS uuid) AND company_id = CAST(:c AS uuid) AND status = 'sent' RETURNING id
              """),
              {"j": journal_entry_id, "i": str(credit_note["id"]), "c": str(company_id)},
            )
          ).all()
      except DBAPIError as e:
        log.error("failed to link credit note to journal entry", error=str(e.orig), creditNoteId=str(credit_note["id"]), journalEntryId=journal_entry_id)
      if not linked:
        failures.append(CreditNoteIssueFailure(step="journal_link", reason="Kreditfakturan kunde inte kopplas till verifikatet."))
        return result(False, repair_required=True)

    if accounting_method == "accrual":
      try:
        cancelled = await cancel_schedules_for_source(
          session, company_id, user_id, invoice_id=str(original_invoice["id"]), reversal_date=str(credit_note["invoice_date"])
        )
        if cancelled.failed_reversals > 0:
          failures.append(
            CreditNoteIssueFailure(
              step="accrual_schedules", reason="En eller flera periodiseringsverifikat kunde inte vändas. Kontrollera Bokföring > Periodiseringar."
            )
          )
      except PortStub:
        raise
      except Exception as error:
        log.warning("failed to cancel accrual schedules for credited invoice", error=repr(error))
        failures.append(CreditNoteIssueFailure(step="accrual_schedules", reason=_failure_reason(error)))
      if failures:
        return result(False, repair_required=True)

  original_status_changed = False
  if original_invoice.get("status") != "credited":
    moved, error = await mark_original_invoice_credited(session, company_id, original_invoice_id)
    if not moved:
      log.error(
        "failed to mark original invoice as credited",
        error=str(error) if error else None,
        code=getattr(error, "code", None),
        originalInvoiceId=original_invoice_id,
        creditNoteId=str(credit_note["id"]),
      )
      failures.append(CreditNoteIssueFailure(step="original_status", reason="Originalfakturan kunde inte markeras som krediterad."))
      return result(False, repair_required=journal_entry_required and bool(journal_entry_id))
    original_status_changed = True

  # A befarad kundförlust reserve on the credited invoice is no longer needed (Dr 1519 / Cr 6352 in the credit note's period).
  await release_doubtful_reserve_after_change(
    session,
    company_id,
    user_id,
    {"invoiceId": original_invoice_id, "entryDate": str(credit_note["invoice_date"])[:10], "trigger": "credit_note"},
  )

  if original_status_changed:
    try:
      await event_bus.emit(event(CreditNoteCreated(credit_note=issued, company_id=str(company_id), user_id=str(user_id))), session=session)
    except PortStub:
      raise
    except Exception as error:
      log.warning("credit_note.created emit failed after completed issuance", error=repr(error))

  return result(True)
