"""Invoice preview routes (ports of src/app/api/invoices/preview-*, invoicing.api.01), mounted at their paths minus
/api, registered on the invoices router (api.py imports this module):

  POST /invoices/preview-email   the email the editor's draft would be sent with, rendered without saving or sending

The draft is built exactly as the PDF preview builds it (api.invoices.preview_draft), so the two state the same
amount and payment details.
"""

from typing import Any

from fastapi import Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from starlette.responses import Response

from api.common.api_schemas.invoices import InvoiceEmailPreviewSchema
from api.common.errors import error_response_from_code
from api.common.http import PRIVATE_NO_STORE_HEADERS, private_no_store
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import zod_output
from api.invoices.email_recipients import is_email, resolve_invoice_email_recipients, resolve_invoice_reply_to
from api.invoices.endpoints import router
from api.invoices.preview_draft import build_invoice_preview_draft, is_preview_placeholder_customer
from api.mailer.invoice_sender import resolve_invoice_sender
from api.mailer.invoice_templates import (
  InvoiceEmailData,
  InvoiceEmailOverrides,
  generate_invoice_email_html,
  generate_invoice_email_subject,
  invoice_email_editable_texts,
)

__all__ = ["router"]


@router.post("/invoices/preview-email", summary="Preview the email an invoice draft would be sent with", response_model=None)
@with_route_context("invoice.preview_email")
async def preview_invoice_email(request: Request, ctx: RouteContext) -> Response:
  """{data: {subject, html, editable, from, reply_to, to, cc, missing}}: `editable` keeps the placeholders (what the
  editor's "Redigera text för den här fakturan" starts from), `from` names the company's own verified sending domain
  when it has one (address None = the platform address), `reply_to` None leaves out the "reply to this email" line,
  `to` / `cc` are the customer's address and the fixed copies, `missing` what the draft still lacks."""
  try:
    parsed = zod_output(await validate_body(request, InvoiceEmailPreviewSchema, log=ctx.log, operation="invoice.preview_email"))
  except ValidationFailed as failed:
    return private_no_store(failed.response)
  email_subject = parsed.pop("email_subject", None)
  email_body = parsed.pop("email_body", None)

  built = await build_invoice_preview_draft(ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, input_=parsed)
  if not built["ok"]:
    return private_no_store(error_response_from_code(built["code"], ctx.log, request_id=ctx.request_id, details=built.get("details")))
  draft = built["draft"]
  company, customer = draft["company"], draft["customer"]

  reply_to = resolve_invoice_reply_to(company, ctx.user.email)
  email_data = InvoiceEmailData(
    # The template prints the number as given: a draft without a predicted number shows none rather than "null".
    invoice={**draft["invoice"], "invoice_number": draft["invoice"]["invoice_number"] if draft["invoice"]["invoice_number"] is not None else ""},
    customer=customer,
    company=company,
    reply_to=reply_to,
    overrides=InvoiceEmailOverrides(subject=email_subject, body=email_body),
  )

  # The sample customer of a draft without one has no real address.
  raw_email = customer.get("email")
  customer_email = None if is_preview_placeholder_customer(customer) else ((raw_email.strip() if isinstance(raw_email, str) else "") or None)
  recipients = resolve_invoice_email_recipients(
    to=[customer_email] if customer_email and is_email(customer_email) else [],
    configured_cc=company.get("invoice_email_cc_addresses"),
    customer_cc=customer.get("invoice_email_cc_addresses"),
  )
  sender = await resolve_invoice_sender(ctx.session, ctx.company_id, company.get("company_name"))
  editable = invoice_email_editable_texts(email_data)

  data: dict[str, Any] = {
    "subject": generate_invoice_email_subject(email_data),
    "html": generate_invoice_email_html(email_data),
    "editable": {"subject": editable.subject, "body": editable.body},
    "from": {"name": sender.name if sender else company.get("company_name"), "address": sender.address if sender else None},
    "reply_to": reply_to,
    "to": recipients["to"],
    "cc": recipients["cc"],
    "missing": draft["missing"],
  }
  return JSONResponse(jsonable_encoder({"data": data}), headers=PRIVATE_NO_STORE_HEADERS)
