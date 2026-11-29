# ruff: noqa: TRY400 (failures are logged at error with the error attached, as the TS log.error did)
"""Invoice PDF routes (ports of src/app/api/invoices/[id]/pdf, preview-pdf and [id]/send-payment-confirmation,
invoicing.api.01), mounted at their paths minus /api, registered on the invoices router (api.py imports this module):

  GET  /invoices/{id}/pdf                         the invoice re-rendered as PDF (?disposition, ?variant=paid, ?probe=1)
  POST /invoices/preview-pdf                      the editor's draft rendered as the PDF it becomes, nothing saved
  POST /invoices/{id}/send-payment-confirmation   email the paid re-render as a betalningsbekräftelse

Every render goes through api.invoices.render_invoice_pdf.render_invoice_pdf_buffer.
"""

from typing import Any

from fastapi import Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from starlette.responses import Response

from api.common.api_schemas.invoices import InvoicePreviewSchema
from api.common.content_disposition import content_disposition
from api.common.error_messages import get_error_message
from api.common.errors import error_response_from_code
from api.common.http import PRIVATE_NO_STORE_HEADERS, private_no_store
from api.common.port_stub import PortStub
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import js_trim, zod_output
from api.companies.capabilities import require_capability
from api.companies.entitlement_keys import CAPABILITY
from api.invoices.email_recipients import (
  exceeds_invoice_email_recipient_limit,
  invoice_email_recipient_count,
  is_email,
  resolve_invoice_email_recipients,
  resolve_invoice_reply_to,
)
from api.invoices.endpoints import router
from api.invoices.invoice_customer import invoice_lacks_customer
from api.invoices.payment_accounts import has_required_invoice_payment_account, invoice_requires_payment_account
from api.invoices.payment_confirmation import is_payment_confirmation_eligible
from api.invoices.payment_qr import describe_invoice_payment_qr
from api.invoices.pdf_filename import invoice_pdf_filename, payment_confirmation_pdf_filename
from api.invoices.preview_draft import build_invoice_preview_draft
from api.invoices.render_invoice_pdf import render_invoice_pdf_buffer
from api.invoices.rows import select_invoice_with_customer_and_items, select_one
from api.mailer.invoice_sender import resolve_invoice_sender
from api.mailer.invoice_templates import (
  InvoiceEmailData,
  generate_payment_confirmation_email_html,
  generate_payment_confirmation_email_subject,
  generate_payment_confirmation_email_text,
)
from api.mailer.service import EmailAttachment, SendEmailOptions, get_email_service
from api.onboarding import service as onboarding_service

__all__ = ["router"]


def _not_found(message: str) -> JSONResponse:
  return JSONResponse({"error": message}, status_code=404, headers=PRIVATE_NO_STORE_HEADERS)


async def _company_settings(ctx: RouteContext) -> dict[str, Any] | None:
  return await select_one(ctx.session, "SELECT * FROM company_settings WHERE company_id = CAST(:c AS uuid)", {"c": str(ctx.company_id)})


def _sorted_items(invoice: dict[str, Any]) -> list[dict[str, Any]]:
  """`items.sort((a, b) => a.sort_order - b.sort_order)`: stable on equal sort orders."""
  return sorted(invoice.get("items") or [], key=lambda item: item.get("sort_order") or 0)


# ── GET /invoices/{id}/pdf ───────────────────────────────────────────────────────────────────────────────────────


