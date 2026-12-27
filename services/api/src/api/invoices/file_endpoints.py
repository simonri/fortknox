"""The files and undo routes of one invoice (ports of src/app/api/invoices/[id]/..., invoicing.api.15), registered on the
invoices router:

  GET    /invoices/{id}/archived-pdf              the invoice PDF as it was sent (?delivery names the delivery)
  GET    /invoices/{id}/attachments               the files emailed with the invoice after its PDF
  POST   /invoices/{id}/attachments               attach archived documents to a draft
  DELETE /invoices/{id}/attachments/{documentId}  take a file off a draft
  GET    /invoices/{id}/underlag                  the archived documents the invoice rests on
  POST   /invoices/{id}/underlag                  link archived documents as underlag
  DELETE /invoices/{id}/underlag/{documentId}     take a document off the underlag
  POST   /invoices/{id}/resend                    "Skicka igen": email the archived PDF again
  POST   /invoices/{id}/uncredit                  "Ångra kreditering" of a credit note that never reached the customer
"""

from typing import Any

from fastapi import Request
from sqlalchemy.exc import DBAPIError
from starlette.responses import Response

from api.agent import service as agent_service
from api.auth.invoicer_role import is_invoicer_role
from api.bookkeeping.rows import pg_value
from api.common.api_schemas.invoices import LinkInvoiceAttachmentsSchema, UncreditInvoiceSchema
from api.common.content_disposition import content_disposition
from api.common.db import current_db_context
from api.common.errors import error_response_from_code
from api.common.http import PRIVATE_NO_STORE_HEADERS
from api.common.invariants.uuid import is_uuid
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.companies.capabilities import require_capability
from api.companies.entitlement_keys import CAPABILITY
from api.invoices import archived_invoice_pdf, invoice_attachments, invoice_underlag, resend_invoice
from api.invoices import uncredit_invoice as uncredit
from api.invoices.endpoints import _is_zod_uuid, _json, router
from api.invoices.rows import select_one
from api.invoices.service import OperationOutcome
from api.mailer.service import get_email_service
from api.onboarding import service as onboarding_service


def _invalid(ctx: RouteContext, message: str, field: str = "id") -> Response:
  return error_response_from_code("VALIDATION_ERROR", ctx.log, request_id=ctx.request_id, details={"field": field, "message": message})


def _outcome(ctx: RouteContext, outcome: OperationOutcome) -> Response:
  if not outcome.ok:
    return agent_service.session_failure_response(outcome, ctx.log, ctx.request_id)  # type: ignore[no-any-return]
  return _json({"data": outcome.preview if outcome.dry_run else outcome.data})


async def _invoice_exists(ctx: RouteContext, invoice_id: str) -> bool:
  """The invoice is the active company's; an unreadable one is answered as missing."""
  try:
    async with ctx.session.begin_nested():
      row = await select_one(
        ctx.session,
        "SELECT id FROM invoices WHERE id = CAST(:i AS uuid) AND company_id = CAST(:c AS uuid)",
        {"i": invoice_id, "c": str(ctx.company_id)},
      )
  except DBAPIError:
    return False
  return row is not None


# ── GET /invoices/{id}/archived-pdf ──────────────────────────────────────────────────────────────────────────────


@router.get("/invoices/{invoice_id}/archived-pdf", summary="Read the invoice PDF as it was sent", response_model=None)
@with_route_context("invoice.archived_pdf")
async def get_archived_invoice_pdf(request: Request, ctx: RouteContext, invoice_id: str) -> Response:
  """The archived file of one delivery of this invoice, byte for byte; without `?delivery`, the latest completed email
  delivery. The path the invoicing-only role reads a sent invoice through: the role never reaches /documents, which opens
  any document of the company, and this route opens nothing but a file a delivery of the named invoice points at."""
  delivery = request.query_params.get("delivery")
  if not _is_zod_uuid(invoice_id) or (delivery is not None and not _is_zod_uuid(delivery)):
    return _invalid(ctx, "Must be a UUID.", "id" if delivery is None else "delivery")
  if not await _invoice_exists(ctx, invoice_id):
    return error_response_from_code("INVOICE_NOT_FOUND", ctx.log, request_id=ctx.request_id)

  # The invoicing-only role's handler runs on a company-scoped session (INVOICER_ROUTES, `scoped`): when that one carries no
  # signed-in user, the history is read for the member by name, as the reminder sender reads it.
  acting = current_db_context(ctx.session)
  service_actor = ctx.user.id if is_invoicer_role(ctx.role) and (acting is None or acting.user_id is None) else None
  archived = await archived_invoice_pdf.load_archived_invoice_pdf(
    ctx.session, ctx.company_id, invoice_id, ctx.log, delivery_id=delivery, service_actor_user_id=service_actor
  )
  if archived == "INVOICE_RESEND_NO_ARCHIVED_COPY":
    return error_response_from_code(
      "NOT_FOUND",
      ctx.log,
      request_id=ctx.request_id,
      message_sv="Det finns ingen sparad kopia av fakturan för det här utskicket.",
      message_en="There is no saved copy of the invoice for this delivery.",
    )
  if isinstance(archived, str):
    return error_response_from_code(
      "INVOICE_RESEND_ARCHIVE_UNAVAILABLE",
      ctx.log,
      request_id=ctx.request_id,
      message_sv="Den sparade kopian av fakturan kunde inte läsas. Försök igen om en stund.",
      message_en="The saved copy of the invoice could not be read. Try again shortly.",
    )
  return Response(
    archived.content,
    headers={
      # Always a PDF: the archive holds the rendered invoice, never an upload.
      "Content-Type": "application/pdf",
      "Content-Disposition": content_disposition("inline", archived.filename),
      "X-Content-Type-Options": "nosniff",
      **PRIVATE_NO_STORE_HEADERS,
    },
  )


