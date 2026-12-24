# ruff: noqa: TRY400 (failures are logged at error with the error attached, as the TS log.error did)
"""src/lib/invoices/resend-invoice.ts (ported early by invoicing.api.15): "Skicka igen", emailing an issued invoice to the
customer again (crm#1339).

The attachment is the exact file the customer was first emailed, read from the archive and checked against its stored
SHA-256, never a re-render. An invoice Fortknox never emailed has no such file and is refused; its PDF download is the way
to hand it over.

Same recipients as the invoice send (the customer, the company's and the customer's fixed CC and BCC) and the files the
invoice carries. The subject is marked "Kopia:" and the message says when the original went out. The send is recorded as a
new email delivery pointing at the archived document. Nothing else changes: no status, no sent_at, no verifikat, no event,
and no reminder (a påminnelse is its own flow with its own fee and wording)."""

from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub
from api.common.zod import js_trim
from api.invoices.archived_invoice_pdf import load_archived_invoice_pdf
from api.invoices.email_recipients import (
  EMAIL_PATTERN,
  exceeds_invoice_email_recipient_limit,
  invoice_email_recipient_count,
  resolve_invoice_email_recipients,
  resolve_invoice_reply_to,
)
from api.invoices.invoice_attachments import load_invoice_email_attachments
from api.invoices.invoice_customer import invoice_lacks_customer
from api.invoices.invoice_deliveries import ArchivedDocument, reserve_invoice_delivery, send_tracked_invoice_email
from api.invoices.issue_and_book import InvoiceDeliverySnapshotError
from api.invoices.resend_eligibility import is_invoice_resend_eligible
from api.invoices.rows import CUSTOMER_JSON, select_one
from api.logging import Logger
from api.mailer.invoice_sender import resolve_invoice_sender
from api.mailer.invoice_templates import (
  InvoiceEmailCopyOf,
  InvoiceEmailData,
  generate_invoice_email_html,
  generate_invoice_email_subject,
  generate_invoice_email_text,
)
from api.mailer.service import EmailService


@dataclass(frozen=True, slots=True)
class ResendInvoiceResult:
  delivery_id: str
  message_id: str | None
  recipient_counts: dict[str, int]
  tracking_warning: str | None = None


@dataclass(frozen=True, slots=True)
class ResendRefusal:
  code: str
  details: dict[str, Any] | None = None


async def _read_one(session: AsyncSession, sql: str, params: dict[str, Any]) -> dict[str, Any] | None:
  """A single row; an unreadable one is answered as a missing one, as the TS did."""
  try:
    async with session.begin_nested():
      return await select_one(session, sql, params)
  except DBAPIError:
    return None


