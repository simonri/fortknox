# ruff: noqa: TRY400 (failures are logged at error with the error attached, as the TS log.error did)
"""POST /invoices/{id}/mark-sent (port of src/app/api/invoices/[id]/mark-sent/route.ts, invoicing.api.01), registered
on the invoices router (api.py imports this module).

Marks an invoice as sent without emailing it: a faktura goes through issue_and_book_invoice (the F-number, the
revenue verifikat on the book-at-issue path, the archived PDF, the manual delivery, invoice.sent). A kreditfaktura is
issued here (issue_credit_note), and a credit note left `sent` by an interrupted issuance can be completed by calling
the route again (recovery). The optional body carries user-edited issuance lines (parse_custom_issuance_lines), or
`paid_at_issue`: the kontantfaktura, issued paid to that account (paid_at_issue.py).
"""

import json
from typing import Any

from fastapi import Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from starlette.responses import Response

from api.auth.invoicer_role import is_invoicer_role
from api.bookkeeping.booking_mode import credit_note_needs_journal_entry
from api.common.api_schemas.invoices import MarkInvoiceSentPaidAtIssueSchema
from api.common.errors import error_response_from_code
from api.common.http import PRIVATE_NO_STORE_HEADERS
from api.common.port_stub import PortStub
from api.common.route_context import RouteContext, with_route_context
from api.common.zod import safe_parse
from api.companies.entity_type import resolve_company_entity_type
from api.invoices import service as invoices_service
from api.invoices.endpoints import router
from api.invoices.issue_and_book import InvoiceDeliverySnapshotError, archive_issued_invoice_pdf, issue_and_book_invoice, record_manual_invoice_delivery
from api.invoices.issue_credit_note import issue_credit_note
from api.invoices.numbering import ensure_invoice_number
from api.invoices.paid_at_issue import paid_at_issue_block_reason
from api.invoices.payment_accounts import has_required_invoice_payment_account
from api.invoices.rows import select_invoice_with_customer_and_items, select_one

__all__ = ["router"]


def _sent(journal_entry_id: str | None, partial_failures: list[Any], *, status: str = "sent") -> JSONResponse:
  body: dict[str, Any] = {"success": True, "status": status, "journal_entry_id": journal_entry_id}
  if partial_failures:
    body["partial"] = True
    body["partial_failures"] = [{"step": f.step, "reason": f.reason} for f in partial_failures]
  return JSONResponse(jsonable_encoder(body), headers=PRIVATE_NO_STORE_HEADERS)


