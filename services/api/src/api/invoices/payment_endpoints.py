"""Invoice payment routes (ports of src/app/api/invoices/[id]/mark-paid), mounted at their paths minus /api:

  POST /invoices/{id}/mark-paid   manually mark an invoice paid (payments received outside bank sync), or record the
                                  refund of a kreditfaktura
  GET  /invoices/{id}/mark-paid   what a payment of the invoice clears on 1510, for the rows the dialog proposes

Faktureringsmetoden: Dr bank / Cr 1510 (clearing entry); kontantmetoden: Dr bank / Cr 30xx + 26xx. The booking and status
transition live in settle_invoice_payment (shared with the Stripe payment sync); the route owns request parsing and the
duplicate-payment advisory.
"""

import json
from typing import Any

from fastapi import Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from sqlalchemy.exc import DBAPIError
from starlette.responses import Response

from api.agent.service import session_failure_response
from api.bookkeeping.ledger_carried_sek import carried_sek_of, paid_of_cleared_sek
from api.common.api_schemas.invoices import MarkInvoicePaidSchema
from api.common.dates import today_iso_stockholm
from api.common.errors import error_response, error_response_from_code
from api.common.js_error import UNDEFINED
from api.common.route_context import RouteContext, with_route_context
from api.common.zod import ZodValidationError, safe_parse, zod_output
from api.companies.accounting_method import SettingsRead, require_accounting_method
from api.companies.entity_type import resolve_company_entity_type
from api.currency.currency_utils import is_kronor_currency, sek_of_foreign
from api.invoices import sale_first
from api.invoices.apply_invoice_payment import derive_customer_settlement_amount
from api.invoices.duplicate_payment_candidates import find_duplicate_payment_candidates_for_invoice

# The routes register on the invoices router (api.py imports this module; the OpenAPI checks read endpoints.py).
from api.invoices.endpoints import router
from api.invoices.invoice_payable import invoice_payable_refusal
from api.invoices.payee import resolve_invoice_payment_account
from api.invoices.refund_credit_note import RefundRefusal, refund_credit_note
from api.invoices.rows import CUSTOMER_JSON, ITEMS_JSON, select_one
from api.invoices.settle_invoice_payment import settle_invoice_payment
from api.money import from_double, js_math_round, to_double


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


async def _raw_body(request: Request) -> Any:
  """The JSON body, or None for an empty or invalid one: the callers fall through to their defaults."""
  try:
    raw_text = (await request.body()).decode("utf-8")
    return json.loads(raw_text) if raw_text else None
  except (ValueError, UnicodeDecodeError):
    return None


