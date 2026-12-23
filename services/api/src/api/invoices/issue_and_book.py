# ruff: noqa: TRY400 (failures are logged at error with the error attached, as the TS log.error did)
"""src/lib/invoices/issue-and-book-invoice.ts and the manual half of invoice-deliveries.ts (ported early by
invoicing.api.01): issuing a draft invoice without sending an email, and the steps every issuance shares.

  mark_invoice_sent_and_book   draft -> sent (CAS on status), then the revenue verifikat on the book-at-issue path;
                               a failed booking puts the draft back (restore_unbooked_draft) and reports it
  issue_and_book_invoice       payee snapshot, payment-account and seller-VAT guards, the F-number, then the above,
                               then finish_issued_invoice
  finish_issued_invoice        archive the PDF (linked to the verifikat), record the manual delivery, emit
                               invoice.sent
  record_manual_invoice_delivery   the `record_manual_invoice_delivery` RPC (db_objects python_service), with the
                               `authorize_invoice_delivery_service_actor` check it ran

Journal writes go through api.bookkeeping (create_invoice_journal_entry -> engine). Each step that the TS ran as its
own PostgREST statement runs in a savepoint, so a refused statement is reported, not a poisoned transaction.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.accruals_from_invoices import create_schedules_for_customer_invoice
from api.bookkeeping.booking_mode import books_invoices_on_issue
from api.bookkeeping.document_service import upload_document
from api.bookkeeping.invoice_entries import create_invoice_journal_entry
from api.bookkeeping.rows import pg_row
from api.common.error_messages import get_error_message
from api.common.port_stub import PortStub
from api.companies.entity_type import resolve_company_entity_type
from api.events.bus import event_bus
from api.events.types import InvoiceSent, event
from api.invoices.invoice_customer import invoice_lacks_customer
from api.invoices.numbering import ensure_invoice_number
from api.invoices.payee import snapshot_invoice_payee
from api.invoices.payment_accounts import has_required_invoice_payment_account, invoice_requires_payment_account
from api.invoices.pdf_filename import invoice_pdf_filename
from api.invoices.render_invoice_pdf import render_invoice_pdf_buffer
from api.invoices.seller_vat_number import has_required_seller_vat_number

_log = structlog.get_logger("invoice.issue")


@dataclass(frozen=True, slots=True)
class IssuePartialFailure:
  step: str
  reason: str


@dataclass(slots=True)
class IssueResult:
  """IssueAndBookResult / MarkSentAndBookResult: ok with the verifikat id (None when nothing was booked) and the
  partial failures, or a registry error code."""

  ok: bool
  journal_entry_id: str | None = None
  partial_failures: list[IssuePartialFailure] = field(default_factory=list)
  error_code: str | None = None
  details: dict[str, Any] | None = None
  reason: str | None = None
  booking_error: BaseException | None = None


class InvoiceDeliverySnapshotError(Exception):
  pass


def _is_real_invoice(invoice: Mapping[str, Any]) -> bool:
  return not invoice.get("document_type") or invoice.get("document_type") == "invoice"


def _sorted_items(invoice: Mapping[str, Any]) -> list[dict[str, Any]]:
  return sorted(invoice.get("items") or [], key=lambda item: item.get("sort_order") or 0)


def _customer_name(invoice: Mapping[str, Any]) -> str | None:
  customer = invoice.get("customer")
  return customer.get("name") if isinstance(customer, Mapping) else None


async def record_manual_invoice_delivery(
  session: AsyncSession, *, company_id: UUID | str, user_id: UUID | str, invoice_id: str, sent_at: Any = None
) -> dict[str, Any]:
  """The manual (marked_sent) delivery of an invoice that left Fortknox without an email. The actor must be a
  writable member (owner, admin, member) and the invoice in a sent state; refusals raise
  InvoiceDeliverySnapshotError with the TS's message."""
  try:
    async with session.begin_nested():
      allowed = (
        await session.execute(
          text("""
            SELECT EXISTS (SELECT 1 FROM company_members cm WHERE cm.company_id = CAST(:c AS uuid)
              AND cm.user_id = CAST(:u AS uuid) AND cm.role IN ('owner', 'admin', 'member'))
          """),
          {"c": str(company_id), "u": str(user_id)},
        )
      ).scalar_one()
      if not allowed:
        raise InvoiceDeliverySnapshotError("Failed to persist manual invoice delivery: invoice delivery actor is not a writable company member")
      sent_state = (
        await session.execute(
          text("""
            SELECT EXISTS (SELECT 1 FROM invoices i WHERE i.id = CAST(:i AS uuid) AND i.company_id = CAST(:c AS uuid)
              AND i.status IN ('sent', 'overdue', 'partially_paid', 'paid', 'credited'))
          """),
          {"i": str(invoice_id), "c": str(company_id)},
        )
      ).scalar_one()
      if not sent_state:
        raise InvoiceDeliverySnapshotError("Failed to persist manual invoice delivery: invoice is not in a manually sent state")
      row = (
        (
          await session.execute(
            text("""
              INSERT INTO invoice_deliveries (company_id, user_id, invoice_id, channel, status, sent_at)
              VALUES (CAST(:c AS uuid), CAST(:u AS uuid), CAST(:i AS uuid), 'manual', 'marked_sent', COALESCE(CAST(CAST(:s AS text) AS timestamptz), now()))
              RETURNING *
            """),
            # p_sent_at is the TS's ISO string; a datetime is sent as its ISO text.
            {"c": str(company_id), "u": str(user_id), "i": str(invoice_id), "s": sent_at.isoformat() if hasattr(sent_at, "isoformat") else sent_at},
          )
        )
        .mappings()
        .one()
      )
  except DBAPIError as e:
    raise InvoiceDeliverySnapshotError(f"Failed to persist manual invoice delivery: {e.orig}") from e
  return pg_row(row)