# ── /invoices/{id}/attachments ───────────────────────────────────────────────────────────────────────────────────


@router.get("/invoices/{invoice_id}/attachments", summary="List the files emailed with the invoice", response_model=None)
@with_route_context("invoice.attachments.list")
async def list_invoice_attachments(ctx: RouteContext, invoice_id: str) -> Response:
  if not _is_zod_uuid(invoice_id):
    return _invalid(ctx, "Invoice id must be a UUID.")
  if not await _invoice_exists(ctx, invoice_id):
    return error_response_from_code("INVOICE_NOT_FOUND", ctx.log, request_id=ctx.request_id)
  return _json({"data": await invoice_attachments.list_invoice_attachments(ctx.session, ctx.company_id, invoice_id)})


@router.post("/invoices/{invoice_id}/attachments", summary="Attach archived documents to a draft invoice", response_model=None)
@with_route_context("invoice.attachments.link", require_write=True)
async def link_attachments(request: Request, ctx: RouteContext, invoice_id: str) -> Response:
  """Attachments change only on a draft that has never been emailed: afterwards they are part of what the customer
  received."""
  if not _is_zod_uuid(invoice_id):
    return _invalid(ctx, "Invoice id must be a UUID.")
  try:
    body = await validate_body(request, LinkInvoiceAttachmentsSchema, log=ctx.log, operation="invoice.attachments.link")
  except ValidationFailed as e:
    return e.response
  result = await invoice_attachments.link_invoice_attachments(ctx.session, ctx.company_id, invoice_id, body.document_ids)
  if isinstance(result, str):
    return error_response_from_code(result, ctx.log, request_id=ctx.request_id)
  return _json({"data": result})


@router.delete("/invoices/{invoice_id}/attachments/{document_id}", summary="Take a file off a draft invoice", response_model=None)
@with_route_context("invoice.attachments.unlink", require_write=True)
async def unlink_attachment(ctx: RouteContext, invoice_id: str, document_id: str) -> Response:
  """Only the link goes; the document stays in the archive. Once the invoice is sent its attachments are fixed."""
  if not _is_zod_uuid(invoice_id) or not _is_zod_uuid(document_id):
    return _invalid(ctx, "Invoice and document ids must be UUIDs.")
  refusal = await invoice_attachments.unlink_invoice_attachment(ctx.session, ctx.company_id, invoice_id, document_id)
  if refusal:
    return error_response_from_code(refusal, ctx.log, request_id=ctx.request_id)
  return _json({"data": {"document_id": document_id, "removed": True}})


# ── /invoices/{id}/underlag ──────────────────────────────────────────────────────────────────────────────────────


def _not_found(code: str) -> OperationOutcome:
  return OperationOutcome(ok=False, code=code)


@router.get("/invoices/{invoice_id}/underlag", summary="List the documents the invoice rests on", response_model=None)
@with_route_context("invoice.underlag.list")
async def list_underlag(ctx: RouteContext, invoice_id: str) -> Response:
  if not is_uuid(invoice_id):
    return _outcome(ctx, _not_found("INVOICE_NOT_FOUND"))
  return _outcome(ctx, await invoice_underlag.list_invoice_underlag(ctx.session, ctx.company_id, invoice_id))


