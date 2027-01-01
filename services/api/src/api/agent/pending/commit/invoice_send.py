"""The approvals that send an invoice or mark it sent (from src/lib/pending-operations/commit.ts)."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from api.agent.pending.commit.invoices import load_invoice
from api.agent.pending.commit.results import (
  Approval,
  ExecutorResult,
  customer_missing_result,
  in_savepoint,
  log,
  message_sv,
  read_row,
  registry_refusal,
  thrown_message,
)
from api.bookkeeping.credit_note_state import is_credit_note_document
from api.bookkeeping.document_service import link_to_journal_entry
from api.bookkeeping.link_stamp import link_basis_columns
from api.bookkeeping.service import is_bookkeeping_error
from api.common.api_schemas.invoices import MarkInvoiceSentPaidAtIssueSchema
from api.common.structured_errors import get_error_entry
from api.common.zod import js_trim, safe_parse
from api.integrations.payment_links import apply_payment_link_to_invoice
from api.invoices.digital_mailbox_send import send_invoice_to_digital_mailbox
from api.invoices.email_recipients import (
  exceeds_invoice_email_recipient_limit,
  invoice_email_recipient_count,
  resolve_invoice_email_recipients,
  resolve_invoice_reply_to,
)
from api.invoices.invoice_attachments import InvoiceAttachmentRefusal, link_invoice_attachments, load_invoice_email_attachments
from api.invoices.invoice_customer import invoice_lacks_customer
from api.invoices.invoice_deliveries import reserve_invoice_delivery, send_tracked_invoice_email
from api.invoices.invoice_sent_event import emit_invoice_sent
from api.invoices.issue_and_book import (
  IssueRefusal,
  archive_issued_invoice_pdf,
  email_refusal,
  issuable,
  issue_and_book_invoice,
  mark_invoice_sent_and_book,
  restore_unbooked_draft,
)
from api.invoices.matchable_statuses import OWED_INVOICE_STATUSES
from api.invoices.numbering import InvoiceNumberSeriesBehindError, ensure_invoice_number
from api.invoices.payee import snapshot_invoice_payee
from api.invoices.payment_accounts import describe_missing_invoice_payment_account, invoice_requires_payment_account
from api.invoices.pdf_filename import invoice_pdf_filename
from api.invoices.render_invoice_pdf import render_invoice_pdf_buffer
from api.mailer.invoice_sender import resolve_invoice_sender
from api.mailer.invoice_templates import InvoiceEmailData, generate_invoice_email_html, generate_invoice_email_subject, generate_invoice_email_text
from api.mailer.service import get_email_service


class _WarnLog:
  """The log the payment link helper writes its non-blocking warnings to."""

  def warn(self, message: str, *args: Any) -> None:
    log.warning(message, context=args[0] if args else None)


def _credit_note_refusal(invoice: Mapping[str, Any]) -> ExecutorResult:
  """A kreditfaktura is issued and delivered by its own doors. 409, so the dispatcher consumes the operation."""
  status = invoice["status"]
  if status == "cancelled":
    code = "INVOICE_SEND_CANCELLED"
  elif status != "draft":
    code = "INVOICE_SEND_CREDIT_NOTE_ISSUED"
  else:
    code = "INVOICE_SEND_CREDIT_NOTE_DRAFT" if invoice.get("credited_invoice_id") else "INVOICE_CREDIT_NOTE_NOT_ISSUABLE"
  step = (
    " Hämta PDF:en med gnubok_get_invoice_pdf och se med gnubok_get_invoice_deliveries om den har levererats."
    if code == "INVOICE_SEND_CREDIT_NOTE_ISSUED"
    else ""
  )
  return {"error": message_sv(code) + step, "errorCode": code, "status": 409}


def _issue_refusal(refusal: IssueRefusal, currency: str) -> ExecutorResult:
  if refusal.code == "INVOICE_SEND_PAYMENT_ACCOUNT_MISSING":
    return {"error": describe_missing_invoice_payment_account(currency)["sv"], "errorCode": refusal.code, "status": 400}
  return registry_refusal(refusal.code)


async def _company_settings(approval: Approval) -> dict[str, Any] | None:
  settings, _ = await read_row(approval.session, "SELECT * FROM company_settings WHERE company_id = :c", {"c": approval.company_id})
  return settings


async def _send_to_mailbox(approval: Approval, invoice_id: str, provider: str) -> ExecutorResult:
  """The invoice page's send to the customer's digital mailbox. A delivery that fails after a draft was booked on issue leaves the verifikat
  posted: failed_partial carries it, and sending again resends the issued invoice."""
  outcome = await send_invoice_to_digital_mailbox(approval.session, approval.company_id, approval.user_id, invoice_id, provider, log=log)
  if outcome["ok"]:
    return {"data": {"invoice_id": invoice_id, "channel": provider, **outcome["data"]}}
  booking_error = outcome.get("bookingError")
  if booking_error is not None and is_bookkeeping_error(booking_error):
    raise booking_error
  details = outcome.get("details")
  refusal = registry_refusal(outcome["code"], data=details)
  if outcome.get("messageSv") is not None:
    refusal["error"] = outcome["messageSv"]
  posted = (details or {}).get("journal_entry_id")
  if isinstance(posted, str):
    refusal["partialPostedIds"] = {"journal_entry_id": posted}
  return refusal


def _not_sendable(invoice: Mapping[str, Any]) -> ExecutorResult | None:
  if is_credit_note_document(invoice):
    return _credit_note_refusal(invoice)
  not_emailed = email_refusal(invoice)
  if not_emailed:
    return _issue_refusal(not_emailed, invoice["currency"])
  # Issued already: the status flip below would take it back to 'sent'.
  if invoice["status"] in (*OWED_INVOICE_STATUSES, "paid", "credited", "written_off"):
    return {"error": "Invoice has already been sent", "status": 409}
  # Keeps its F-number (ML 17 kap 24 §) but is not a valid faktura.
  if invoice["status"] == "cancelled":
    return {"error": message_sv("INVOICE_SEND_CANCELLED"), "status": 400}
  if invoice_lacks_customer(invoice):
    return customer_missing_result()
  email = invoice["customer"].get("email")
  return None if email and js_trim(email) else {"error": "Customer has no email address", "status": 400}


@dataclass(slots=True)
class _Sending:
  """An email send past its first checks."""

  approval: Approval
  invoice: dict[str, Any]
  company: dict[str, Any]
  items: list[dict[str, Any]]
  recipients: dict[str, Any]
  payment_account_required: bool

  @property
  def invoice_id(self) -> str:
    return str(self.invoice["id"])

  @property
  def owner(self) -> dict[str, Any]:
    return {"company_id": self.approval.company_id, "user_id": self.approval.user_id}

  async def render(self, **shown: Any) -> bytes:
    rendered = await render_invoice_pdf_buffer(
      invoice={**self.invoice, **shown},
      customer=self.invoice["customer"],
      items=self.items,
      company=self.company,
      payment_account_required=self.payment_account_required,
    )
    return rendered.buffer


async def _prepare(approval: Approval, invoice: dict[str, Any]) -> tuple[_Sending | None, ExecutorResult | None]:
  company = await _company_settings(approval)
  if company is None:
    return None, {"error": "Company settings missing", "status": 500}
  # Freeze the chosen bank account's payee at issue (no-op without a choice).
  payment_account_required = invoice_requires_payment_account(invoice)
  payee = await snapshot_invoice_payee(approval.session, approval.company_id, invoice)
  if not payee.ok:
    return None, {"error": message_sv(payee.code or "", "Bankkontot på fakturan kan inte längre användas."), "status": 400}
  invoice["payment_details"] = payee.payee
  refused = issuable(invoice, company)
  if refused:
    return None, _issue_refusal(refused, invoice["currency"])
  customer = invoice["customer"]
  recipients = resolve_invoice_email_recipients(
    to=customer["email"],
    configured_cc=company.get("invoice_email_cc_addresses"),
    configured_bcc=company.get("invoice_email_bcc_addresses"),
    customer_cc=customer.get("invoice_email_cc_addresses"),
    customer_bcc=customer.get("invoice_email_bcc_addresses"),
  )
  if exceeds_invoice_email_recipient_limit(recipients):
    fallback = f"Ett fakturautskick får inte ha {invoice_email_recipient_count(recipients)} mottagare."
    return None, {"error": message_sv("INVOICE_SEND_TOO_MANY_RECIPIENTS", fallback), "status": 400}
  items = sorted(invoice.get("items") or [], key=lambda item: item.get("sort_order") or 0)
  return _Sending(approval, invoice, company, items, recipients, payment_account_required), None


async def _attachments(sending: _Sending) -> tuple[Sequence[Any], ExecutorResult | None]:
  """The documents named at staging are attached now, then the whole set is read before a number is taken (crm#1269)."""
  session, company_id, requested = sending.approval.session, sending.approval.company_id, sending.approval.params.get("attachment_document_ids")
  ids = [id_ for id_ in requested if isinstance(id_, str)] if isinstance(requested, list) else []
  if ids:
    linked = await link_invoice_attachments(session, company_id, sending.invoice_id, ids)
    if isinstance(linked, InvoiceAttachmentRefusal):
      return [], registry_refusal(linked.code)
  loaded = await load_invoice_email_attachments(session, company_id, sending.invoice_id)
  return ([], registry_refusal(loaded)) if isinstance(loaded, str) else (loaded, None)


async def commit_send_invoice(approval: Approval) -> ExecutorResult:
  """Email a draft invoice. Every check runs before an F-number is taken, and the invoice is issued and booked before the email leaves."""
  invoice_id, channel = approval.params.get("invoice_id"), approval.params.get("channel") or "email"
  if channel in ("kivra", "billo"):
    return await _send_to_mailbox(approval, str(invoice_id), channel)
  if channel != "email":
    return {"error": "Invalid channel", "errorCode": "VALIDATION_ERROR", "status": 400}
  if not get_email_service().is_configured():
    return {"error": "Email service not configured", "status": 500}
  invoice = await load_invoice(approval, invoice_id)
  if invoice is None:
    return {"error": "Invoice not found", "status": 404}
  if refused := _not_sendable(invoice):
    return refused
  sending, refused = await _prepare(approval, invoice)
  if sending is None:
    return refused or {}

  # Proves the PDF pipeline before an F-number is taken: a render that fails later would leave a gap in the series.
  if not invoice["invoice_number"]:
    try:
      await in_savepoint(approval, sending.render(invoice_number="F-PREVIEW"))
    except Exception as err:
      log.error("preflight PDF render failed before invoice number assignment (agent send)", invoiceId=sending.invoice_id, error=thrown_message(err))
      return {"error": message_sv("INVOICE_SEND_PDF_RENDER_FAILED"), "status": 500}
  attachments, refused = await _attachments(sending)
  if refused:
    return refused
  try:
    delivery_id = await in_savepoint(approval, reserve_invoice_delivery(approval.session, **sending.owner, invoice_id=sending.invoice_id))
  except Exception as err:
    log.error("failed to reserve invoice delivery before agent number assignment", invoiceId=sending.invoice_id, error=thrown_message(err))
    return {"error": "Utskicksinformationen kunde inte sparas. Ingen e-post skickades.", "status": 500}
  try:
    await in_savepoint(approval, ensure_invoice_number(approval.session, approval.company_id, invoice))
  except InvoiceNumberSeriesBehindError as err:
    return {"error": err.message, "errorCode": err.code, "status": 409}
  except Exception as err:
    return {"error": f"Failed to assign invoice number: {thrown_message(err)}", "status": 500}
  return await _issue_and_email(sending, attachments, delivery_id)


async def _not_delivered(sending: _Sending, entry_id: str | None, when_nothing_booked: ExecutorResult) -> ExecutorResult:
  """Issued but not emailed. With nothing booked the draft is restored; a posted verifikat is never undone, so the invoice stays issued, finished
  like mark-sent, and failed_partial carries the verifikat."""
  session, invoice = sending.approval.session, sending.invoice
  if not entry_id and await restore_unbooked_draft(session, sending.approval.company_id, sending.invoice_id, log):
    return when_nothing_booked
  if (invoice.get("document_type") or "invoice") == "invoice":
    await archive_issued_invoice_pdf(session, **sending.owner, invoice=invoice, settings=sending.company, journal_entry_id=entry_id, log=log)
  await emit_invoice_sent(session, **sending.owner, invoice=invoice, settings=sending.company, log=log)
  refusal = registry_refusal("INVOICE_SEND_ISSUED_NOT_DELIVERED", status=502)
  if entry_id:
    refusal["partialPostedIds"] = {"journal_entry_id": entry_id}
  return refusal


async def _issue_and_email(sending: _Sending, attachments: Sequence[Any], delivery_id: str) -> ExecutorResult:
  approval, invoice, company = sending.approval, sending.invoice, sending.company
  session, company_id, customer = approval.session, approval.company_id, invoice["customer"]
  # Now that the number exists, so the button and the QR code carry the link. A failure never blocks the send.
  link = await apply_payment_link_to_invoice(session, str(company_id), str(approval.user_id), invoice, _WarnLog())
  link_failure = link.get("failure")
  if link_failure:
    log.warning("payment link creation failed on agent send", invoiceId=sending.invoice_id, reason=link_failure)
  # As if already sent: the stored 'draft' would stamp the customer's PDF with UTKAST.
  pdf = await sending.render(status="sent")

  # Before the delivery, and fail closed: a refused verifikat leaves the draft and sends nothing, and the compare-and-set stops a concurrent
  # issuer before it emails.
  issued = await mark_invoice_sent_and_book(session, **sending.owner, invoice=invoice, settings=company, log=log)
  if not issued.ok:
    if issued.error_code == "INVOICE_MARK_SENT_RACE":
      return {"error": "Invoice has already been sent", "status": 409}
    return _book_refusal(issued)
  entry_id = issued.journal_entry_id

  reply_to = resolve_invoice_reply_to(company, approval.user_email)
  email = InvoiceEmailData(invoice={**invoice, "status": "sent"}, customer=customer, company=company, reply_to=reply_to)
  try:
    result = await in_savepoint(
      approval,
      send_tracked_invoice_email(
        session,
        email_service=get_email_service(),
        **sending.owner,
        invoice_id=sending.invoice_id,
        delivery_id=delivery_id,
        to=sending.recipients["to"],
        cc=sending.recipients["cc"],
        bcc=sending.recipients["bcc"],
        subject=generate_invoice_email_subject(email),
        html=generate_invoice_email_html(email),
        text_body=generate_invoice_email_text(email),
        reply_to=reply_to,
        from_name=company.get("company_name"),
        from_=await resolve_invoice_sender(session, company_id, company.get("company_name")),
        filename=invoice_pdf_filename(
          company_name=company.get("company_name"),
          customer_name=customer.get("name"),
          invoice_number=invoice["invoice_number"],
          invoice_id=sending.invoice_id,
          invoice_date=str(invoice["invoice_date"]) if invoice.get("invoice_date") else None,
          document_type=invoice.get("document_type"),
          is_credit_note=False,
        ),
        pdf_buffer=pdf,
        extra_attachments=attachments,
      ),
    )
  except Exception as err:
    log.error("failed to persist invoice delivery snapshot before agent send", invoiceId=sending.invoice_id, error=thrown_message(err))
    return await _not_delivered(sending, entry_id, {"error": "Utskicksinformationen kunde inte sparas. Ingen e-post skickades.", "status": 500})
  if result.tracking_warning:
    log.warning("agent invoice delivery snapshot requires reconciliation", deliveryId=result.delivery_id, warning=result.tracking_warning)
  if not result.success:
    return await _not_delivered(sending, entry_id, {"error": f"Failed to send email: {result.error}", "status": 500})

  if (invoice.get("document_type") or "invoice") == "invoice" and entry_id:
    try:
      await in_savepoint(approval, link_to_journal_entry(session, company_id, result.document_id, entry_id, link_basis_columns("system_derived")))
    except Exception as err:
      # The invoice is with the customer: never a reason to fail.
      log.warning("sent invoice PDF could not be linked to its verifikat", journalEntryId=entry_id, error=thrown_message(err))
  await emit_invoice_sent(session, **sending.owner, invoice=invoice, settings=company, log=log)
  warnings = [
    *(["Betalningslänken kunde inte skapas. Fakturan skickades utan betalningslänk."] if link_failure else []),
    *(["Delivery history requires reconciliation."] if result.tracking_warning else []),
    *(failure.reason for failure in issued.partial_failures),
  ]
  return {
    "data": {
      "message": f"Invoice {invoice['invoice_number']} sent to {customer['email']}",
      **({"warning": " ".join(warnings)} if warnings else {}),
    }
  }


def _book_refusal(issued: Any) -> ExecutorResult:
  """No verifikat was posted. The engine's own refusal goes to the dispatcher, which maps it with its Swedish text."""
  if issued.booking_error is not None and is_bookkeeping_error(issued.booking_error):
    raise issued.booking_error
  code = issued.error_code or "UNKNOWN_ERROR"
  entry = get_error_entry(code)
  error = issued.reason if issued.reason is not None else message_sv(code, "Fakturan kunde inte bokföras.")
  return {"error": error, "errorCode": code, "status": entry.http_status if entry else 500}


async def commit_mark_invoice_sent(approval: Approval) -> ExecutorResult:
  """The dashboard's issue step without an email; with `paid_at_issue` the kontantfaktura (crm#1281), one cash verifikat with the invoice ending
  paid."""
  params = approval.params
  parsed = safe_parse(MarkInvoiceSentPaidAtIssueSchema, {name: params[name] for name in ("paid_at_issue",) if name in params})
  if not parsed.success:
    return {"error": "Betalkontot måste vara ett kontonummer med fyra siffror, till exempel 1930.", "status": 400}
  paid_at_issue = parsed.data.paid_at_issue
  invoice = await load_invoice(approval, params.get("invoice_id"))
  if invoice is None:
    return {"error": "Invoice not found", "status": 404}
  if is_credit_note_document(invoice):
    return _credit_note_refusal(invoice)
  if invoice["status"] != "draft":
    return {"error": "Only draft invoices can be marked as sent", "status": 409}
  # Before the number is taken (crm#263): the draft stays deletable.
  if invoice_lacks_customer(invoice):
    return customer_missing_result()
  settings = await _company_settings(approval)
  if settings is None:
    return {"error": "Company settings missing", "status": 500}
  issued = await issue_and_book_invoice(
    approval.session,
    company_id=approval.company_id,
    user_id=approval.user_id,
    invoice=invoice,
    settings=settings,
    log=log,
    paid_at_issue=paid_at_issue.account_number if paid_at_issue else None,
  )
  if not issued.ok:
    return _mark_sent_refusal(issued, invoice["currency"])
  warnings = [failure.reason for failure in issued.partial_failures]
  return {
    "data": {
      "status": "paid" if paid_at_issue else "sent",
      "journal_entry_id": issued.journal_entry_id,
      **({"warning": " ".join(warnings)} if warnings else {}),
    }
  }


def _mark_sent_refusal(issued: Any, currency: str) -> ExecutorResult:
  code = issued.error_code or "UNKNOWN_ERROR"
  match code:
    case "INVOICE_CUSTOMER_MISSING":
      return customer_missing_result()
    case "INVOICE_SEND_PAYMENT_ACCOUNT_MISSING" | "INVOICE_SEND_VAT_NUMBER_MISSING":
      return _issue_refusal(IssueRefusal(code), currency)
    case "INVOICE_NUMBER_SERIES_BEHIND":
      return {"error": issued.message_sv or message_sv(code), "errorCode": code, "status": 409}
    case "INVOICE_CREATE_NUMBER_ASSIGN_FAILED":
      return {"error": "Failed to assign invoice number", "status": 500}
    case "INVOICE_MARK_SENT_RACE":
      return {"error": "Only draft invoices can be marked as sent", "status": 409}
    case "INVOICE_MARK_SENT_STATUS_FAILED":
      return {"error": "Failed to update invoice status", "status": 500}
    case "INVOICE_MARK_SENT_BOOK_FAILED":
      return _book_refusal(issued)
    case _:
      refusal = registry_refusal(code)
      if issued.message_sv:
        refusal["error"] = issued.message_sv
      return refusal