async def archive_issued_invoice_pdf(
  session: AsyncSession,
  *,
  company_id: UUID | str,
  user_id: UUID | str,
  invoice: Mapping[str, Any],
  settings: Mapping[str, Any],
  journal_entry_id: str | None,
  original_invoice_number: str | None = None,
  log: Any = _log,
) -> IssuePartialFailure | None:
  """Render the issued invoice (status sent) and archive it as a system document linked to the verifikat. Never
  raises: a failure is the `pdf_archive` partial failure (the invoice is issued either way)."""
  try:
    rendered = await render_invoice_pdf_buffer(
      invoice={**invoice, "status": "sent"},
      customer=invoice["customer"],
      items=_sorted_items(invoice),
      company=settings,
      original_invoice_number=original_invoice_number,
      payment_account_required=invoice_requires_payment_account(invoice),
    )
    filename = invoice_pdf_filename(
      company_name=settings.get("company_name"),
      customer_name=invoice["customer"].get("name"),
      invoice_number=invoice.get("invoice_number"),
      invoice_id=str(invoice["id"]),
      invoice_date=str(invoice["invoice_date"]) if invoice.get("invoice_date") is not None else None,
      document_type=invoice.get("document_type"),
      is_credit_note=bool(invoice.get("credited_invoice_id")),
    )
    metadata: dict[str, Any] = {"upload_source": "system"}
    if journal_entry_id:
      metadata["journal_entry_id"] = journal_entry_id
    async with session.begin_nested():
      await upload_document(session, user_id, company_id, {"name": filename, "buffer": rendered.buffer, "type": "application/pdf"}, metadata)
    return None
  except PortStub:
    raise
  except Exception as err:
    log.error("failed to archive invoice PDF on mark-sent", error=repr(err))
    return IssuePartialFailure(step="pdf_archive", reason="Fakturans PDF kunde inte arkiveras.")


async def restore_unbooked_draft(session: AsyncSession, company_id: UUID | str, invoice_id: str, log: Any = _log) -> bool:
  """Put an issued-but-unbooked invoice back to draft (CAS on sent + no verifikat). The F-number stays on the row."""
  try:
    async with session.begin_nested():
      rows = (
        await session.execute(
          text("""
            UPDATE invoices SET status = 'draft'
            WHERE id = CAST(:i AS uuid) AND company_id = CAST(:c AS uuid) AND status = 'sent' AND journal_entry_id IS NULL
            RETURNING id
          """),
          {"i": str(invoice_id), "c": str(company_id)},
        )
      ).all()
  except DBAPIError as e:
    log.error("failed to restore the draft of an unbooked invoice", error=str(e.orig))
    return False
  return len(rows) > 0


