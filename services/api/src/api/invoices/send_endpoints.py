"""POST /invoices/{id}/send (port of src/app/api/invoices/[id]/send/route.ts, invoicing.api.01), registered on the
invoices router (api.py imports this module).

Emails a draft invoice (or a kreditfaktura) to its customer. Every guard runs before an F-number is consumed: the
sandbox, the email_send capability, the customer's address, the payee snapshot, the payment account, the seller's
VAT number, the per-send copy recipients. A preflight render proves the PDF pipeline before the number is
allocated, and the delivery row is reserved before it. The invoice is issued and booked before the email leaves
(mark_invoice_sent_and_book, or issue_credit_note for a kreditfaktura), so the customer never holds an invoice the
ledger does not have. An email that fails after issuing either puts an unbooked draft back or, with a posted
verifikat, finishes the invoice as mark-sent does and says it must be delivered by hand.
"""

import json
from typing import Any

from fastapi import Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from starlette.responses import Response

from api.bookkeeping import document_service
from api.bookkeeping.service import is_bookkeeping_error, link_basis_columns
from api.common.api_schemas.invoices import SendInvoiceSchema
from api.common.errors import error_response, error_response_from_code
from api.common.http import PRIVATE_NO_STORE_HEADERS
from api.common.js_error import UNDEFINED
from api.common.port_stub import PortStub
from api.common.route_context import RouteContext, with_route_context
from api.common.zod import ZodValidationError, js_trim, safe_parse, zod_output
from api.companies.capabilities import require_capability
from api.companies.entitlement_keys import CAPABILITY
from api.companies.entity_type import resolve_company_entity_type
from api.integrations.payment_links import apply_payment_link_to_invoice
from api.invoices import service as invoices_service
from api.invoices.collection_forward_hook import schedule_collection_forward_drain
from api.invoices.email_recipients import (
  EMAIL_PATTERN,
  exceeds_invoice_email_recipient_limit,
  find_additional_invoice_recipient_collisions,
  invoice_email_recipient_count,
  resolve_invoice_email_recipients,
  resolve_invoice_reply_to,
)
from api.invoices.endpoints import router
from api.invoices.invoice_attachments import load_invoice_email_attachments
from api.invoices.invoice_customer import invoice_lacks_customer
from api.invoices.invoice_deliveries import reserve_invoice_delivery, send_tracked_invoice_email
from api.invoices.invoice_sent_event import emit_invoice_sent
from api.invoices.issue_and_book import (
  InvoiceDeliverySnapshotError,
  IssuePartialFailure,
  archive_issued_invoice_pdf,
  email_refusal,
  issuable,
  mark_invoice_sent_and_book,
  restore_unbooked_draft,
)
from api.invoices.issue_credit_note import credit_issue_failure_code, issue_credit_note
from api.invoices.numbering import ensure_invoice_number, invoice_numbering_failure
from api.invoices.payee import snapshot_invoice_payee
from api.invoices.payment_accounts import invoice_requires_payment_account
from api.invoices.pdf_filename import invoice_pdf_filename
from api.invoices.render_invoice_pdf import render_invoice_pdf_buffer
from api.invoices.rows import select_invoice_with_customer_and_items, select_one
from api.mailer.invoice_sender import resolve_invoice_sender
from api.mailer.invoice_templates import (
  InvoiceEmailData,
  InvoiceEmailOverrides,
  generate_invoice_email_html,
  generate_invoice_email_subject,
  generate_invoice_email_text,
)
from api.mailer.service import get_email_service
from api.onboarding import service as onboarding_service

__all__ = ["router"]


def _flatten(e: ZodValidationError) -> dict[str, Any]:
  """ZodError.flatten(): form errors (no path) and field errors keyed by the first path segment."""
  form: list[str] = []
  fields: dict[str, list[str]] = {}
  for issue in e.issues:
    if issue.path:
      fields.setdefault(str(issue.path[0]), []).append(issue.message)
    else:
      form.append(issue.message)
  return {"formErrors": form, "fieldErrors": fields}


class _PaymentLinkLog:
  """The MinimalLog the payment-link helper writes its non-blocking warnings to."""

  def __init__(self, log: Any) -> None:
    self._log = log

  def warn(self, message: str, *args: Any) -> None:
    self._log.warning(message, context=args[0] if args else None)


