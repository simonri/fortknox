# ruff: noqa: TRY400 (failures are logged at error with the error attached, as the TS log.error did)
"""src/lib/invoices/issue-credit-note.ts (ported early by invoicing.api.01): the bookkeeping half of issuing a
kreditfaktura. The reversing verifikat when the original reached the ledger (creditNoteNeedsJournalEntry), found
again instead of posted twice on a retry; the link to the credit note (CAS on status sent); the accrual schedules of
the original cancelled (faktureringsmetoden); the original marked credited; credit_note.created emitted.

`complete` False with `repair_required` means a verifikat exists that the rows do not yet reflect: the caller must not
roll the credit note back to draft.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.accruals_service import cancel_schedules_for_source
from api.bookkeeping.booking_mode import credit_note_needs_journal_entry
from api.bookkeeping.invoice_entries import create_credit_note_journal_entry
from api.common.error_messages import get_error_message
from api.common.port_stub import PortStub
from api.events.bus import event_bus
from api.events.types import CreditNoteCreated, event

_log = structlog.get_logger("invoice.credit-note")


@dataclass(frozen=True, slots=True)
class CreditNoteIssueFailure:
  step: str
  reason: str


@dataclass(slots=True)
class IssueCreditNoteResult:
  complete: bool
  journal_entry_id: str | None
  journal_entry_required: bool
  repair_required: bool
  failures: list[CreditNoteIssueFailure] = field(default_factory=list)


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
  return f"{row['voucher_series']}-{row['voucher_number']}"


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
  log: Any = _log,
) -> IssueCreditNoteResult:
  failures: list[CreditNoteIssueFailure] = []
  journal_entry_required = credit_note_needs_journal_entry(accounting_method, original_invoice)
  journal_entry_id: str | None = None
  issued = {**credit_note, "status": "sent"}
  customer = credit_note.get("customer")
  customer_name = customer.get("name") if isinstance(customer, Mapping) else None

  if journal_entry_required:
    try:
      journal_entry_id = await _existing_credit_journal_entry(session, company_id, issued)
      if not journal_entry_id:
        voucher_ref = await _original_voucher_ref(session, company_id, original_invoice.get("journal_entry_id"), log)
        async with session.begin_nested():
          entry = await create_credit_note_journal_entry(session, company_id, user_id, issued, entity_type, customer_name or None, voucher_ref)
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
      return IssueCreditNoteResult(False, journal_entry_id, journal_entry_required, False, failures)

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
        return IssueCreditNoteResult(False, journal_entry_id, journal_entry_required, True, failures)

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
        return IssueCreditNoteResult(False, journal_entry_id, journal_entry_required, True, failures)

  original_status_changed = False
  if original_invoice.get("status") != "credited":
    updated: list[Any] = []
    try:
      async with session.begin_nested():
        updated = (
          await session.execute(
            text("""
              UPDATE invoices SET status = 'credited'
              WHERE id = CAST(:i AS uuid) AND company_id = CAST(:c AS uuid) AND status IN ('sent', 'paid', 'overdue') RETURNING id
            """),
            {"i": str(original_invoice["id"]), "c": str(company_id)},
          )
        ).all()
    except DBAPIError as e:
      log.error("failed to mark original invoice as credited", error=str(e.orig), originalInvoiceId=str(original_invoice["id"]))
    if not updated:
      failures.append(CreditNoteIssueFailure(step="original_status", reason="Originalfakturan kunde inte markeras som krediterad."))
      return IssueCreditNoteResult(False, journal_entry_id, journal_entry_required, journal_entry_required and bool(journal_entry_id), failures)
    original_status_changed = True

  if original_status_changed:
    try:
      await event_bus.emit(event(CreditNoteCreated(credit_note=issued, company_id=str(company_id), user_id=str(user_id))), session=session)
    except PortStub:
      raise
    except Exception as error:
      log.warning("credit_note.created emit failed after completed issuance", error=repr(error))

  return IssueCreditNoteResult(True, journal_entry_id, journal_entry_required, False, failures)