@router.get("/invoices/{invoice_id}/pdf", summary="Download an invoice as PDF", response_model=None)
@with_route_context("invoice.pdf")
async def get_invoice_pdf(request: Request, ctx: RouteContext, invoice_id: str) -> Response:
  """The invoice re-rendered from today's rows. `?disposition=inline` serves it for in-browser review (anything else
  downloads it), `?variant=paid` asks for the betalningsbekräftelse (refused unless the faktura is fully paid) and
  `?probe=1` answers 204 without rendering once every refusal has been checked."""
  params = request.query_params
  invoice = await select_invoice_with_customer_and_items(ctx.session, invoice_id, ctx.company_id)
  if invoice is None:
    return _not_found("Invoice not found")

  if invoice_lacks_customer(invoice):
    return private_no_store(error_response_from_code("INVOICE_CUSTOMER_MISSING", ctx.log, request_id=ctx.request_id))

  variant = "paid" if params.get("variant") == "paid" else "invoice"
  if variant == "paid" and not is_payment_confirmation_eligible(invoice):
    return private_no_store(
      error_response_from_code("INVOICE_PAYMENT_CONFIRMATION_NOT_PAID", ctx.log, request_id=ctx.request_id, details={"currentStatus": invoice.get("status")})
    )

  company = await _company_settings(ctx)
  if company is None:
    return _not_found("Company settings not found")

  if not has_required_invoice_payment_account(company, invoice):
    return private_no_store(
      error_response_from_code("INVOICE_SEND_PAYMENT_ACCOUNT_MISSING", ctx.log, request_id=ctx.request_id, details={"currency": invoice.get("currency")})
    )

  if params.get("probe") == "1":
    return Response(status_code=204, headers=PRIVATE_NO_STORE_HEADERS)

  items = _sorted_items(invoice)
  original_invoice_number: str | None = None
  if invoice.get("credited_invoice_id"):
    original = await select_one(
      ctx.session,
      "SELECT invoice_number FROM invoices WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
      {"id": str(invoice["credited_invoice_id"]), "c": str(ctx.company_id)},
    )
    if original is not None:
      original_invoice_number = original.get("invoice_number")

  try:
    rendered = await render_invoice_pdf_buffer(
      invoice=invoice,
      customer=invoice["customer"],
      items=items,
      company=company,
      original_invoice_number=original_invoice_number,
      payment_account_required=invoice_requires_payment_account(invoice),
    )
    if variant == "paid":
      filename = payment_confirmation_pdf_filename(invoice.get("invoice_number"))
    else:
      filename = invoice_pdf_filename(
        company_name=company.get("company_name"),
        customer_name=invoice["customer"].get("name"),
        invoice_number=invoice.get("invoice_number"),
        invoice_id=str(invoice["id"]),
        invoice_date=str(invoice["invoice_date"]) if invoice.get("invoice_date") is not None else None,
        document_type=invoice.get("document_type"),
        is_credit_note=bool(invoice.get("credited_invoice_id")),
      )
  except PortStub:
    raise
  except Exception as error:
    ctx.log.error("invoice PDF generation failed", error=repr(error), requestId=ctx.request_id, invoiceId=invoice_id)
    message = get_error_message(error)
    # NextResponse.json drops an undefined field.
    return JSONResponse({"error": message} if isinstance(message, str) else {}, status_code=500, headers=PRIVATE_NO_STORE_HEADERS)

  disposition = "inline" if params.get("disposition") == "inline" else "attachment"
  return Response(
    content=rendered.buffer,
    status_code=200,
    headers={
      "Content-Type": "application/pdf",
      "Content-Disposition": content_disposition(disposition, filename),
      "Content-Length": str(len(rendered.buffer)),
      "Cache-Control": "private, no-store",
      "X-Content-Type-Options": "nosniff",
    },
  )


# ── POST /invoices/preview-pdf ───────────────────────────────────────────────────────────────────────────────────