@router.post("/invoices/{invoice_id}/mark-sent", summary="Mark an invoice as sent without emailing it", response_model=None)
@with_route_context("invoice.mark_sent", require_write=True)
async def mark_invoice_sent(request: Request, ctx: RouteContext, invoice_id: str) -> Response:
  """{success, status: 'sent', journal_entry_id, partial?, partial_failures?}."""
  raw_body: Any = None
  body_text = (await request.body()).decode("utf-8", "replace")
  if body_text:
    try:
      raw_body = json.loads(body_text)
    except ValueError:
      return JSONResponse({"error": "Ogiltig förfrågan"}, status_code=400)

  invoice = await select_invoice_with_customer_and_items(ctx.session, invoice_id, ctx.company_id)
  if invoice is None:
    return error_response_from_code("INVOICE_NOT_FOUND", ctx.log, request_id=ctx.request_id)

  is_credit_note = bool(invoice.get("credited_invoice_id"))
  status = invoice.get("status")
  if (not is_credit_note and status != "draft") or (is_credit_note and status not in ("draft", "sent")):
    return error_response_from_code("INVOICE_MARK_SENT_INVALID_STATUS", ctx.log, request_id=ctx.request_id)

  lines_result = invoices_service.parse_custom_issuance_lines(raw_body)
  if not lines_result["ok"]:
    if lines_result["error"] == "invalid_body":
      ctx.log.warning("mark-sent validation failed", invoiceId=invoice_id)
      return JSONResponse(jsonable_encoder({"error": "Ogiltig förfrågan", "details": lines_result["details"]}), status_code=400)
    code = "INVOICE_MARK_SENT_LINES_UNBALANCED" if lines_result["error"] == "unbalanced" else "INVOICE_MARK_SENT_LINES_INVALID"
    return error_response_from_code(code, ctx.log, request_id=ctx.request_id, details=lines_result["details"])
  custom_lines = lines_result["lines"]

  paid_parsed = safe_parse(MarkInvoiceSentPaidAtIssueSchema, {} if raw_body is None else raw_body)
  if not paid_parsed.success:
    ctx.log.warning("mark-sent paid_at_issue validation failed", invoiceId=invoice_id)
    return JSONResponse(jsonable_encoder({"error": "Ogiltig förfrågan", "details": invoices_service.flatten_zod_error(paid_parsed.error)}), status_code=400)
  paid_at_issue = paid_parsed.data.paid_at_issue if "paid_at_issue" in paid_parsed.data.model_fields_set else None
  # The invoicing-only role issues an invoice here as it does by sending it. Issuing it paid also registers the payment
  # on a 19xx account, which the role cannot do anywhere else (mark-paid is outside its routes), so it is refused here.
  if paid_at_issue and is_invoicer_role(ctx.role):
    return error_response_from_code(
      "FORBIDDEN",
      ctx.log,
      request_id=ctx.request_id,
      message_sv="Rollen Fakturering kan inte registrera en faktura som betald.",
      message_en="The Invoicing role cannot register an invoice as paid.",
      details={"code": "INVOICER_PAID_AT_ISSUE_NOT_ALLOWED"},
    )
  # issue_and_book_invoice refuses every document it cannot issue paid; a kreditfaktura never reaches it, so it is refused
  # here by the same rule.
  if paid_at_issue and is_credit_note:
    return error_response_from_code(
      "INVOICE_PAID_AT_ISSUE_NOT_ALLOWED",
      ctx.log,
      request_id=ctx.request_id,
      details={"reason": paid_at_issue_block_reason(invoice, custom_lines=custom_lines)},
    )

  settings = await select_one(ctx.session, "SELECT * FROM company_settings WHERE company_id = CAST(:c AS uuid)", {"c": str(ctx.company_id)})
  if settings is None:
    return error_response_from_code("INVOICE_SEND_COMPANY_SETTINGS_MISSING", ctx.log, request_id=ctx.request_id)

  if not is_credit_note:
    result = await issue_and_book_invoice(
      ctx.session,
      company_id=ctx.company_id,
      user_id=ctx.user.id,
      invoice=invoice,
      settings=settings,
      log=ctx.log,
      custom_lines=custom_lines,
      paid_at_issue=paid_at_issue.account_number if paid_at_issue else None,
    )
    if not result.ok:
      return error_response_from_code(
        result.error_code or "INTERNAL_ERROR", ctx.log, request_id=ctx.request_id, **({"details": result.details} if result.details else {})
      )
    return _sent(result.journal_entry_id, result.partial_failures, status="paid" if paid_at_issue else "sent")

  # A kreditfaktura: the payment-account guard, its number, then the reversing verifikat.
  if not has_required_invoice_payment_account(settings, invoice):
    return error_response_from_code("INVOICE_SEND_PAYMENT_ACCOUNT_MISSING", ctx.log, request_id=ctx.request_id, details={"currency": invoice.get("currency")})
  try:
    async with ctx.session.begin_nested():
      await ensure_invoice_number(ctx.session, ctx.company_id, invoice)
  except PortStub:
    raise
  except Exception as err:
    ctx.log.error("failed to assign invoice number on mark-sent", error=repr(err))
    return error_response_from_code("INVOICE_CREATE_NUMBER_ASSIGN_FAILED", ctx.log, request_id=ctx.request_id)

  accounting_method = settings.get("accounting_method") or "accrual"
  entity_type = await resolve_company_entity_type(ctx.session, ctx.company_id, settings.get("entity_type"))

  original = await select_one(
    ctx.session,
    "SELECT id, invoice_number, external_invoice_number, status, journal_entry_id, paid_at, paid_amount, total FROM invoices "
    + "WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
    {"id": str(invoice["credited_invoice_id"]), "c": str(ctx.company_id)},
  )
  if original is None:
    return error_response_from_code("INVOICE_CREDIT_ORIGINAL_NOT_FOUND", ctx.log, request_id=ctx.request_id)
  original_invoice_number = original.get("invoice_number") if original.get("invoice_number") is not None else original.get("external_invoice_number")

  journal_entry_required = credit_note_needs_journal_entry(accounting_method, original)
  is_recovery = status == "sent"
  if is_recovery and original.get("status") == "credited" and (not journal_entry_required or bool(invoice.get("journal_entry_id"))):
    return error_response_from_code("INVOICE_CREDIT_ALREADY_ISSUED", ctx.log, request_id=ctx.request_id)

  status_flipped = False
  if not is_recovery:
    try:
      async with ctx.session.begin_nested():
        flipped = (
          await ctx.session.execute(
            text("UPDATE invoices SET status = 'sent' WHERE id = CAST(:i AS uuid) AND company_id = CAST(:c AS uuid) AND status = 'draft' RETURNING id"),
            {"i": str(invoice["id"]), "c": str(ctx.company_id)},
          )
        ).all()
    except DBAPIError as e:
      ctx.log.error("invoice mark-sent status update failed", error=str(e.orig))
      return error_response_from_code("INVOICE_MARK_SENT_STATUS_FAILED", ctx.log, request_id=ctx.request_id)
    if not flipped:
      return error_response_from_code("INVOICE_MARK_SENT_RACE", ctx.log, request_id=ctx.request_id)
    status_flipped = True

  if custom_lines:
    ctx.log.warning("mark-sent: custom lines ignored (not on accrual book-at-issue path)", invoiceId=invoice_id, lineCount=len(custom_lines))

  partial_failures: list[Any] = []
  issued = await issue_credit_note(
    ctx.session,
    company_id=ctx.company_id,
    user_id=ctx.user.id,
    credit_note=invoice,
    original_invoice=original,
    entity_type=entity_type,
    accounting_method=accounting_method,
    log=ctx.log,
  )
  partial_failures.extend(issued.failures)

  if not issued.complete:
    if status_flipped and issued.journal_entry_required and not issued.journal_entry_id:
      async with ctx.session.begin_nested():
        await ctx.session.execute(
          text("""
            UPDATE invoices SET status = 'draft'
            WHERE id = CAST(:i AS uuid) AND company_id = CAST(:c AS uuid) AND status = 'sent' AND journal_entry_id IS NULL
          """),
          {"i": str(invoice["id"]), "c": str(ctx.company_id)},
        )
    return error_response_from_code(
      "INVOICE_CREDIT_REPAIR_REQUIRED" if issued.repair_required else "INVOICE_CREDIT_ISSUE_INCOMPLETE",
      ctx.log,
      request_id=ctx.request_id,
      details={"failure_steps": [f.step for f in issued.failures]},
    )

  if not invoice.get("document_type") or invoice.get("document_type") == "invoice":
    pdf_failure = await archive_issued_invoice_pdf(
      ctx.session,
      company_id=ctx.company_id,
      user_id=ctx.user.id,
      invoice=invoice,
      settings=settings,
      journal_entry_id=issued.journal_entry_id,
      original_invoice_number=original_invoice_number,
      log=ctx.log,
    )
    if pdf_failure:
      partial_failures.append(pdf_failure)

  if status_flipped:
    try:
      await record_manual_invoice_delivery(ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, invoice_id=str(invoice["id"]))
    except InvoiceDeliverySnapshotError as err:
      ctx.log.error("failed to record manual invoice delivery", error=str(err))
      from api.invoices.issue_and_book import IssuePartialFailure

      partial_failures.append(IssuePartialFailure(step="delivery_history", reason="Utskicket kunde inte sparas i fakturans historik."))

  return _sent(issued.journal_entry_id, partial_failures)