async def _credit_note_refund_response(request: Request, ctx: RouteContext, credit_note: dict[str, Any], op_log: Any) -> Response:
  """Record the refund of a kreditfaktura: the credit it left on 1510 paid back to the customer. The body is the payment
  body ({payment_date, lines?, force?, payment_account?}); an empty one refunds all of it, today."""
  rid = ctx.request_id
  body: dict[str, Any] = {}
  raw_body = await _raw_body(request)
  if _js_truthy(raw_body):
    parsed = safe_parse(MarkInvoicePaidSchema, raw_body)
    if not parsed.success:
      assert parsed.error is not None
      return _json({"error": "Ogiltig förfrågan", "details": _flatten(parsed.error)}, 400)
    body = zod_output(parsed.data)
    # A refund is in kronor (plan_credit_note_refund refuses another currency), so it never carries an exchange
    # difference.
    if body.get("exchange_rate_difference"):
      return error_response_from_code("CREDIT_NOTE_REFUND_UNSUPPORTED", op_log, request_id=rid, details={"reason": "foreign_currency"})

  # The account the refund leaves: the one the caller names, else the credit note's payee, else the primary bank account.
  refund_account = await resolve_invoice_payment_account(ctx.session, ctx.company_id, credit_note, body.get("payment_account"))
  if not refund_account.ok:
    return error_response_from_code(refund_account.code, op_log, request_id=rid, details=refund_account.details)
  result = await refund_credit_note(
    ctx.session,
    ctx.company_id,
    ctx.user.id,
    credit_note=credit_note,
    refund_date=body.get("payment_date") or today_iso_stockholm(),
    settlement_account_number=refund_account.account,
    custom_lines=body.get("lines"),
    force=body.get("force") is True,
  )
  if isinstance(result, RefundRefusal):
    if result.error is not None:
      return error_response(result.error, op_log, request_id=rid)
    return error_response_from_code(result.code, op_log, request_id=rid, details=UNDEFINED if result.details is None else result.details)
  return _json(
    {
      "success": True,
      "refund": True,
      "status": credit_note["status"],
      "paid_at": result.refunded_at,
      "paid_amount": result.paid_amount,
      "refunded_amount": result.amount,
      "owed_after": result.owed_after,
      "journal_entry_id": result.journal_entry_id,
    }
  )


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
        f"""SELECT i.*, {CUSTOMER_JSON} AS customer, {ITEMS_JSON} AS items
              FROM invoices i WHERE i.id = CAST(:id AS uuid) AND i.company_id = CAST(:c AS uuid)""",
        {"id": invoice_id, "c": ctx.company_id},
      )
  except Exception:
    invoice = None
  if not invoice:
    return error_response_from_code("INVOICE_PAID_NOT_FOUND", op_log, request_id=rid)

  # A kreditfaktura is not paid by the customer: the company pays its credit back. The same door records that refund.
  if invoice.get("credited_invoice_id"):
    return await _credit_note_refund_response(request, ctx, invoice, op_log)

  # Optional body. Backwards-compat: callers may POST with no body; an invalid one falls through to the defaults.
  exchange_rate_difference: Any = None
  body_payment_date: str | None = None
  custom_lines: list[dict[str, Any]] | None = None
  force = False
  payment_account: str | None = None
  raw_body = await _raw_body(request)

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
    payment_account = data.get("payment_account")

  # The Swedish calendar day: near midnight the UTC date is still yesterday (possibly last month or a closed period).
  payment_date = body_payment_date or today_iso_stockholm()

  # Before the duplicate guard: a document that cannot be paid hears that, not a warning about a bank row
  # (settle_invoice_payment asks again).
  not_payable = await invoice_payable_refusal(ctx.session, ctx.company_id, invoice, payment_date)
  if not_payable:
    return error_response_from_code(not_payable["code"], op_log, request_id=rid, details=not_payable.get("details", UNDEFINED))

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
  deduction_cap_sek: Any = sek_of_foreign(deduction_total, fx_rate) if deduction_total > 0 and needs_fx_conversion and fx_rate is not None else deduction_total
  payment_amount = to_double(derive_customer_settlement_amount(custom_lines, deduction_cap_sek)) if custom_lines is not None else remaining_amount
  payment_amount_in_invoice_currency = payment_amount
  if needs_fx_conversion and fx_rate is not None:
    carried = await carried_sek_of(ctx.session, ctx.company_id, "customer", invoice)
    payment_amount_in_invoice_currency = to_double(paid_of_cleared_sek(sek=payment_amount, remaining=remaining_amount, carried=carried, rate=fx_rate))

  paid_rounded = js_math_round(payment_amount_in_invoice_currency * 100) / 100
  remaining_rounded = js_math_round(remaining_amount * 100) / 100
  guard_applies = paid_rounded >= remaining_rounded
  if not force and guard_applies:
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

  settings_read = SettingsRead(data=None)
  try:
    async with ctx.session.begin_nested():
      settings_read = SettingsRead(
        data=await select_one(
          ctx.session, "SELECT accounting_method, entity_type FROM company_settings WHERE company_id = CAST(:c AS uuid)", {"c": ctx.company_id}
        )
      )
  except DBAPIError as e:
    settings_read = SettingsRead(data=None, error=e)
  # Fail closed (accounted#58): an unreadable method refuses, never books a kontantmetod invoice's payment as a 1510
  # clearing.
  accounting_method = require_accounting_method(settings_read)
  entity_type = await resolve_company_entity_type(ctx.session, ctx.company_id, settings_read.data.get("entity_type"))

  # The generated debit lands on the bank account the invoice asked to be paid to (the primary bank account when none was
  # chosen), or on the one the caller says the money landed on (crm#1823). Custom lines carry their own.
  settlement_account = await resolve_invoice_payment_account(ctx.session, ctx.company_id, invoice, payment_account)
  if not settlement_account.ok:
    return error_response_from_code(settlement_account.code, op_log, request_id=rid, details=settlement_account.details)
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
    settlement_account_number=settlement_account.account,
    payment_source="manual",
    # force on a partial overrides nothing: the guard never runs there.
    duplicate_guard_bypass={"user_id": ctx.user.id, "actor_type": "user"} if force and guard_applies else None,
  )

  if not result["ok"]:
    code = result["code"]
    if code == "SALE_FIRST_REFUSED":
      # The Bokför step's own code, details.sale_first: nothing was written.
      return session_failure_response(result["refusal"], op_log, rid)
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
    return error_response_from_code(code, op_log, request_id=rid, details=result.get("details", UNDEFINED))

  return _json(
    {
      "success": True,
      "status": result["newStatus"],
      "paid_at": result["paidAt"],
      "paid_amount": result["newPaidAmount"],
      "remaining_amount": result["newRemaining"],
      "journal_entry_id": result["journalEntryId"],
      # The sale verifikat this payment booked first (defer_invoice_booking).
      **({"sale_journal_entry_id": result["saleJournalEntryId"]} if result["saleJournalEntryId"] else {}),
      **({"warnings": [{"code": w["code"], "message": w["message_sv"]} for w in result["warnings"]]} if result["warnings"] else {}),
    }
  )