@router.post("/invoices/preview-pdf", summary="Render an invoice draft as PDF", response_model=None)
@with_route_context("invoice.preview_pdf")
async def preview_invoice_pdf(request: Request, ctx: RouteContext) -> Response:
  """The editor's draft (InvoicePreviewSchema) as the PDF it becomes, inline, without saving anything. Headers:
  X-Invoice-Page-Count, X-Invoice-Qr (the code it carries or none:<reason>), X-Invoice-Missing (customer, rows,
  payee; absent when nothing is missing) and, on a foreign currency, X-Invoice-Exchange-Rate(-Date)."""
  try:
    parsed = zod_output(await validate_body(request, InvoicePreviewSchema, log=ctx.log, operation="invoice.preview_pdf"))
  except ValidationFailed as failed:
    return private_no_store(failed.response)

  built = await build_invoice_preview_draft(ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, input_=parsed)
  if not built["ok"]:
    return private_no_store(error_response_from_code(built["code"], ctx.log, request_id=ctx.request_id, details=built.get("details")))
  draft = built["draft"]
  draft_invoice = draft["invoice"]

  try:
    rendered = await render_invoice_pdf_buffer(
      invoice=draft_invoice,
      customer=draft["customer"],
      items=draft["items"],
      company=draft["company"],
      original_invoice_number=draft.get("originalInvoiceNumber"),
      is_preview=True,
      payment_account_required=False,
      payee=draft.get("payee"),
    )
    filename = invoice_pdf_filename(
      company_name=draft["company"].get("company_name"),
      customer_name=draft["customer"].get("name"),
      invoice_number=draft_invoice.get("invoice_number"),
      invoice_id=draft_invoice.get("id"),
      invoice_date=draft_invoice.get("invoice_date"),
      document_type=draft_invoice.get("document_type"),
      is_credit_note=bool(draft_invoice.get("credited_invoice_id")),
    )
  except PortStub:
    raise
  except Exception as error:
    ctx.log.error("invoice preview PDF generation failed", error=repr(error), requestId=ctx.request_id)
    return JSONResponse({"error": "Kunde inte generera PDF-förhandsgranskning"}, status_code=500, headers=PRIVATE_NO_STORE_HEADERS)

  headers = {
    "Content-Type": "application/pdf",
    "Content-Disposition": content_disposition("inline", filename),
    "Cache-Control": "private, no-store",
    "X-Invoice-Page-Count": str(rendered.page_count),
    "X-Invoice-Qr": describe_invoice_payment_qr(rendered.payment_qr),
  }
  if draft["missing"]:
    headers["X-Invoice-Missing"] = ",".join(draft["missing"])
  exchange_rate = draft.get("exchangeRate")
  if exchange_rate:
    from api.common.js_json import js_number

    rate = exchange_rate["rate"]
    headers["X-Invoice-Exchange-Rate"] = js_number(float(rate)) if not isinstance(rate, str) else rate
    if exchange_rate.get("date"):
      headers["X-Invoice-Exchange-Rate-Date"] = exchange_rate["date"]
  return Response(content=rendered.buffer, headers=headers)


# ── POST /invoices/{id}/send-payment-confirmation ────────────────────────────────────────────────────────────────


