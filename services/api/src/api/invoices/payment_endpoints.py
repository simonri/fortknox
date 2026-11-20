"""Invoice payment routes (ports of src/app/api/invoices/[id]/mark-paid, invoicing.api.01), mounted at their paths
minus /api:

  POST /invoices/{id}/mark-paid   manually mark an invoice paid (payments received outside bank sync)

Faktureringsmetoden: Dr 1930 / Cr 1510 (clearing entry); kontantmetoden: Dr 1930 / Cr 30xx + 26xx. The booking and
status transition live in settle_invoice_payment (shared with the Stripe payment sync); the route owns request
parsing, the payable guard and the duplicate-payment advisory.
"""

import json
from datetime import UTC, datetime
from typing import Any

from fastapi import Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from starlette.responses import Response

from api.common.api_schemas.invoices import MarkInvoicePaidSchema
from api.common.errors import error_response, error_response_from_code
from api.common.route_context import RouteContext, with_route_context
from api.common.zod import ZodValidationError, safe_parse, zod_output
from api.companies.entity_type import resolve_company_entity_type
from api.invoices.apply_invoice_payment import derive_customer_settlement_amount
from api.invoices.duplicate_payment_candidates import find_duplicate_payment_candidates_for_invoice

# The routes register on the invoices router (api.py imports this module; the OpenAPI checks read endpoints.py).
from api.invoices.endpoints import router
from api.invoices.payee import resolve_invoice_settlement_account
from api.invoices.rows import CUSTOMER_JSON, ITEMS_JSON, select_one
from api.invoices.settle_invoice_payment import settle_invoice_payment
from api.money import from_double, js_math_round, round_ore, to_double

# credit_notes:invoices!credited_invoice_id(id, status, creation_complete)
_CREDIT_NOTES_JSON = (
  "COALESCE((SELECT json_agg(json_build_object('id', cn.id, 'status', cn.status, 'creation_complete', cn.creation_complete)) "
  + "FROM invoices cn WHERE cn.credited_invoice_id = i.id), '[]'::json)"
)


def _json(data: Any, status_code: int = 200) -> JSONResponse:
  return JSONResponse(jsonable_encoder(data), status_code=status_code)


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


def _js_truthy(value: Any) -> bool:
  if value is None or value is False:
    return False
  if isinstance(value, int | float) and not isinstance(value, bool):
    return value != 0
  if isinstance(value, str):
    return value != ""
  return True


