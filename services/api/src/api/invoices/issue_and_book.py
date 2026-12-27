# ruff: noqa: TRY400 (failures are logged at error with the error attached, as the TS log.error did)
"""src/lib/invoices/issue-and-book-invoice.ts and the manual half of invoice-deliveries.ts (ported early by
invoicing.api.01, at head by invoicing.delta.03): issuing a draft invoice without sending an email, and the steps every
issuance shares.

  issuable                     whether this draft can be issued: the one answer of mark-sent, the email send, bulk
                               Bokför and the digital mailboxes
  email_refusal                whether a document can go out by email
  lacks_moms_ruta              the draft states no moms_ruta although it should (v1 mark-sent and v1 send refuse it)

  mark_invoice_sent_and_book   draft -> sent (CAS on status), then the revenue verifikat on the book-at-issue path;
                               a failed booking puts the draft back (restore_unbooked_draft) and reports it. A
                               kontantfaktura (`paid_at_issue`) is settled in full instead (_settle_at_issue)
  issue_and_book_invoice       the paid-at-issue refusals, the payee snapshot, issuable, the F-number, then the above,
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

from api.bookkeeping.accruals_from_invoices import ACCRUAL_RELEASE_FAILED_WARNING, create_schedules_for_customer_invoice
from api.bookkeeping.booking_mode import issue_books_document
from api.bookkeeping.credit_note_state import is_credit_note_document
from api.bookkeeping.document_service import upload_document
from api.bookkeeping.invoice_entries import create_invoice_journal_entry
from api.bookkeeping.link_stamp import link_basis_columns
from api.bookkeeping.rows import pg_row
from api.common.error_messages import get_error_message
from api.common.port_stub import PortStub
from api.companies.entity_type import resolve_company_entity_type
from api.invoices.invoice_customer import invoice_lacks_customer
from api.invoices.invoice_parties import invoice_parties_verdict
from api.invoices.invoice_sent_event import emit_invoice_sent
from api.invoices.numbering import ensure_invoice_number, invoice_numbering_failure
from api.invoices.paid_at_issue import paid_at_issue_block_reason
from api.invoices.paid_at_issue_accounts import paid_at_issue_account_refusal
from api.invoices.payee import snapshot_invoice_payee
from api.invoices.payment_accounts import has_required_invoice_payment_account, invoice_requires_payment_account
from api.invoices.pdf_filename import invoice_pdf_filename
from api.invoices.render_invoice_pdf import render_invoice_pdf_buffer
from api.invoices.seller_vat_number import has_required_seller_vat_number
from api.money import round_ore, to_double

_log = structlog.get_logger("invoice.issue")


@dataclass(frozen=True, slots=True)
class IssuePartialFailure:
  step: str
  reason: str


@dataclass(slots=True)
class IssueResult:
  """IssueAndBookResult / MarkSentAndBookResult: ok with the verifikat id (None when nothing was booked) and the
  partial failures, or a registry error code. `message_sv`/`message_en` are a sentence written for the user (the series
  refusal names its numbers). With INVOICE_MARK_SENT_BOOK_FAILED, `reason` says in Swedish why no verifikat was posted and
  `booking_error` is the engine's thrown refusal, so a door can answer with the engine's own code."""

  ok: bool
  journal_entry_id: str | None = None
  partial_failures: list[IssuePartialFailure] = field(default_factory=list)
  error_code: str | None = None
  details: dict[str, Any] | None = None
  reason: str | None = None
  booking_error: BaseException | None = None
  message_sv: str | None = None
  message_en: str | None = None


@dataclass(frozen=True, slots=True)
class IssueRefusal:
  """Why a door refuses, as a code of the error registry."""

  code: str
  details: dict[str, Any] | None = None


class InvoiceDeliverySnapshotError(Exception):
  pass


def issuable(invoice: Mapping[str, Any], settings: Mapping[str, Any]) -> IssueRefusal | None:
  """Whether this draft can be issued. Each door asks before a number is taken, and after the payee snapshot: the payment
  account reads the frozen payee. A linked credit note has its own issue step, so a door routes it there first (a door
  without one refuses it); what reaches this question with a total below zero has no original to name (ML 17 kap 22 §).

  The seller's and the buyer's name and address (ML 17 kap 24 § p.5-6) are read off the joined customer and the lines'
  deductions: every door selects the customer with its address columns and the items with deduction_type."""
  if is_credit_note_document(invoice):
    return IssueRefusal("INVOICE_CREDIT_NOTE_NOT_ISSUABLE")
  if not has_required_invoice_payment_account(settings, invoice):
    return IssueRefusal("INVOICE_SEND_PAYMENT_ACCOUNT_MISSING", {"currency": invoice.get("currency")})
  if not has_required_seller_vat_number(settings, invoice):
    return IssueRefusal("INVOICE_SEND_VAT_NUMBER_MISSING")
  parties = invoice_parties_verdict(invoice, invoice.get("customer"), settings)
  if parties == "seller_missing":
    return IssueRefusal("INVOICE_SEND_SELLER_ADDRESS_MISSING")
  if parties == "buyer_missing":
    return IssueRefusal("INVOICE_SEND_BUYER_ADDRESS_MISSING")
  return None


def email_refusal(invoice: Mapping[str, Any]) -> IssueRefusal | None:
  """Whether a document can go out by email. A följesedel travels with the goods: it is marked sent, never emailed."""
  return IssueRefusal("INVOICE_SEND_DELIVERY_NOTE") if invoice.get("document_type") == "delivery_note" else None


def lacks_moms_ruta(invoice: Mapping[str, Any], settings: Mapping[str, Any]) -> bool:
  """A draft with no moms_ruta that is not a sale with no ruta to state: an imported draft, as every write path stamps one.
  Two sales have none: a momsfri sale (a seller outside the VAT register and no VAT on the row) and an outside_scope row
  without VAT (a räntefaktura). `exempt` alone does not say the first: it also comes from an imported 0 % line, and from a
  seller leaving the register with a VAT-bearing draft open. PATCH with items re-derives the header, so those have a way
  out. No other door reads the column, so it is not part of issuable."""
  if invoice.get("moms_ruta"):
    return False
  # Number(undefined) is NaN, Number(null) is 0: a row read without its VAT says nothing about having none.
  no_vat = "vat_amount" in invoice and to_double(invoice["vat_amount"] or 0) == 0
  momsfri_sale = settings.get("vat_registered") is False and invoice.get("vat_treatment") == "exempt" and no_vat
  outside_scope = invoice.get("vat_treatment") == "outside_scope" and no_vat
  return not momsfri_sale and not outside_scope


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
  """Render the issued invoice (status sent, or paid for a kontantfaktura: its underlag is the paid receipt, BETALD with
  the date) and archive it as a system document linked to the verifikat. Never raises: a failure is the `pdf_archive`
  partial failure (the invoice is issued either way)."""
  try:
    rendered = await render_invoice_pdf_buffer(
      invoice={**invoice, "status": "paid" if invoice.get("status") == "paid" else "sent"},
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
      is_credit_note=is_credit_note_document(invoice),
    )
    # The invoice's own PDF on the invoice's own verifikat.
    metadata: dict[str, Any] = {"upload_source": "system", "linkBasis": link_basis_columns("system_derived")}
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
  paid_at_issue: str | None = None,
) -> IssueResult:
  """The issue step every path runs BEFORE an invoice reaches anyone. Fail closed: when the verifikat is not posted, the
  status goes back to draft and the result is not ok, so no caller delivers, or reports as sent, an invoice the ledger does
  not have. Deferred booking (#967) and kontantmetoden flip the status without a verifikat."""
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

  # A kontantfaktura is paid at issue: its one verifikat is the payment's cash entry, never a registration entry on 1510.
  if paid_at_issue is not None:
    return await _settle_at_issue(
      session,
      company_id=company_id,
      user_id=user_id,
      invoice=invoice,
      settings=settings,
      log=log,
      settlement_account_number=paid_at_issue,
      entity_type=entity_type,
    )

  # Only a faktura books at issue (not proformas, quotes or delivery notes): the same predicate the send dialog describes
  # the outcome with.
  books_on_issue = issue_books_document(invoice, settings)
  journal_entry_id: str | None = None
  partial_failures: list[IssuePartialFailure] = []
  booking_reason = "Fakturans verifikat kunde inte skapas."
  booking_error: BaseException | None = None

  if custom_lines and not books_on_issue:
    log.warning("issue: custom lines ignored (not on accrual book-at-issue path)", invoiceId=invoice_id, lineCount=len(custom_lines))

  if books_on_issue:
    # The posting port's event: the person issued the invoice (a staged approval, an API key or the recurring run resolve
    # to their own basis in link_basis_columns).
    def posting() -> dict[str, Any]:
      return {"link_basis": link_basis_columns("user_created")}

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
          {"customLines": list(custom_lines), "posting": posting} if custom_lines else {"posting": posting},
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
          # An upplupen intäkt (17xx) posts all its months now: one that could not leaves 17xx credited without its revenue
          # until retried.
          if accrual.releases_failed > 0:
            partial_failures.append(IssuePartialFailure(step="accrual_releases", reason=ACCRUAL_RELEASE_FAILED_WARNING["message_sv"]))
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

  if books_on_issue and not journal_entry_id:
    await restore_unbooked_draft(session, company_id, invoice_id, log)
    return IssueResult(ok=False, error_code="INVOICE_MARK_SENT_BOOK_FAILED", reason=booking_reason, booking_error=booking_error)

  return IssueResult(ok=True, journal_entry_id=journal_entry_id, partial_failures=partial_failures)


async def _settle_at_issue(
  session: AsyncSession,
  *,
  company_id: UUID | str,
  user_id: UUID | str,
  invoice: dict[str, Any],
  settings: Mapping[str, Any],
  log: Any,
  settlement_account_number: str,
  entity_type: str,
) -> IssueResult:
  """The kontantfaktura's half of the issue step (crm#1281): the invoice was just flipped to 'sent' by the compare-and-set,
  so settle it in full on its fakturadatum to the chosen account, booking the sale and the payment as one cash verifikat
  (recognize_sale_at_payment: the kontantmetoden shape in either method).

  Fail closed like the registration path: when the payment is refused the settlement has already cancelled anything it
  posted, nothing is booked, and the invoice goes back to draft. On success the in-memory row reads paid, so the archived
  PDF is the receipt the customer gets."""
  # Imported here: the settlement's sale-first step books through book_service, which imports this module.
  from api.invoices.settle_invoice_payment import settle_invoice_payment

  invoice_id = str(invoice["id"])
  remaining = invoice.get("remaining_amount")
  if remaining is None:
    remaining = round_ore(to_double(invoice["total"]) - to_double(invoice.get("paid_amount") or 0))
  try:
    async with session.begin_nested():
      settled = await settle_invoice_payment(
        session,
        company_id,
        user_id,
        invoice={**invoice, "status": "sent"},
        payment_amount_in_invoice_currency=remaining,
        payment_date=str(invoice["invoice_date"])[:10],
        accounting_method=settings.get("accounting_method") or "accrual",
        entity_type=entity_type,
        settlement_account_number=settlement_account_number,
        payment_source="manual",
        recognize_sale_at_payment=True,
      )
  except PortStub:
    raise
  except Exception as err:
    log.error("kontantfaktura: settlement at issue threw", error=repr(err))
    await restore_unbooked_draft(session, company_id, invoice_id, log)
    message = get_error_message(err)
    return IssueResult(ok=False, error_code="INVOICE_MARK_SENT_BOOK_FAILED", reason=message if isinstance(message, str) else None, booking_error=err)

  if not settled["ok"]:
    await restore_unbooked_draft(session, company_id, invoice_id, log)
    code = settled["code"]
    if code == "BOOKKEEPING_ERROR":
      message = get_error_message(settled["error"])
      return IssueResult(
        ok=False, error_code="INVOICE_MARK_SENT_BOOK_FAILED", reason=message if isinstance(message, str) else None, booking_error=settled["error"]
      )
    # INVOICE_PAID_LINES_UNBALANCED and INVOICE_PAID_ORE_LEFT refuse caller-supplied rows, which the kontantfaktura has
    # none of, and SALE_FIRST_REFUSED never comes: the cash entry books its sale itself. Fail closed if they ever do.
    if code in ("UPDATE_FAILED", "INVOICE_PAID_LINES_UNBALANCED", "INVOICE_PAID_ORE_LEFT", "SALE_FIRST_REFUSED"):
      log.error("kontantfaktura: settlement at issue failed", code=code, error=repr(settled.get("error")))
      return IssueResult(ok=False, error_code="INVOICE_MARK_SENT_BOOK_FAILED")
    return IssueResult(ok=False, error_code=code)

  # The issue's tail (archive, delivery, invoice.sent) renders from this row.
  invoice.update(status=settled["newStatus"], paid_amount=settled["newPaidAmount"], remaining_amount=settled["newRemaining"], paid_at=settled["paidAt"])
  return IssueResult(ok=True, journal_entry_id=settled["journalEntryId"])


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
) -> list[IssuePartialFailure]:
  """The tail of an issue that went through: archive the PDF as underlag, record the delivery when the invoice was
  delivered outside Fortknox's email (mark-sent, Peppol), and emit invoice.sent. Also how a door finishes an invoice that is
  issued and booked but whose own delivery failed (the verifikat is never undone), then without the delivery record."""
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
  await emit_invoice_sent(session, company_id=company_id, user_id=user_id, invoice=invoice, settings=settings, log=log)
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

  `paid_at_issue` is the settlement account of a kontantfaktura (crm#1281, paid_at_issue.py): the invoice is paid when it
  is issued, to this account on the fakturadatum. The issue books no registration verifikat; the payment books the one cash
  verifikat, in either accounting method. Refused before anything changes for a document that cannot be issued paid and for
  an account outside 19xx, 1686 and the company's store payment-method accounts."""
  if invoice_lacks_customer(invoice):
    return IssueResult(ok=False, error_code="INVOICE_CUSTOMER_MISSING")

  # Refused here, for every door, before the payee is frozen or a number taken, so nothing has changed when it refuses.
  if paid_at_issue is not None:
    reason = paid_at_issue_block_reason(invoice, custom_lines=custom_lines)
    if reason:
      return IssueResult(ok=False, error_code="INVOICE_PAID_AT_ISSUE_NOT_ALLOWED", details={"reason": reason})
    account_refusal = await paid_at_issue_account_refusal(session, company_id, paid_at_issue)
    if account_refusal:
      return IssueResult(ok=False, error_code="INVOICE_PAID_AT_ISSUE_ACCOUNT_NOT_ALLOWED", details=account_refusal)

  snapshot = await snapshot_invoice_payee(session, company_id, invoice)
  if not snapshot.ok:
    return IssueResult(ok=False, error_code=snapshot.code, details=snapshot.details)
  invoice["payment_details"] = snapshot.payee

  refused = issuable(invoice, settings)
  if refused:
    return IssueResult(ok=False, error_code=refused.code, details=refused.details)

  # Assign the number only after all payment-instruction guards pass.
  try:
    async with session.begin_nested():
      await ensure_invoice_number(session, company_id, invoice)
  except PortStub:
    raise
  except Exception as err:
    log.error("failed to assign invoice number on mark-sent", error=repr(err))
    failure = invoice_numbering_failure(err, "INVOICE_CREATE_NUMBER_ASSIGN_FAILED")
    return IssueResult(ok=False, error_code=failure.code, details=failure.details, message_sv=failure.message_sv, message_en=failure.message_en)

  issued = await mark_invoice_sent_and_book(
    session,
    company_id=company_id,
    user_id=user_id,
    invoice=invoice,
    settings=settings,
    log=log,
    custom_lines=custom_lines,
    paid_at_issue=paid_at_issue,
  )
  if not issued.ok:
    return issued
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