@router.get("/invoices/{invoice_id}/mark-paid", summary="What a payment of the invoice clears on 1510", response_model=None)
@with_route_context("invoice.mark_paid_carried")
async def get_invoice_mark_paid_carried(ctx: RouteContext, invoice_id: str) -> Response:
  """`carried_sek`, or null when the remaining is what a payment clears. An invoice the payment books the sale of first
  (defer_invoice_booking) clears what that sale leaves on 1510, which the ledger does not carry yet: a sale that books the
  öresavrundning leaves the rounded "Att betala", and rows at the reskontra's öre total are refused. That figure for a
  kronor invoice, as settle_invoice_payment plans the rows; carried_sek_of for every other invoice. Reads only. A sale the
  Bokför step would refuse answers carried_sek_of: the payment itself is refused with the Bokför code."""
  op_log = ctx.log.bind(invoiceId=invoice_id)
  try:
    async with ctx.session.begin_nested():
      invoice = await select_one(
        ctx.session,
        """SELECT id, currency, total, paid_amount, remaining_amount, journal_entry_id, document_type, credited_invoice_id
             FROM invoices WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)""",
        {"id": invoice_id, "c": ctx.company_id},
      )
  except DBAPIError:
    invoice = None
  if not invoice:
    return error_response_from_code("INVOICE_PAID_NOT_FOUND", op_log, request_id=ctx.request_id)

  ledger_row = invoice
  # A foreign invoice clears what the ledger carries whether or not its sale is booked first.
  if is_kronor_currency(invoice.get("currency")):
    plan = await sale_first.plan_sale_before_settlement(sale_first.SaleFirstContext(ctx.session, ctx.company_id, ctx.user.id, op_log), invoice)
    if isinstance(plan, sale_first.SaleFirstPlan):
      if plan.required:
        return _json({"data": {"carried_sek": plan.receivable_sek}})
      # A concurrent Bokför booked the sale since the row was read: its null journal_entry_id is stale, so it is left out
      # and carried_sek_of asks the ledger, as settle_invoice_payment does.
      if plan.booked_since and not invoice.get("journal_entry_id"):
        ledger_row = {k: v for k, v in invoice.items() if k != "journal_entry_id"}
  return _json({"data": {"carried_sek": await carried_sek_of(ctx.session, ctx.company_id, "customer", ledger_row)}})