@router.post("/invoices/{invoice_id}/mark-paid", summary="Mark an invoice as paid", response_model=None)
@with_route_context("invoice.mark_paid", require_write=True)
async def mark_invoice_paid(request: Request, ctx: RouteContext, invoice_id: str) -> Response:
  op_log = ctx.log.bind(invoiceId=invoice_id)
  rid = ctx.request_id

  invoice: dict[str, Any] | None = None
  try:
    async with ctx.session.begin_nested():
      invoice = await select_one(
        ctx.session,
        f"""SELECT i.*, {CUSTOMER_JSON} AS customer, {ITEMS_JSON} AS items, {_CREDIT_NOTES_JSON} AS credit_notes
              FROM invoices i WHERE i.id = CAST(:id AS uuid) AND i.company_id = CAST(:c AS uuid)""",
        {"id": invoice_id, "c": ctx.company_id},
      )
  except Exception:
    invoice = None
  if not invoice:
    return error_response_from_code("INVOICE_PAID_NOT_FOUND", op_log, request_id=rid)

  if invoice.get("credited_invoice_id"):
    return error_response_from_code("INVOICE_PAID_NOT_PAYABLE", op_log, request_id=rid, details={"reason": "credit_note"})

  active_credit_notes = [cn for cn in invoice.get("credit_notes") or [] if cn.get("status") != "cancelled" and cn.get("creation_complete") is not False]
  if active_credit_notes:
    return error_response_from_code("INVOICE_PAID_NOT_PAYABLE", op_log, request_id=rid, details={"reason": "active_credit_note"})

  # partially_paid is payable (#1717); a quote is an offer, not a claim.
  if invoice.get("document_type") == "quote":
    return error_response_from_code("INVOICE_QUOTE_NOT_PAYABLE", op_log, request_id=rid)

  if invoice.get("status") not in ("sent", "overdue", "partially_paid"):
    return error_response_from_code("INVOICE_PAID_NOT_PAYABLE", op_log, request_id=rid, details={"currentStatus": invoice.get("status")})

  # Optional body. Backwards-compat: callers may POST with no body; an invalid one falls through to the defaults.
  exchange_rate_difference: Any = None
  body_payment_date: str | None = None
  custom_lines: list[dict[str, Any]] | None = None
  force = False
  raw_body: Any = None
  try:
    raw_text = (await request.body()).decode("utf-8")
    if raw_text:
      raw_body = json.loads(raw_text)
  except (ValueError, UnicodeDecodeError):
    raw_body = None

  if _js_truthy(raw_body):
    parsed = safe_parse(MarkInvoicePaidSchema, raw_body)
    if not parsed.success:
      assert parsed.error is not None
      op_log.warning("mark-paid validation failed", issueCount=len(parsed.error.issues))
      return _json({"error": "Ogiltig förfrågan", "details": _flatten(parsed.error)}, 400)
    data = zod_output(parsed.data)
    exchange_rate_difference = data.get("exchange_rate_difference")
    body_payment_date = data.get("payment_date")
    custom_lines = data.get("lines")
    force = data.get("force") is True

  payment_date = body_payment_date or datetime.now(UTC).date().isoformat()

  # Unit contract: total / paid_amount / remaining_amount are in the INVOICE currency; custom lines are journal lines
  # and so SEK. The default path (no lines) pays the remaining in invoice currency and needs no rate.
  remaining_amount = invoice.get("remaining_amount")
  if remaining_amount is None:
    remaining_amount = to_double(invoice["total"]) - to_double(invoice.get("paid_amount") or 0)
  remaining_amount = to_double(remaining_amount)

  is_foreign_currency = bool(invoice.get("currency")) and invoice.get("currency") != "SEK"
  needs_fx_conversion = is_foreign_currency and custom_lines is not None
  rate = invoice.get("exchange_rate")
  fx_rate = to_double(rate) if rate is not None and to_double(rate) > 0 else None
  if needs_fx_conversion and fx_rate is None:
    # Never fall back to rate 1: that reads 11 496,70 kr against a 1 000 EUR invoice as 11 496,70 EUR.
    op_log.warning("mark-paid rejected: foreign-currency invoice without exchange rate", invoiceId=invoice_id, currency=invoice.get("currency"))
    return error_response_from_code(
      "MATCH_INVOICE_BOOKING_RATE_MISSING", op_log, request_id=rid, details={"invoice_id": invoice_id, "currency": invoice.get("currency")}
    )

  # Payment amount = customer settlement, not the gross debit sum (the kontantmetoden ROT/RUT entry carries a 1513
  # leg), gated on the invoice NOT being booked yet: a booked invoice already debited 1513 at registration.
  invoice_already_booked = bool(invoice.get("journal_entry_id"))
  deduction_total = 0.0 if invoice_already_booked else to_double(invoice.get("deduction_total") or 0)
  deduction_cap_sek: Any = round_ore(deduction_total * fx_rate) if deduction_total > 0 and needs_fx_conversion and fx_rate is not None else deduction_total
  payment_amount = to_double(derive_customer_settlement_amount(custom_lines, deduction_cap_sek)) if custom_lines is not None else remaining_amount
  payment_amount_in_invoice_currency = to_double(round_ore(payment_amount / fx_rate)) if needs_fx_conversion and fx_rate is not None else payment_amount

  paid_rounded = js_math_round(payment_amount_in_invoice_currency * 100) / 100
  remaining_rounded = js_math_round(remaining_amount * 100) / 100
  if not force and paid_rounded >= remaining_rounded:
    customer = invoice.get("customer")
    customer_name = customer.get("name") if isinstance(customer, dict) else None
    if not customer_name:
      op_log.warning("duplicate-payment guard skipped", reason="missing_customer_name", invoiceId=invoice_id)
    else:
      # Invoice currency on purpose: the lookup bands each bank-row currency separately from the stored conversion.
      candidates = await find_duplicate_payment_candidates_for_invoice(
        ctx.session,
        company_id=ctx.company_id,
        invoice={
          "invoice_number": invoice.get("invoice_number"),
          "customer_name": customer_name,
          "currency": invoice.get("currency"),
          "total": invoice.get("total"),
          "total_sek": invoice.get("total_sek"),
          "exchange_rate": invoice.get("exchange_rate"),
        },
        payment_amount=from_double(payment_amount_in_invoice_currency),
        payment_date=payment_date,
      )
      if candidates:
        return error_response_from_code("INVOICE_PAID_LIKELY_DUPLICATE", op_log, request_id=rid, details={"candidates": candidates})
  elif force:
    op_log.warning("duplicate-payment guard bypassed", reason="force=true", invoiceId=invoice_id, userId=str(ctx.user.id), paymentAmount=payment_amount)

  settings = None
  try:
    async with ctx.session.begin_nested():
      settings = await select_one(
        ctx.session, "SELECT accounting_method, entity_type FROM company_settings WHERE company_id = CAST(:c AS uuid)", {"c": ctx.company_id}
      )
  except Exception:
    settings = None
  accounting_method = (settings or {}).get("accounting_method") or "accrual"
  entity_type = await resolve_company_entity_type(ctx.session, ctx.company_id, (settings or {}).get("entity_type"))

  # The generated debit lands on the bank account the invoice asked to be paid to (1930 when none was chosen).
  settlement_account_number = await resolve_invoice_settlement_account(ctx.session, ctx.company_id, invoice)
  result = await settle_invoice_payment(
    ctx.session,
    ctx.company_id,
    ctx.user.id,
    invoice=invoice,
    payment_amount_in_invoice_currency=from_double(payment_amount_in_invoice_currency),
    payment_date=payment_date,
    accounting_method=accounting_method,
    entity_type=entity_type,
    exchange_rate_difference=exchange_rate_difference,
    custom_lines=custom_lines,
    settlement_account_number=settlement_account_number,
  )

  if not result["ok"]:
    code = result["code"]
    if code == "BOOKKEEPING_ERROR":
      return error_response(result["error"], op_log, request_id=rid)
    if code == "UPDATE_FAILED":
      op_log.error("failed to update invoice status", error=repr(result["error"]))
      return error_response(result["error"], op_log, request_id=rid)
    if code == "INVOICE_PAID_BOOK_FAILED":
      op_log.error("failed to create payment journal entry", details=result.get("details"))
      return error_response_from_code(code, op_log, request_id=rid, details=result.get("details"))
    if code == "INVOICE_PAID_RACE":
      return error_response_from_code(code, op_log, request_id=rid)
    return error_response_from_code(code, op_log, request_id=rid, details=result.get("details"))

  return _json(
    {
      "success": True,
      "status": result["newStatus"],
      "paid_at": result["paidAt"],
      "paid_amount": result["newPaidAmount"],
      "remaining_amount": result["newRemaining"],
      "journal_entry_id": result["journalEntryId"],
    }
  )
