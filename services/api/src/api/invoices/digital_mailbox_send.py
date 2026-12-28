"""Port of src/lib/invoices/digital-mailbox-send.ts: sending a customer invoice to the customer's Kivra or Billo mailbox.

The order is the Peppol send's (peppol_send_service): every check that can refuse runs first and changes nothing; then a draft
is issued through issue_and_book_invoice, the one issue path every door runs (numbered, status sent, its verifikat posted, the
PDF archived as underlag), fail closed; only then does the document leave Fortknox. A delivery that fails after the issue leaves
an issued invoice and a failed dispatch: sending again is a resend of the issued invoice, never a second issue.

Recipients: a Swedish company by its organisationsnummer (Kivra Företag, Billo business mailbox); a private person, or a sole
trader whose organisationsnummer is the owner's personnummer, by the personnummer. The recipient's mailbox is checked (the
provider's match) before anything is issued, so an unreachable customer leaves the draft as it was.

Every attempt, sent or failed, is a digital_mailbox_dispatches row: how the invoice reached its customer. A sent row is also the
unit the usage statements count, and past what the month includes a send waits for the usage gate
(billing.service.usage_gate_refusal).

Answers and rows are mappings with the TypeScript's keys. The providers and the company's connection live in the channels module
(api.notifications.digital_mailboxes).
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from structlog import get_logger

from api.billing import service as billing_service
from api.bookkeeping.credit_note_state import is_credit_note_document
from api.bookkeeping.rows import pg_row
from api.common.invariants.org_number import is_legal_person_org_number, normalize_org_number
from api.common.js_error import js_slice
from api.common.port_stub import PortStub
from api.currency.currency_utils import is_kronor_currency
from api.customers.protect_personal_number import reveal_stored_customer_personal_number
from api.invoices.amount_due import invoice_amount_due
from api.invoices.issue_and_book import issue_and_book_invoice
from api.invoices.matchable_statuses import OWED_INVOICE_STATUSES
from api.invoices.payment_rows import invoice_payment_reference, invoice_prints_bankgiro, invoice_prints_plusgiro
from api.invoices.pdf_filename import invoice_pdf_filename
from api.invoices.render_invoice_pdf import render_invoice_pdf_buffer
from api.invoices.rows import select_invoice_with_customer_and_items, select_one
from api.money import from_double
from api.notifications import digital_mailboxes
from api.onboarding import service as onboarding_service

_log = get_logger(__name__)

# Statuses an invoice can be sent to a mailbox from: a draft (issued on the way) or an issued, unpaid one.
_SENDABLE_STATUSES = frozenset(("draft", *OWED_INVOICE_STATUSES))


def invoice_mailbox_block(invoice: Mapping[str, Any]) -> str | None:
  """invoiceMailboxBlock: why the invoice itself cannot go to a mailbox, or None."""
  if (invoice.get("document_type") or "invoice") != "invoice" or is_credit_note_document(invoice):
    return "DIGITAL_MAILBOX_INVOICE_NOT_SENDABLE"
  if invoice.get("status") not in _SENDABLE_STATUSES:
    return "DIGITAL_MAILBOX_INVOICE_NOT_SENDABLE"
  # Kivra and Billo take payment details in kronor only.
  return None if is_kronor_currency(invoice.get("currency")) else "DIGITAL_MAILBOX_CURRENCY_UNSUPPORTED"


def invoice_mailbox_recipient(customer: Mapping[str, Any] | None) -> dict[str, str] | None:
  """invoiceMailboxRecipient: whom the invoice is addressed to at the provider. A Swedish legal person by its
  organisationsnummer; a sole trader (organisationsnummer that is a personnummer) and a private person by the twelve-digit
  personnummer."""
  if not customer:
    return None
  if customer.get("customer_type") == "swedish_business":
    identifier = normalize_org_number(customer.get("org_number"))
    if not identifier:
      return None
    if is_legal_person_org_number(identifier):
      return {"kind": "company", "orgNumber": identifier}
  elif customer.get("customer_type") == "individual":
    try:
      identifier = reveal_stored_customer_personal_number(customer.get("personal_number"))
    except PortStub:
      raise
    except Exception:
      return None
  else:
    return None
  personnummer = digital_mailboxes.personnummer12(identifier)
  return {"kind": "person", "personnummer": personnummer} if personnummer else None


def invoice_mailbox_payment(invoice: Mapping[str, Any], settings: Mapping[str, Any], language: str) -> dict[str, Any] | None:
  """invoiceMailboxPayment: how the invoice is paid, as the mailbox shows it: the giro the PDF prints (the invoice's own payee
  first) and the OCR when the PDF prints one, else the invoice number. None when the PDF prints no Swedish giro or nothing is
  due: the invoice then goes as a document."""
  payee = invoice.get("payment_details")
  source = settings if payee is None else payee
  giro = {**settings, "bankgiro": source.get("bankgiro"), "plusgiro": source.get("plusgiro")}
  amount = invoice_amount_due(invoice, settings)
  if amount <= 0 or not invoice.get("invoice_number"):
    return None
  if invoice_prints_bankgiro(giro):
    method = "bankgiro"
  elif invoice_prints_plusgiro(giro):
    method = "plusgiro"
  else:
    return None
  printed = invoice_payment_reference(giro, invoice["invoice_number"], language)
  if not printed.reference:
    return None
  return {
    "amount": from_double(amount),
    "dueDate": invoice["due_date"],
    "method": method,
    "account": giro[method].strip(),
    "reference": printed.reference,
    "referenceType": printed.type,
  }


async def _record_dispatch(
  session: AsyncSession,
  company_id: Any,
  user_id: Any,
  log: Any,
  *,
  provider: str,
  invoice_id: str,
  recipient_kind: str,
  status: str,
  provider_ref: str | None = None,
  error_code: str | None = None,
  error_message: str | None = None,
) -> str | None:
  try:
    async with session.begin_nested():
      dispatch_id = await session.scalar(
        text("""
          INSERT INTO digital_mailbox_dispatches
            (company_id, provider, invoice_id, recipient_kind, status, provider_ref, error_code, error_message, sent_by)
          VALUES (CAST(:c AS uuid), :provider, CAST(:i AS uuid), :kind, :status, :ref, :code, :message, CAST(:u AS uuid))
          RETURNING id
        """),
        {
          "c": str(company_id),
          "provider": provider,
          "i": invoice_id,
          "kind": recipient_kind,
          "status": status,
          "ref": provider_ref,
          "code": error_code,
          "message": js_slice(error_message, 500) if error_message else None,
          "u": str(user_id),
        },
      )
  except DBAPIError as err:
    # The delivery happened (or failed) regardless; a lost log row is an operator's problem, not a reason to report the send
    # differently.
    log.error("digital mailbox dispatch could not be recorded", error=str(err.orig), invoiceId=invoice_id)  # noqa: TRY400 (the traceback would carry the row)
    return None
  return str(dispatch_id)


@dataclass(frozen=True, slots=True)
class _Ready:
  sender: Any
  tenant_ref: str
  invoice: dict[str, Any]
  recipient: dict[str, str]
  settings: dict[str, Any]


def _sender_of(provider: str) -> Any:
  configured = digital_mailboxes.get_digital_mailbox_providers().get(provider)
  return configured.get("sender") if configured else None


def _refused(code: str, **more: Any) -> dict[str, Any]:
  return {"ok": False, "code": code, **more}


async def _preflight(session: AsyncSession, company_id: Any, invoice_id: str, provider: str, log: Any) -> _Ready | dict[str, Any]:
  """mailboxSendPreflight: every check of the send that can refuse, in the send's order, changing nothing: the provider, the
  demo company, the company's active sending, the usage gate, the invoice, its recipient and the recipient's mailbox (the
  provider's match, a read there), the company settings."""
  sender = _sender_of(provider)
  if not sender:
    return _refused("DIGITAL_MAILBOX_NOT_CONFIGURED")
  if await onboarding_service.is_sandbox_company(session, company_id):
    return _refused("DIGITAL_MAILBOX_SANDBOX")

  connection = await digital_mailboxes.get_connection(session, company_id, provider)
  # Off, waiting for the provider's approval, or declined: the refusal says which.
  if connection is None or not digital_mailboxes.is_active_sender(connection):
    return {"ok": False, **digital_mailboxes.sending_not_active_refusal(provider, connection)}
  tenant_ref = connection["tenant_ref"]
  # Every send is a billable unit, a resend too: past what the month includes it waits for a subscription and an admin's
  # acceptance.
  gate = await billing_service.usage_gate_refusal(session, company_id, f"{provider}_send")
  if gate:
    return {"ok": False, **gate}

  invoice = await select_invoice_with_customer_and_items(session, invoice_id, company_id)
  if invoice is None:
    return _refused("INVOICE_NOT_FOUND")
  block = invoice_mailbox_block(invoice)
  if block:
    return _refused(block, details={"status": invoice["status"]})
  recipient = invoice_mailbox_recipient(invoice["customer"])
  if recipient is None:
    return _refused("DIGITAL_MAILBOX_RECIPIENT_UNIDENTIFIED")

  try:
    if not await sender.is_reachable(tenant_ref, recipient):
      return _refused("DIGITAL_MAILBOX_RECIPIENT_NOT_REACHABLE", details={"recipient_kind": recipient["kind"]})
  except PortStub:
    raise
  except Exception as err:
    log.warning("digital mailbox recipient match failed", invoiceId=invoice_id, provider=provider, reason=str(err))
    return _refused("DIGITAL_MAILBOX_PROVIDER_FAILED")

  settings = await select_one(session, "SELECT * FROM company_settings WHERE company_id = CAST(:c AS uuid)", {"c": str(company_id)})
  if settings is None:
    return _refused("INVOICE_SEND_COMPANY_SETTINGS_MISSING")
  return _Ready(sender=sender, tenant_ref=tenant_ref, invoice=invoice, recipient=recipient, settings=settings)


async def check_invoice_mailbox_send(session: AsyncSession, company_id: Any, invoice_id: str, provider: str, *, log: Any = None) -> dict[str, Any]:
  """checkInvoiceMailboxSend: whether send_invoice_to_digital_mailbox would go ahead, without issuing or sending anything: the
  same checks, refused with the same codes, or `{ok: True, data: {provider, recipient_kind, will_issue}}` (will_issue for a
  draft: the send numbers, issues and books it before it leaves). An agent's staged send runs it, so a customer the mailbox
  cannot reach is refused before anyone approves."""
  ready = await _preflight(session, company_id, invoice_id, provider, log or _log)
  if not isinstance(ready, _Ready):
    return ready
  return {"ok": True, "data": {"provider": provider, "recipient_kind": ready.recipient["kind"], "will_issue": ready.invoice["status"] == "draft"}}


async def send_invoice_to_digital_mailbox(
  session: AsyncSession, company_id: Any, user_id: Any, invoice_id: str, provider: str, *, log: Any = None
) -> dict[str, Any]:
  """sendInvoiceToDigitalMailbox: `{ok: True, data: {dispatch_id, provider, provider_ref, recipient_kind, issued,
  journal_entry_id}}` (issued when this call numbered and booked the draft), or `{ok: False, code, details?, messageSv?,
  messageEn?, remediation?, bookingError?}`."""
  log = log or _log
  ready = await _preflight(session, company_id, invoice_id, provider, log)
  if not isinstance(ready, _Ready):
    return ready
  invoice, settings, recipient_kind = ready.invoice, ready.settings, ready.recipient["kind"]

  issued = False
  journal_entry_id: str | None = None
  if invoice["status"] == "draft":
    result = await issue_and_book_invoice(session, company_id=company_id, user_id=user_id, invoice=invoice, settings=settings, log=log)
    if not result.ok:
      refusal = _refused(result.error_code or "INTERNAL_ERROR")
      if result.details:
        refusal["details"] = result.details
      if result.message_sv:
        refusal |= {"messageSv": result.message_sv, "messageEn": result.message_en}
      if result.booking_error is not None:
        refusal["bookingError"] = result.booking_error
      return refusal
    issued = True
    journal_entry_id = result.journal_entry_id
    # The number, the frozen payee and the status are on the row now.
    invoice = await select_invoice_with_customer_and_items(session, invoice_id, company_id) or invoice

  customer = invoice["customer"]
  language = "en" if customer.get("language") == "en" else "sv"
  items = sorted(invoice.get("items") or [], key=lambda item: item["sort_order"])

  async def fail(code: str, message: str) -> dict[str, Any]:
    await _record_dispatch(
      session,
      company_id,
      user_id,
      log,
      provider=provider,
      invoice_id=invoice_id,
      recipient_kind=recipient_kind,
      status="failed",
      error_code=code,
      error_message=message,
    )
    return _refused(code, details={"issued": issued, "journal_entry_id": journal_entry_id})

  try:
    rendered = await render_invoice_pdf_buffer(
      invoice={**invoice, "status": "sent" if invoice["status"] == "draft" else invoice["status"]}, customer=customer, items=items, company=settings
    )
  except PortStub:
    raise
  except Exception:
    log.exception("invoice pdf render failed for digital mailbox send", invoiceId=invoice_id)
    return await fail("DIGITAL_MAILBOX_SEND_FAILED", "pdf render failed")

  invoice_number = invoice.get("invoice_number") or ""
  document, sent_from = ("Invoice", "from") if language == "en" else ("Faktura", "från")
  try:
    receipt = await ready.sender.send_invoice(
      ready.tenant_ref,
      ready.recipient,
      {
        "subject": f"{document} {invoice_number} {sent_from} {settings.get('company_name') or ''}".strip(),
        "generatedAt": invoice["invoice_date"],
        "invoiceNumber": invoice_number,
        "pdf": {
          "name": invoice_pdf_filename(
            company_name=settings.get("company_name"),
            customer_name=customer.get("name"),
            invoice_number=invoice.get("invoice_number"),
            invoice_id=str(invoice["id"]),
            invoice_date=invoice["invoice_date"],
          ),
          "bytes": rendered.buffer,
        },
        "payment": invoice_mailbox_payment(invoice, settings, language),
      },
    )
  except PortStub:
    raise
  except Exception as err:
    message = str(err)
    log.warning("digital mailbox invoice send failed", invoiceId=invoice_id, provider=provider, reason=message)
    if isinstance(err, digital_mailboxes.DigitalMailboxApiError) and (err.status == 413 or err.provider_code == "too_large"):
      return await fail("DIGITAL_MAILBOX_DOCUMENT_TOO_LARGE", message)
    return await fail("DIGITAL_MAILBOX_SEND_FAILED", message)

  dispatch_id = await _record_dispatch(
    session,
    company_id,
    user_id,
    log,
    provider=provider,
    invoice_id=invoice_id,
    recipient_kind=recipient_kind,
    status="sent",
    provider_ref=receipt["providerRef"],
  )
  return {
    "ok": True,
    "data": {
      "dispatch_id": dispatch_id,
      "provider": provider,
      "provider_ref": receipt["providerRef"],
      "recipient_kind": recipient_kind,
      "issued": issued,
      "journal_entry_id": journal_entry_id,
    },
  }


async def list_invoice_mailbox_dispatches(session: AsyncSession, company_id: Any, invoice_id: str) -> list[dict[str, Any]]:
  """listInvoiceMailboxDispatches: the invoice's sends to a mailbox, newest first."""
  rows = await session.execute(
    text("""
      SELECT id, provider, recipient_kind, status, error_code, created_at FROM digital_mailbox_dispatches
      WHERE company_id = CAST(:c AS uuid) AND invoice_id = CAST(:i AS uuid) ORDER BY created_at DESC
    """),
    {"c": str(company_id), "i": invoice_id},
  )
  return [pg_row(row) for row in rows.mappings()]


async def invoice_mailbox_options(session: AsyncSession, company_id: Any, invoice_id: str) -> list[dict[str, Any]] | None:
  """invoiceMailboxOptions: the mailbox channels the editor offers for this invoice: `{provider, available, reason}` for each
  provider whose sending this company activated. Local checks only, no provider call: the recipient's mailbox is matched at
  send. None when the company has no such invoice."""
  invoice = await select_invoice_with_customer_and_items(session, invoice_id, company_id)
  if invoice is None:
    return None
  options: list[dict[str, Any]] = []
  for provider in ("kivra", "billo"):
    if not _sender_of(provider):
      continue
    connection = await digital_mailboxes.get_connection(session, company_id, provider)
    if (connection or {}).get("send_state") != "active":
      continue
    reason = invoice_mailbox_block(invoice)
    if reason is None and invoice_mailbox_recipient(invoice["customer"]) is None:
      reason = "DIGITAL_MAILBOX_RECIPIENT_UNIDENTIFIED"
    options.append({"provider": provider, "available": reason is None, "reason": reason})
  return options