@router.post("/invoices/{invoice_id}/underlag", summary="Link archived documents as the invoice's underlag", response_model=None)
@with_route_context("invoice.underlag.attach", require_write=True)
async def attach_underlag(request: Request, ctx: RouteContext, invoice_id: str) -> Response:
  """A link is a reference: the document keeps its own verifikat, and nothing is sent."""
  if not is_uuid(invoice_id):
    return _outcome(ctx, _not_found("INVOICE_NOT_FOUND"))
  try:
    body = await validate_body(request, invoice_underlag.AttachInvoiceUnderlagBody, log=ctx.log, operation="invoice.underlag.attach")
  except ValidationFailed as e:
    return e.response
  return _outcome(ctx, await invoice_underlag.attach_invoice_underlag(ctx.session, ctx.company_id, invoice_id, body.document_ids, dry_run=False))


@router.delete("/invoices/{invoice_id}/underlag/{document_id}", summary="Take a document off the invoice's underlag", response_model=None)
@with_route_context("invoice.underlag.detach", require_write=True)
async def detach_underlag(ctx: RouteContext, invoice_id: str, document_id: str) -> Response:
  """In any state of the invoice. Only the link goes; the document stays in the archive with its own verifikat."""
  if not is_uuid(invoice_id):
    return _outcome(ctx, _not_found("INVOICE_NOT_FOUND"))
  if not is_uuid(document_id):
    return _outcome(ctx, _not_found("INVOICE_UNDERLAG_NOT_FOUND"))
  return _outcome(ctx, await invoice_underlag.detach_invoice_underlag(ctx.session, ctx.company_id, invoice_id, document_id, dry_run=False))


# ── POST /invoices/{id}/resend ───────────────────────────────────────────────────────────────────────────────────


@router.post("/invoices/{invoice_id}/resend", summary="Email the invoice to the customer again", response_model=None)
@with_route_context("invoice.resend", require_write=True)
async def resend(ctx: RouteContext, invoice_id: str) -> Response:
  """Emails an issued, unpaid invoice again with the exact PDF first sent, marked as a copy. Not a reminder and not a new
  issue: the invoice, its verifikat and its status are untouched, and the send is recorded in the delivery history."""
  op_log = ctx.log.bind(invoiceId=invoice_id)
  # The sandbox must never deliver a real email to a real customer.
  blocked = await onboarding_service.guard_sandbox(ctx.session, ctx.company_id)
  if blocked is not None:
    return blocked  # type: ignore[no-any-return]
  cap_blocked = await require_capability(ctx.session, ctx.company_id, CAPABILITY.email_send)
  if cap_blocked is not None:
    return cap_blocked
  email_service = get_email_service()
  if not email_service.is_configured():
    return error_response_from_code("INVOICE_SEND_EMAIL_NOT_CONFIGURED", op_log, request_id=ctx.request_id)

  result = await resend_invoice.resend_invoice_email(
    ctx.session,
    email_service=email_service,
    company_id=ctx.company_id,
    user_id=ctx.user.id,
    user_email=ctx.user.email,
    invoice_id=invoice_id,
    log=op_log,
  )
  if isinstance(result, resend_invoice.ResendRefusal):
    extra: dict[str, Any] = {"details": result.details} if result.details else {}
    return error_response_from_code(result.code, op_log, request_id=ctx.request_id, **extra)
  data: dict[str, Any] = {"delivery_id": result.delivery_id, "recipient_counts": result.recipient_counts}
  if result.tracking_warning:
    data["tracking_warning"] = result.tracking_warning
  return _json({"data": data}, headers=PRIVATE_NO_STORE_HEADERS)


# ── POST /invoices/{id}/uncredit ─────────────────────────────────────────────────────────────────────────────────


@router.post("/invoices/{invoice_id}/uncredit", summary="Undo the crediting of an invoice", response_model=None)
@with_route_context("invoice.uncredit", require_write=True)
async def uncredit_customer_invoice(request: Request, ctx: RouteContext, invoice_id: str) -> Response:
  """Body { dry_run?, attest_not_delivered? }. The dry run answers what the undo would do (the delivery it found, whether
  the person must attest, the storno) and writes nothing."""
  if not _is_zod_uuid(invoice_id):
    return _invalid(ctx, "Invoice id must be a UUID.")
  try:
    body = await validate_body(request, UncreditInvoiceSchema, log=ctx.log, operation="invoice.uncredit")
  except ValidationFailed as e:
    return e.response
  outcome = await uncredit.uncredit_invoice(
    ctx.session,
    ctx.company_id,
    ctx.user.id,
    ctx.log,
    invoice_id,
    attest_not_delivered=body.attest_not_delivered is True,
    dry_run=body.dry_run is True,
  )
  if not outcome.ok or outcome.dry_run:
    return _outcome(ctx, OperationOutcome(ok=True, dry_run=True, preview=pg_value(outcome.preview)) if outcome.ok else outcome)
  result = outcome.data
  return _json(
    {
      "data": pg_value(result.invoice),
      "changed": result.changed,
      "credit_note_id": result.credit_note_id,
      "reversal_entry_id": result.reversal_entry_id,
    }
  )