async def mark_invoice_sent_and_book(
  session: AsyncSession,
  *,
  company_id: UUID | str,
  user_id: UUID | str,
  invoice: dict[str, Any],
  settings: Mapping[str, Any],
  log: Any = _log,
  custom_lines: Sequence[Mapping[str, Any]] | None = None,
) -> IssueResult:
  invoice_id = str(invoice["id"])
  if invoice_lacks_customer(invoice):
    return IssueResult(ok=False, error_code="INVOICE_CUSTOMER_MISSING")

  entity_type = await resolve_company_entity_type(session, company_id, settings.get("entity_type"))

  try:
    async with session.begin_nested():
      updated = (
        await session.execute(
          text("UPDATE invoices SET status = 'sent' WHERE id = CAST(:i AS uuid) AND company_id = CAST(:c AS uuid) AND status = 'draft' RETURNING id"),
          {"i": invoice_id, "c": str(company_id)},
        )
      ).all()
  except DBAPIError as e:
    log.error("invoice status update to sent failed", error=str(e.orig))
    return IssueResult(ok=False, error_code="INVOICE_MARK_SENT_STATUS_FAILED")
  if not updated:
    return IssueResult(ok=False, error_code="INVOICE_MARK_SENT_RACE")

  real = _is_real_invoice(invoice)
  books_at_issue = books_invoices_on_issue(settings)
  journal_entry_id: str | None = None
  partial_failures: list[IssuePartialFailure] = []
  booking_reason = "Fakturans verifikat kunde inte skapas."
  booking_error: BaseException | None = None

  if custom_lines and (not real or not books_at_issue):
    log.warning("issue: custom lines ignored (not on accrual book-at-issue path)", invoiceId=invoice_id, lineCount=len(custom_lines))

  if real and books_at_issue:
    try:
      if custom_lines:
        log.info("issue: booking user-edited custom lines", invoiceId=invoice_id, userId=str(user_id), lineCount=len(custom_lines))
      async with session.begin_nested():
        journal_entry = await create_invoice_journal_entry(
          session,
          company_id,
          user_id,
          invoice,
          entity_type,
          _customer_name(invoice),
          {"customLines": list(custom_lines)} if custom_lines else None,
        )
      if journal_entry:
        journal_entry_id = str(journal_entry["id"])
        if not custom_lines:
          accrual = await create_schedules_for_customer_invoice(
            session, company_id, user_id, invoice, list(invoice.get("items") or []), journal_entry_id, entity_type
          )
          if accrual.failed > 0:
            log.error("accrual schedule creation failed on issue", failed=accrual.failed)
            partial_failures.append(IssuePartialFailure(step="accrual_schedules", reason=f"{accrual.failed} periodisering(ar) kunde inte skapas"))
        try:
          async with session.begin_nested():
            await session.execute(
              text("UPDATE invoices SET journal_entry_id = CAST(:j AS uuid) WHERE id = CAST(:i AS uuid)"), {"j": journal_entry_id, "i": invoice_id}
            )
        except DBAPIError as e:
          log.error("issue: journal_entry_id link to invoice failed", error=str(e.orig), journalEntryId=journal_entry_id)
          partial_failures.append(IssuePartialFailure(step="journal_link", reason="Verifikatet skapades men kunde inte kopplas till fakturan."))
      else:
        booking_reason = "Ingen öppen bokföringsperiod hittades för fakturans datum."
    except PortStub:
      raise
    except Exception as err:
      log.error("failed to create invoice journal entry on issue", error=repr(err))
      booking_error = err
      message = get_error_message(err)
      booking_reason = message if isinstance(message, str) else booking_reason

  if real and books_at_issue and not journal_entry_id:
    await restore_unbooked_draft(session, company_id, invoice_id, log)
    return IssueResult(ok=False, error_code="INVOICE_MARK_SENT_BOOK_FAILED", reason=booking_reason, booking_error=booking_error)

  return IssueResult(ok=True, journal_entry_id=journal_entry_id, partial_failures=partial_failures)