@router.post("/invoices/{invoice_id}/send-payment-confirmation", summary="Email the betalningsbekräftelse of a paid invoice", response_model=None)
@with_route_context("invoice.send_payment_confirmation", require_write=True)
async def send_payment_confirmation(ctx: RouteContext, invoice_id: str) -> Response:
  """The paid re-render (BETALD stamp, no pay-again QR) attached to a short confirmation mail. Nothing is written:
  the invoice, its verifikat and its delivery history are untouched; the send is logged."""
  op_log = ctx.log.bind(invoiceId=invoice_id)

  blocked = await onboarding_service.guard_sandbox(ctx.session, ctx.company_id)
  if blocked is not None:
    return blocked
  cap_blocked = await require_capability(ctx.session, ctx.company_id, CAPABILITY.email_send)
  if cap_blocked is not None:
    return cap_blocked

  email_service = get_email_service()
  if not email_service.is_configured():
    return error_response_from_code("INVOICE_SEND_EMAIL_NOT_CONFIGURED", op_log, request_id=ctx.request_id)

  invoice = await select_invoice_with_customer_and_items(ctx.session, invoice_id, ctx.company_id)
  if invoice is None:
    return error_response_from_code("INVOICE_PAID_NOT_FOUND", op_log, request_id=ctx.request_id)

  if not is_payment_confirmation_eligible(invoice):
    return error_response_from_code(
      "INVOICE_PAYMENT_CONFIRMATION_NOT_PAID", op_log, request_id=ctx.request_id, details={"currentStatus": invoice.get("status")}
    )

  customer = invoice.get("customer") or {}
  customer_email = js_trim(customer["email"]) if isinstance(customer.get("email"), str) else ""
  if not customer_email or not is_email(customer_email):
    return error_response_from_code("INVOICE_SEND_NO_CUSTOMER_EMAIL", op_log, request_id=ctx.request_id, details={"customerId": customer.get("id")})

  company = await _company_settings(ctx)
  if company is None:
    return error_response_from_code("INVOICE_SEND_COMPANY_SETTINGS_MISSING", op_log, request_id=ctx.request_id)

  payment_account_required = invoice_requires_payment_account(invoice)
  if not has_required_invoice_payment_account(company, invoice):
    return error_response_from_code("INVOICE_SEND_PAYMENT_ACCOUNT_MISSING", op_log, request_id=ctx.request_id, details={"currency": invoice.get("currency")})

  recipients = resolve_invoice_email_recipients(
    to=customer["email"],
    configured_cc=company.get("invoice_email_cc_addresses"),
    configured_bcc=company.get("invoice_email_bcc_addresses"),
    customer_cc=customer.get("invoice_email_cc_addresses"),
    customer_bcc=customer.get("invoice_email_bcc_addresses"),
  )
  if not recipients["to"]:
    return error_response_from_code("INVOICE_SEND_NO_CUSTOMER_EMAIL", op_log, request_id=ctx.request_id, details={"customerId": customer.get("id")})
  if exceeds_invoice_email_recipient_limit(recipients):
    return error_response_from_code(
      "INVOICE_SEND_TOO_MANY_RECIPIENTS", op_log, request_id=ctx.request_id, details={"recipient_count": invoice_email_recipient_count(recipients)}
    )

  items = _sorted_items(invoice)
  try:
    pdf = (
      await render_invoice_pdf_buffer(invoice=invoice, customer=customer, items=items, company=company, payment_account_required=payment_account_required)
    ).buffer
  except PortStub:
    raise
  except Exception as err:
    op_log.error("payment confirmation PDF render failed", error=repr(err))
    return error_response_from_code("INVOICE_PDF_RENDER_FAILED", op_log, request_id=ctx.request_id)

  reply_to = resolve_invoice_reply_to(company, ctx.user.email)
  email_data = InvoiceEmailData(invoice=invoice, customer=customer, company=company, reply_to=reply_to)
  result = await email_service.send_email(
    SendEmailOptions(
      to=recipients["to"],
      cc=recipients["cc"],
      bcc=recipients["bcc"],
      subject=generate_payment_confirmation_email_subject(email_data),
      html=generate_payment_confirmation_email_html(email_data),
      text=generate_payment_confirmation_email_text(email_data),
      reply_to=reply_to,
      from_name=company.get("company_name"),
      from_=await resolve_invoice_sender(ctx.session, ctx.company_id, company.get("company_name")),
      attachments=[EmailAttachment(filename=payment_confirmation_pdf_filename(invoice.get("invoice_number")), content=pdf, content_type="application/pdf")],
    )
  )
  if not result.success:
    op_log.error("email provider failed to send payment confirmation", error=result.error or "Unknown")
    return error_response_from_code("INVOICE_SEND_PROVIDER_FAILED", op_log, request_id=ctx.request_id, details={"retryable": True})

  op_log.info(
    "payment confirmation sent",
    userId=str(ctx.user.id),
    invoiceNumber=invoice.get("invoice_number"),
    messageId=result.message_id,
    recipientCounts={"to": len(recipients["to"]), "cc": len(recipients["cc"])},
  )
  body: dict[str, Any] = {"success": True, "message": f"Betalningsbekräftelsen har skickats till {customer['email']}"}
  if result.message_id is not None:
    body["messageId"] = result.message_id
  body["recipient_counts"] = {"to": len(recipients["to"]), "cc": len(recipients["cc"])}
  return JSONResponse(jsonable_encoder(body), headers=PRIVATE_NO_STORE_HEADERS)