async def resend_invoice_email(
  session: AsyncSession,
  *,
  email_service: EmailService,
  company_id: UUID,
  user_id: UUID,
  user_email: str | None,
  invoice_id: str,
  log: Logger,
) -> ResendInvoiceResult | ResendRefusal:
  invoice = await _read_one(
    session,
    f"SELECT i.*, {CUSTOMER_JSON} AS customer FROM invoices i WHERE i.id = CAST(:id AS uuid) AND i.company_id = CAST(:c AS uuid)",
    {"id": invoice_id, "c": str(company_id)},
  )
  if invoice is None:
    return ResendRefusal("INVOICE_NOT_FOUND")
  if not is_invoice_resend_eligible(invoice):
    return ResendRefusal("INVOICE_RESEND_NOT_ELIGIBLE", {"currentStatus": invoice["status"]})
  if invoice_lacks_customer(invoice):
    return ResendRefusal("INVOICE_CUSTOMER_MISSING")
  customer = invoice["customer"]
  address = js_trim(customer.get("email") or "")
  if not address or not EMAIL_PATTERN.search(address):
    return ResendRefusal("INVOICE_SEND_NO_CUSTOMER_EMAIL", {"customerId": customer["id"]})

  archived = await load_archived_invoice_pdf(session, company_id, invoice_id, log)
  if isinstance(archived, str):
    return ResendRefusal(archived)

  company = await _read_one(session, "SELECT * FROM company_settings WHERE company_id = CAST(:c AS uuid)", {"c": str(company_id)})
  if company is None:
    return ResendRefusal("INVOICE_SEND_COMPANY_SETTINGS_MISSING")

  recipients = resolve_invoice_email_recipients(
    to=customer["email"],
    configured_cc=company.get("invoice_email_cc_addresses"),
    configured_bcc=company.get("invoice_email_bcc_addresses"),
    customer_cc=customer.get("invoice_email_cc_addresses"),
    customer_bcc=customer.get("invoice_email_bcc_addresses"),
  )
  if not recipients["to"]:
    return ResendRefusal("INVOICE_SEND_NO_CUSTOMER_EMAIL", {"customerId": customer["id"]})
  if exceeds_invoice_email_recipient_limit(recipients):
    return ResendRefusal("INVOICE_SEND_TOO_MANY_RECIPIENTS", {"recipient_count": invoice_email_recipient_count(recipients)})

  # Every email delivery of an invoice carries its files (crm#1269).
  extra_attachments = await load_invoice_email_attachments(session, company_id, invoice_id)
  if isinstance(extra_attachments, str):
    return ResendRefusal(extra_attachments)

  try:
    delivery_id = await reserve_invoice_delivery(session, company_id=company_id, user_id=user_id, invoice_id=invoice_id)
  except PortStub:
    raise
  except Exception as err:
    log.error("resend: failed to reserve the delivery", error=repr(err))
    return ResendRefusal("INVOICE_SEND_SNAPSHOT_FAILED", {"retryable": isinstance(err, InvoiceDeliverySnapshotError)})

  reply_to = resolve_invoice_reply_to(company, user_email)
  email_data = InvoiceEmailData(
    invoice=invoice, customer=customer, company=company, reply_to=reply_to, copy_of=InvoiceEmailCopyOf(sent_at=archived.delivery_sent_at)
  )
  try:
    result = await send_tracked_invoice_email(
      session,
      email_service=email_service,
      company_id=company_id,
      user_id=user_id,
      invoice_id=invoice_id,
      delivery_id=delivery_id,
      to=recipients["to"],
      cc=recipients["cc"],
      bcc=recipients["bcc"],
      subject=generate_invoice_email_subject(email_data),
      html=generate_invoice_email_html(email_data),
      text_body=generate_invoice_email_text(email_data),
      reply_to=reply_to,
      from_name=company.get("company_name"),
      from_=await resolve_invoice_sender(session, company_id, company.get("company_name")),
      filename=archived.filename,
      pdf_buffer=archived.content,
      extra_attachments=extra_attachments,
      archived_document=ArchivedDocument(id=archived.document_id, sha256_hash=archived.sha256_hash),
    )
  except PortStub:
    raise
  except Exception as err:
    log.error("resend: failed to persist the delivery snapshot", error=repr(err))
    return ResendRefusal("INVOICE_SEND_SNAPSHOT_FAILED", {"retryable": isinstance(err, InvoiceDeliverySnapshotError)})

  if not result.success:
    log.error("resend: email provider failed", error=result.error or "Unknown", deliveryId=result.delivery_id, trackingWarning=result.tracking_warning)
    return ResendRefusal("INVOICE_SEND_PROVIDER_FAILED", {"retryable": True})
  if result.tracking_warning:
    log.warning("resend: delivery snapshot not finalised", deliveryId=result.delivery_id, warning=result.tracking_warning)

  counts = {"to": len(recipients["to"]), "cc": len(recipients["cc"])}
  log.info("invoice resent", deliveryId=result.delivery_id, messageId=result.message_id, originalDeliveryId=archived.delivery_id, recipientCounts=counts)
  return ResendInvoiceResult(
    delivery_id=result.delivery_id, message_id=result.message_id, recipient_counts=counts, tracking_warning=result.tracking_warning or None
  )