async def finish_issued_invoice(
  session: AsyncSession,
  *,
  company_id: UUID | str,
  user_id: UUID | str,
  invoice: Mapping[str, Any],
  settings: Mapping[str, Any],
  journal_entry_id: str | None,
  record_delivery: bool,
  log: Any = _log,
  original_invoice_number: str | None = None,
) -> list[IssuePartialFailure]:
  failures: list[IssuePartialFailure] = []
  if _is_real_invoice(invoice):
    pdf_failure = await archive_issued_invoice_pdf(
      session, company_id=company_id, user_id=user_id, invoice=invoice, settings=settings, journal_entry_id=journal_entry_id, log=log
    )
    if pdf_failure:
      failures.append(pdf_failure)
  if record_delivery:
    try:
      await record_manual_invoice_delivery(session, company_id=company_id, user_id=user_id, invoice_id=str(invoice["id"]))
    except InvoiceDeliverySnapshotError as err:
      log.error("failed to record manual invoice delivery", error=str(err))
      failures.append(IssuePartialFailure(step="delivery_history", reason="Utskicket kunde inte sparas i fakturans historik."))
  await event_bus.emit(event(InvoiceSent(invoice={**invoice, "status": "sent"}, company_id=str(company_id), user_id=str(user_id))), session=session)
  return failures


async def issue_and_book_invoice(
  session: AsyncSession,
  *,
  company_id: UUID | str,
  user_id: UUID | str,
  invoice: dict[str, Any],
  settings: Mapping[str, Any],
  log: Any = _log,
  custom_lines: Sequence[Mapping[str, Any]] | None = None,
  paid_at_issue: str | None = None,
) -> IssueResult:
  """Issue a draft without an email: the guards, the F-number, mark sent and book, archive, delivery, event.
  `paid_at_issue` is the settlement account of a kontantfaktura; this file's delta (invoicing.delta.11) ports that path."""
  if paid_at_issue is not None:
    raise PortStub("src/lib/invoices/issue-and-book-invoice.ts:paidAtIssue")
  if invoice_lacks_customer(invoice):
    return IssueResult(ok=False, error_code="INVOICE_CUSTOMER_MISSING")

  snapshot = await snapshot_invoice_payee(session, company_id, invoice)
  if not snapshot.ok:
    return IssueResult(ok=False, error_code=snapshot.code, details=snapshot.details)
  invoice["payment_details"] = snapshot.payee

  if not has_required_invoice_payment_account(settings, invoice):
    return IssueResult(ok=False, error_code="INVOICE_SEND_PAYMENT_ACCOUNT_MISSING", details={"currency": invoice.get("currency")})
  if not has_required_seller_vat_number(settings, invoice):
    return IssueResult(ok=False, error_code="INVOICE_SEND_VAT_NUMBER_MISSING")

  try:
    async with session.begin_nested():
      await ensure_invoice_number(session, company_id, invoice)
  except PortStub:
    raise
  except Exception as err:
    log.error("failed to assign invoice number on mark-sent", error=repr(err))
    return IssueResult(ok=False, error_code="INVOICE_CREATE_NUMBER_ASSIGN_FAILED")

  issued = await mark_invoice_sent_and_book(
    session, company_id=company_id, user_id=user_id, invoice=invoice, settings=settings, log=log, custom_lines=custom_lines
  )
  if not issued.ok:
    return IssueResult(ok=False, error_code=issued.error_code)
  if any(f.step == "journal_link" for f in issued.partial_failures):
    return IssueResult(ok=False, error_code="INVOICE_MARK_SENT_REPAIR_REQUIRED", details={"failure_steps": ["journal_link"]})

  issued.partial_failures.extend(
    await finish_issued_invoice(
      session,
      company_id=company_id,
      user_id=user_id,
      invoice=invoice,
      settings=settings,
      journal_entry_id=issued.journal_entry_id,
      record_delivery=True,
      log=log,
    )
  )
  return IssueResult(ok=True, journal_entry_id=issued.journal_entry_id, partial_failures=issued.partial_failures)