def _date_text(value: Any) -> str | None:
  return str(value) if value is not None else None


@router.post("/invoices/{invoice_id}/send", summary="Email an invoice to its customer", response_model=None)
@with_route_context("invoice.send", require_write=True)
async def send_invoice(request: Request, ctx: RouteContext, invoice_id: str) -> Response:
  """{success, message, messageId, deliveryId, recipient_counts: {to, cc}, partial?, partial_failures?}."""
  op_log = ctx.log.bind(invoiceId=invoice_id)
  rid = ctx.request_id
  company_id = ctx.company_id
  user_id = ctx.user.id

  # The optional body (user-edited issuance lines, copy recipients, this send's subject and message) is read here and
  # validated after the ownership fetch; malformed JSON must not silently fall back to generated lines.
  raw_body: Any = None
  body_text = (await request.body()).decode("utf-8", "replace")
  if body_text:
    try:
      raw_body = json.loads(body_text)
    except ValueError:
      return JSONResponse({"error": "Ogiltig förfrågan"}, status_code=400)

  # The sandbox must never deliver a real email to a real customer.
  blocked = await onboarding_service.guard_sandbox(ctx.session, company_id)
  if blocked is not None:
    return blocked
  cap_blocked = await require_capability(ctx.session, company_id, CAPABILITY.email_send)
  if cap_blocked is not None:
    return cap_blocked

  email_service = get_email_service()
  if not email_service.is_configured():
    return error_response_from_code("INVOICE_SEND_EMAIL_NOT_CONFIGURED", op_log, request_id=rid)

  invoice = await select_invoice_with_customer_and_items(ctx.session, invoice_id, company_id)
  if invoice is None:
    return error_response_from_code("INVOICE_PAID_NOT_FOUND", op_log, request_id=rid)

  is_credit_note = bool(invoice.get("credited_invoice_id"))
  is_credit_delivery_retry = is_credit_note and invoice.get("status") == "sent"

  # A cancelled invoice keeps its F-number (ML 17 kap 24 §) but is not a valid faktura.
  if invoice.get("status") == "cancelled":
    return error_response_from_code("INVOICE_SEND_CANCELLED", op_log, request_id=rid)

  not_emailed = email_refusal(invoice)
  if not_emailed:
    return error_response_from_code(not_emailed.code, op_log, request_id=rid)

  # Only drafts enter the send pipeline: a re-send of an issued invoice would email the customer again and post a
  # second revenue verifikat.
  if invoice.get("status") != "draft" and not is_credit_delivery_retry:
    return error_response_from_code("INVOICE_ALREADY_SENT", op_log, request_id=rid, details={"currentStatus": invoice.get("status")})

  parsed = safe_parse(SendInvoiceSchema, raw_body if raw_body is not None else {})
  if not parsed.success:
    assert parsed.error is not None
    op_log.warning("send validation failed")
    return JSONResponse(jsonable_encoder({"error": "Ogiltig förfrågan", "details": _flatten(parsed.error)}), status_code=400)
  data = zod_output(parsed.data)

  # The lines as sent (SendInvoiceSchema validated them with the same line schema parse_custom_issuance_lines uses).
  lines_input = {"lines": raw_body["lines"]} if data.get("lines") else None
  lines_result = invoices_service.parse_custom_issuance_lines(lines_input)
  if not lines_result["ok"]:
    if lines_result["error"] == "invalid_body":
      op_log.warning("send validation failed")
      return JSONResponse(jsonable_encoder({"error": "Ogiltig förfrågan", "details": lines_result["details"]}), status_code=400)
    code = "INVOICE_MARK_SENT_LINES_UNBALANCED" if lines_result["error"] == "unbalanced" else "INVOICE_MARK_SENT_LINES_INVALID"
    return error_response_from_code(code, op_log, request_id=rid, details=lines_result["details"])
  custom_lines = lines_result["lines"]

  if custom_lines and is_credit_note:
    op_log.warning("send: custom lines ignored (credit notes book via issueCreditNote)", lineCount=len(custom_lines))

  # The customer was deleted while the draft pointed at it (crm#263): there is nobody to send it to.
  if invoice_lacks_customer(invoice):
    return error_response_from_code("INVOICE_CUSTOMER_MISSING", op_log, request_id=rid)
  customer: dict[str, Any] = invoice["customer"]
  customer_email = customer.get("email")
  if not (isinstance(customer_email, str) and js_trim(customer_email)) or not EMAIL_PATTERN.search(js_trim(customer_email)):
    return error_response_from_code("INVOICE_SEND_NO_CUSTOMER_EMAIL", op_log, request_id=rid, details={"customerId": customer.get("id")})

  company = await select_one(ctx.session, "SELECT * FROM company_settings WHERE company_id = CAST(:c AS uuid)", {"c": str(company_id)})
  if company is None:
    return error_response_from_code("INVOICE_SEND_COMPANY_SETTINGS_MISSING", op_log, request_id=rid)

  # Freeze the chosen bank account's payee at issue (no-op without a choice).
  payee_snapshot = await snapshot_invoice_payee(ctx.session, company_id, invoice)
  if not payee_snapshot.ok:
    return error_response_from_code(payee_snapshot.code or "INTERNAL_ERROR", op_log, request_id=rid, details=payee_snapshot.details)
  invoice["payment_details"] = payee_snapshot.payee
  # A linked credit note takes its own issue step below.
  refused = None if is_credit_note else issuable(invoice, company)
  if refused:
    return error_response_from_code(refused.code, op_log, request_id=rid, details=UNDEFINED if refused.details is None else refused.details)
  payment_account_required = invoice_requires_payment_account(invoice)

  additional_cc = data.get("additional_cc")
  additional_bcc = data.get("additional_bcc")
  # Fixed recipients are owner/admin-approved company routing; only a new per-send disclosure needs a fresh role check.
  if len(additional_cc or []) > 0 or len(additional_bcc or []) > 0:
    try:
      async with ctx.session.begin_nested():
        role = (
          await ctx.session.execute(
            text("SELECT role FROM company_members WHERE company_id = CAST(:c AS uuid) AND user_id = CAST(:u AS uuid)"),
            {"c": str(company_id), "u": str(user_id)},
          )
        ).scalar_one_or_none()
    except DBAPIError as e:
      op_log.error("failed to authorize custom invoice recipients", error=str(e.orig))
      return error_response_from_code("INTERNAL_ERROR", op_log, request_id=rid)
    if role not in ("owner", "admin"):
      return error_response_from_code("FORBIDDEN", op_log, request_id=rid, details={"required_roles": ["owner", "admin"]})

  recipient_input: dict[str, Any] = {
    "to": customer_email,
    "configured_cc": company.get("invoice_email_cc_addresses"),
    "configured_bcc": company.get("invoice_email_bcc_addresses"),
    "customer_cc": customer.get("invoice_email_cc_addresses"),
    "customer_bcc": customer.get("invoice_email_bcc_addresses"),
    "additional_cc": additional_cc,
    "additional_bcc": additional_bcc,
  }
  collisions = find_additional_invoice_recipient_collisions(**recipient_input)
  if collisions:
    return error_response_from_code("VALIDATION_ERROR", op_log, request_id=rid, details={"field": "recipients", "collisions": collisions})
  recipients = resolve_invoice_email_recipients(**recipient_input)
  if not recipients["to"]:
    return error_response_from_code("INVOICE_SEND_NO_CUSTOMER_EMAIL", op_log, request_id=rid, details={"customerId": customer.get("id")})
  if exceeds_invoice_email_recipient_limit(recipients):
    return error_response_from_code(
      "INVOICE_SEND_TOO_MANY_RECIPIENTS", op_log, request_id=rid, details={"recipient_count": invoice_email_recipient_count(recipients)}
    )

  items = sorted(invoice.get("items") or [], key=lambda item: item.get("sort_order") or 0)

  original_invoice: dict[str, Any] | None = None
  original_invoice_number: str | None = None
  if invoice.get("credited_invoice_id"):
    original_invoice = await select_one(
      ctx.session,
      "SELECT id, invoice_number, external_invoice_number, status, journal_entry_id, paid_at, paid_amount, total FROM invoices "
      + "WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
      {"id": str(invoice["credited_invoice_id"]), "c": str(company_id)},
    )
    if original_invoice is None:
      return error_response_from_code("INVOICE_CREDIT_ORIGINAL_NOT_FOUND", op_log, request_id=rid)
    # Self-billed originals carry their number in external_invoice_number (ML 17 kap 22 § reference, issue #1820).
    for key in ("invoice_number", "external_invoice_number"):
      if original_invoice.get(key) is not None:
        original_invoice_number = original_invoice[key]
        break

  # Preflight render: prove the PDF pipeline before consuming an F-series number (a numbered retry skips it).
  if not invoice.get("invoice_number"):
    try:
      await render_invoice_pdf_buffer(
        invoice={**invoice, "invoice_number": "F-PREVIEW"},
        customer=customer,
        items=items,
        company=company,
        original_invoice_number=original_invoice_number,
        payment_account_required=payment_account_required,
      )
    except PortStub:
      raise
    except Exception as err:
      op_log.error("preflight PDF render failed before invoice number assignment", error=repr(err))
      return error_response_from_code("INVOICE_SEND_PDF_RENDER_FAILED", op_log, request_id=rid)

  # The files the invoice carries (crm#1269), read before a number is allocated or anything is issued: a missing or oversized
  # file stops the send while nothing irreversible has happened.
  extra_attachments = await load_invoice_email_attachments(ctx.session, company_id, invoice_id)
  if isinstance(extra_attachments, str):
    return error_response_from_code(extra_attachments, op_log, request_id=rid)

  try:
    delivery_id = await reserve_invoice_delivery(ctx.session, company_id=company_id, user_id=user_id, invoice_id=invoice_id)
  except PortStub:
    raise
  except Exception as err:
    op_log.error("failed to reserve invoice delivery before number assignment", error=repr(err))
    return error_response_from_code(
      "INVOICE_SEND_SNAPSHOT_FAILED", op_log, request_id=rid, details={"retryable": isinstance(err, InvoiceDeliverySnapshotError)}
    )

  # Allocate the F-series number. Idempotent: retries reuse the same number.
  try:
    async with ctx.session.begin_nested():
      await ensure_invoice_number(ctx.session, company_id, invoice)
  except PortStub:
    raise
  except Exception as err:
    # A series refusal used up nothing; the reservation above is reused by this user's retry once the company has set where
    # its series continues.
    op_log.error("failed to assign invoice number on send", error=repr(err))
    return invoice_numbering_failure(err, "INVOICE_SEND_NUMBER_ASSIGN_FAILED").response(op_log, rid)

  # An online payment link (extension-provided) now that the number exists; a failure degrades to PARTIAL.
  payment_link_failure = None
  if not is_credit_note:
    payment_link_failure = (await apply_payment_link_to_invoice(ctx.session, str(company_id), str(user_id), invoice, _PaymentLinkLog(op_log))).get("failure")

  # The final render with the assigned number, as if already sent (no UTKAST stamp): the buffer attached to the email
  # and archived as underlag.
  renderable_invoice = {**invoice, "status": "sent"}
  rendered = await render_invoice_pdf_buffer(
    invoice=renderable_invoice,
    customer=customer,
    items=items,
    company=company,
    original_invoice_number=original_invoice_number,
    payment_account_required=payment_account_required,
  )

  reply_to = resolve_invoice_reply_to(company, ctx.user.email)
  email_data = InvoiceEmailData(
    invoice=renderable_invoice,
    customer=customer,
    company=company,
    reply_to=reply_to,
    # This send's own subject and message: not stored on the invoice (the delivery history keeps the sent email).
    overrides=InvoiceEmailOverrides(subject=data.get("email_subject"), body=data.get("email_body")),
  )

  filename = invoice_pdf_filename(
    company_name=company.get("company_name"),
    customer_name=customer.get("name"),
    invoice_number=invoice.get("invoice_number"),
    invoice_id=str(invoice["id"]),
    invoice_date=_date_text(invoice.get("invoice_date")),
    document_type=invoice.get("document_type"),
    is_credit_note=is_credit_note,
  )

  partial_failures: list[IssuePartialFailure] = []
  if payment_link_failure:
    # The failure string is a raw provider/DB message: logged, while the response field stays Swedish (issue #337).
    op_log.warning("payment link creation failed on send", reason=payment_link_failure)
    partial_failures.append(IssuePartialFailure(step="payment_link", reason="Betalningslänken kunde inte skapas. Fakturan skickades utan betalningslänk."))

  is_real_invoice = not invoice.get("document_type") or invoice.get("document_type") == "invoice"
  issued_journal_entry_id: str | None = None

  # A kreditfaktura is fully issued and booked before delivery; the CAS is the single-winner lock.
  if is_credit_note and original_invoice is not None:
    if not is_credit_delivery_retry:
      try:
        async with ctx.session.begin_nested():
          flipped = (
            await ctx.session.execute(
              text("UPDATE invoices SET status = 'sent' WHERE id = CAST(:i AS uuid) AND company_id = CAST(:c AS uuid) AND status = 'draft' RETURNING id"),
              {"i": invoice_id, "c": str(company_id)},
            )
          ).all()
      except DBAPIError as e:
        op_log.error("credit note status update failed before issue", error=str(e.orig))
        return error_response_from_code("INVOICE_CREDIT_ISSUE_INCOMPLETE", op_log, request_id=rid, details={"failure_steps": ["status_update"]})
      if not flipped:
        return error_response_from_code("INVOICE_ALREADY_SENT", op_log, request_id=rid, details={"currentStatus": "sent"})

    issue_result = await issue_credit_note(
      ctx.session,
      company_id=company_id,
      user_id=user_id,
      credit_note=invoice,
      original_invoice=original_invoice,
      entity_type=await resolve_company_entity_type(ctx.session, company_id, company.get("entity_type")),
      accounting_method=company.get("accounting_method") or "accrual",
      defer_invoice_booking=bool(company.get("defer_invoice_booking")),
      log=op_log,
    )
    # Issued: when the credited invoice is under collection, a database trigger queued the credit note for the provider.
    schedule_collection_forward_drain(company_id)
    issued_journal_entry_id = issue_result.journal_entry_id
    if not issue_result.complete:
      if issue_result.journal_entry_required and not issue_result.journal_entry_id:
        async with ctx.session.begin_nested():
          await ctx.session.execute(
            text("""
              UPDATE invoices SET status = 'draft'
              WHERE id = CAST(:i AS uuid) AND company_id = CAST(:c AS uuid) AND status = 'sent' AND journal_entry_id IS NULL
            """),
            {"i": invoice_id, "c": str(company_id)},
          )
      code, failure_details = credit_issue_failure_code(issue_result)
      return error_response_from_code(code, op_log, request_id=rid, details=failure_details)

  # An invoice is issued the same way before delivery (status sent and its revenue verifikat): a refused verifikat
  # stops the send with the invoice back as a draft, and the compare-and-set stops a concurrent send too.
  if not is_credit_note:
    issued = await mark_invoice_sent_and_book(
      ctx.session, company_id=company_id, user_id=user_id, invoice=invoice, settings=company, log=op_log, custom_lines=custom_lines
    )
    if not issued.ok:
      if issued.error_code == "INVOICE_MARK_SENT_RACE":
        return error_response_from_code("INVOICE_ALREADY_SENT", op_log, request_id=rid, details={"currentStatus": "sent"})
      if is_bookkeeping_error(issued.booking_error):
        # The engine's own refusal names what to fix (the account and the dimension it requires, or the archived value).
        return error_response(issued.booking_error, op_log, request_id=rid)
      return error_response_from_code(
        issued.error_code or "INTERNAL_ERROR", op_log, request_id=rid, **({"details": {"reason": issued.reason}} if issued.reason else {})
      )
    issued_journal_entry_id = issued.journal_entry_id
    partial_failures.extend(issued.partial_failures)

  async def issued_but_not_delivered(when_nothing_booked: Response) -> Response:
    """An invoice issued but not emailed. With nothing booked the draft is put back and the send can be retried; a
    posted verifikat is never undone, so the invoice is finished as mark-sent finishes one and delivered by hand."""
    if not issued_journal_entry_id and await restore_unbooked_draft(ctx.session, company_id, invoice_id, op_log):
      return when_nothing_booked
    archive_failure = (
      await archive_issued_invoice_pdf(
        ctx.session, company_id=company_id, user_id=user_id, invoice=invoice, settings=company, journal_entry_id=issued_journal_entry_id, log=op_log
      )
      if is_real_invoice
      else None
    )
    await emit_invoice_sent(ctx.session, company_id=company_id, user_id=user_id, invoice=invoice, settings=company, log=op_log)
    details: dict[str, Any] = {"journal_entry_id": issued_journal_entry_id}
    if archive_failure is not None:
      details["failure_steps"] = [archive_failure.step]
    return error_response_from_code("INVOICE_SEND_ISSUED_NOT_DELIVERED", op_log, request_id=rid, details=details)

  subject = generate_invoice_email_subject(email_data)
  html = generate_invoice_email_html(email_data)
  text_body = generate_invoice_email_text(email_data)

  try:
    result = await send_tracked_invoice_email(
      ctx.session,
      email_service=email_service,
      company_id=company_id,
      user_id=user_id,
      invoice_id=invoice_id,
      delivery_id=delivery_id,
      to=recipients["to"],
      cc=recipients["cc"],
      bcc=recipients["bcc"],
      subject=subject,
      html=html,
      text_body=text_body,
      reply_to=reply_to,
      from_name=company.get("company_name"),
      from_=await resolve_invoice_sender(ctx.session, company_id, company.get("company_name")),
      filename=filename,
      pdf_buffer=rendered.buffer,
      extra_attachments=extra_attachments,
    )
  except PortStub:
    raise
  except Exception as err:
    op_log.error("failed to persist invoice delivery snapshot before send", error=repr(err))
    snapshot_failed = error_response_from_code(
      "INVOICE_SEND_SNAPSHOT_FAILED", op_log, request_id=rid, details={"retryable": isinstance(err, InvoiceDeliverySnapshotError)}
    )
    return snapshot_failed if is_credit_note else await issued_but_not_delivered(snapshot_failed)

  if not result.success:
    if result.tracking_warning:
      op_log.warning("invoice send: failed delivery snapshot not reconciled", deliveryId=result.delivery_id, warning=result.tracking_warning)
    op_log.error("email provider failed to send invoice", error=result.error or "Unknown")
    provider_failed = error_response_from_code("INVOICE_SEND_PROVIDER_FAILED", op_log, request_id=rid, details={"retryable": True})
    return provider_failed if is_credit_note else await issued_but_not_delivered(provider_failed)

  if result.tracking_warning:
    op_log.warning("invoice send: delivery snapshot not finalised", deliveryId=result.delivery_id)
    partial_failures.append(IssuePartialFailure(step="delivery_history", reason="Utskicket sparades men kunde inte färdigmarkeras i historiken."))

  # From here on the invoice has reached the customer: follow-up failures degrade the response to PARTIAL.
  if is_real_invoice and issued_journal_entry_id:
    try:
      async with ctx.session.begin_nested():
        await document_service.link_to_journal_entry(ctx.session, company_id, result.document_id, issued_journal_entry_id, link_basis_columns("system_derived"))
    except PortStub:
      raise
    except Exception as err:
      op_log.error("failed to link archived invoice PDF to journal entry", error=repr(err))
      partial_failures.append(IssuePartialFailure(step="pdf_link", reason="Fakturans arkiverade PDF kunde inte kopplas till verifikationen."))

  if not is_credit_note:
    await emit_invoice_sent(ctx.session, company_id=company_id, user_id=user_id, invoice=invoice, settings=company, log=op_log)

  if partial_failures:
    op_log.warning(
      "invoice sent with partial follow-up failures",
      errorCode="INVOICE_SEND_PARTIAL",
      failures=[{"step": f.step, "reason": f.reason} for f in partial_failures],
    )

  op_log.info(
    "invoice sent",
    deliveryId=result.delivery_id,
    messageId=result.message_id,
    recipientCounts={"to": len(recipients["to"]), "cc": len(recipients["cc"])},
  )

  document_noun = "Kreditfakturan" if is_credit_note else "Offerten" if invoice.get("document_type") == "quote" else "Fakturan"
  body: dict[str, Any] = {
    "success": True,
    "message": f"{document_noun} har skickats till {customer_email}",
    "messageId": result.message_id,
    "deliveryId": result.delivery_id,
    "recipient_counts": {"to": len(recipients["to"]), "cc": len(recipients["cc"])},
  }
  if partial_failures:
    body["partial"] = True
    body["partial_failures"] = [{"step": f.step, "reason": f.reason} for f in partial_failures]
  return JSONResponse(jsonable_encoder(body), headers=PRIVATE_NO_STORE_HEADERS)
