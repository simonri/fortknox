"""Customer-invoice match routes (ports of src/app/api/transactions/[id]/match-invoice/route.ts and
match-invoice/preview/route.ts, banking.api.02):

  GET  /transactions/{id}/match-invoice/preview?invoice_id=   the verifikat rows match-invoice would book (read-only;
                                                              at f55bc8614, banking.delta.02)
  POST /transactions/{id}/match-invoice                       confirm the match: book the payment and settle the invoice

The bank leg is the transaction's own cash account (resolve_settlement_account), never a hardcoded 1930. The entry
shape follows the INVOICE's booking state: an invoice booked at send is cleared (Dr bank / Cr 1510); only a
never-booked invoice under kontantmetoden that the receipt pays in full gets the cash entry (Dr bank / Cr 30xx / Cr
26xx). Money is computed in doubles where the TS did (Math.round idioms through api.money).
"""

from dataclasses import dataclass
from typing import Annotated, Any, Literal

from fastapi import Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

from api.accounts import account_validation
from api.agent.service import session_failure_response
from api.bookkeeping import engine, invoice_entries
from api.bookkeeping.booking_mode import cash_partial_block_reason
from api.bookkeeping.invoice_entries import bank_booking_context
from api.bookkeeping.invoice_lines import build_invoice_cash_lines, invoice_cash_bank_sek
from api.bookkeeping.invoice_payment_lines import build_invoice_match_clearing_lines, invoice_match_clearing_invoice_of, invoice_match_payment_description
from api.bookkeeping.ledger_carried_sek import carried_sek_of
from api.bookkeeping.overpayment import CUSTOMER_ADVANCE_ACCOUNT, OVERPAYMENT_ACCOUNTS, overpayment_allowed
from api.bookkeeping.payment_fee import PAYMENT_FEE_ACCOUNT, payment_fee_allowed, payment_fee_shortfall
from api.bookkeeping.rows import pg_error_message, pg_row
from api.bookkeeping.service import AccountsNotInChartError, is_bookkeeping_error
from api.bookkeeping.settlement_account import resolve_settlement_account
from api.common import zod
from api.common.api_schemas.banking import MatchInvoiceSchema
from api.common.error_messages import get_error_message
from api.common.errors import error_response, error_response_from_code
from api.common.js_error import is_number
from api.common.js_json import js_number
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import ZodModel, zod_output
from api.companies.accounting_method import SettingsRead, require_accounting_method
from api.companies.entity_type import resolve_company_entity_type
from api.currency import riksbanken
from api.currency.currency_utils import resolve_sek_amount
from api.dimensions.resolver import coerce_dimensions_bag
from api.events.bus import event_bus
from api.events.types import InvoiceMatchConfirmed, event
from api.invoices import sale_first
from api.invoices import service as invoices
from api.invoices.match_payment_plan import fx_paid_in_invoice_currency, plan_match_payment
from api.money import ORE_ROUNDING_ACCOUNT, js_math_round, round_ore, to_double
from api.transactions.endpoints import router as transactions_router

router = transactions_router  # the module's one router: its routes register on api.transactions.endpoints.router


class _PreviewQuery(ZodModel):
  """QuerySchema: Zod 4's RFC 9562 uuid format, the accounts a SEK customer's excess may go to (CUSTOMER_ADVANCE_ACCOUNT,
  ORE_ROUNDING_ACCOUNT) and the payment provider's fee account (PAYMENT_FEE_ACCOUNT)."""

  invoice_id: Annotated[str, zod.uuid()]
  overpayment_account: Literal["2420", "3740"] | None = None
  fee_account: Literal["6570"] | None = None


_PREVIEW_QUERY_MESSAGES = {
  "invoice_id": "invoice_id must be a UUID",
  "overpayment_account": f"overpayment_account must be {CUSTOMER_ADVANCE_ACCOUNT} or {ORE_ROUNDING_ACCOUNT}",
  "fee_account": f"fee_account must be {PAYMENT_FEE_ACCOUNT}",
}


def _preview_query(request: Request) -> tuple[_PreviewQuery | None, str]:
  """The parsed query, or None and the first field that did not parse."""
  try:
    return _PreviewQuery.model_validate({name: request.query_params.get(name) for name in _PREVIEW_QUERY_MESSAGES}), ""
  except ValidationError as err:
    location = err.errors()[0]["loc"]
    field = str(location[0]) if location else "invoice_id"
    return None, field if field in _PREVIEW_QUERY_MESSAGES else "invoice_id"


def _json(data: Any, status_code: int = 200) -> JSONResponse:
  return JSONResponse(jsonable_encoder(data), status_code=status_code)


def _num(value: Any) -> float:
  return to_double(value) if value is not None else 0.0


def _round4(x: float) -> float:
  """`Math.round(x * 10000) / 10000`."""
  return js_math_round(x * 10000) / 10000


async def _one(session: AsyncSession, sql: str, params: dict[str, Any]) -> dict[str, Any] | None:
  """`.single()`: the row as PostgREST's JSON, or None on no row or any error."""
  try:
    async with session.begin_nested():
      row = (await session.execute(text(sql), params)).mappings().one_or_none()
  except DBAPIError:
    return None
  return pg_row(row) if row else None


_ITEMS = (
  """COALESCE((SELECT json_agg(to_jsonb(ii) ORDER BY ii.sort_order, ii.created_at, ii.id) FROM invoice_items ii WHERE ii.invoice_id = i.id), '[]'::json)"""
)


async def _invoice(session: AsyncSession, invoice_id: str, company_id: Any, *, full_customer: bool, credit_notes: bool) -> dict[str, Any] | None:
  """`select('*, customer:customers(...), items:invoice_items(*)[, credit_notes:invoices!credited_invoice_id(...)]')`."""
  customer = "to_jsonb(cu)" if full_customer else "json_build_object('name', cu.name)"
  notes = (
    """, COALESCE((SELECT json_agg(json_build_object('id', cn.id, 'status', cn.status, 'creation_complete', cn.creation_complete))
                 FROM invoices cn WHERE cn.credited_invoice_id = i.id), '[]'::json) AS credit_notes"""
    if credit_notes
    else ""
  )
  return await _one(
    session,
    f"""
      SELECT i.*, (SELECT {customer} FROM customers cu WHERE cu.id = i.customer_id) AS customer, {_ITEMS} AS items{notes}
      FROM invoices i WHERE i.id = CAST(:id AS uuid) AND i.company_id = :c
    """,
    {"id": invoice_id, "c": company_id},
  )


async def _settings(session: AsyncSession, company_id: Any) -> dict[str, Any] | None:
  return await _one(session, "SELECT accounting_method, entity_type FROM company_settings WHERE company_id = :c", {"c": company_id})


def _tx_abs_sek(transaction: dict[str, Any]) -> float:
  """The actual SEK that hit the bank, through the same helper the clearing builder's bank leg uses."""
  amount_sek = abs(_num(transaction["amount_sek"])) if transaction.get("amount_sek") is not None else None
  return float(
    round_ore(to_double(resolve_sek_amount(abs(_num(transaction["amount"])), amount_sek, transaction["currency"], transaction.get("exchange_rate"))))
  )


def _fx_rate_missing(transaction: dict[str, Any]) -> bool:
  """A foreign row with neither amount_sek nor a positive exchange_rate has no establishable SEK value."""
  foreign = bool(transaction["currency"]) and transaction["currency"] != "SEK"
  rate = transaction.get("exchange_rate")
  return foreign and transaction.get("amount_sek") is None and not (rate is not None and _num(rate) > 0)


def paid_in_invoice_currency(tx_abs_sek: float, rate: Any) -> float:
  """`Math.round((txAbsSek / rate) * 10000) / 10000`: how many units of the invoice's currency the bank SEK satisfies,
  kept to four decimals through later partial-payment accumulations (the preview's and the POST's FX conversion)."""
  return _round4(tx_abs_sek / to_double(rate))


def custom_lines_unbalanced(custom_lines: list[dict[str, Any]]) -> dict[str, Any] | None:
  """The POST's check of user-edited rows: the INVOICE_PAID_LINES_UNBALANCED details when the rows do not balance to
  the öre or debit nothing (`Math.round((totalDebit - totalCredit) * 100) !== 0 || totalDebit <= 0`), else None."""
  total_debit = 0.0
  total_credit = 0.0
  for line in custom_lines:
    total_debit += to_double(line["debit_amount"])
    total_credit += to_double(line["credit_amount"])
  if js_math_round((total_debit - total_credit) * 100) != 0 or total_debit <= 0:
    return {"totalDebit": total_debit, "totalCredit": total_credit}
  return None


@dataclass(frozen=True, slots=True)
class PreviewPayment:
  """The preview's payment step past its reads (preview_payment), before the sale-first plan and the rows."""

  fx_conversion: dict[str, Any]
  # paidAmount in the invoice's currency for a resolved cross-currency pair, else None.
  fx_paid: float | None
  is_fully_paid: bool
  use_cash_entry: bool
  # Nothing is bookable until the user names the account of the excess (crm#1045) or of the fee (crm#1364).
  needs_account: bool
  # {excess, account}, the account None until the user names it.
  overpayment: dict[str, Any] | None
  # {fee, account, required}, the response's own shape.
  payment_fee: dict[str, Any] | None
  fee_account: str | None


def preview_payment(
  transaction: dict[str, Any],
  invoice: dict[str, Any],
  accounting_method: str,
  rate_info: dict[str, Any] | None,
  overpayment_account: str | None = None,
  fee_account: str | None = None,
) -> dict[str, Any] | PreviewPayment:
  """The payment the POST would book, or its refusal as `{"error": {code, details}}`. `rate_info` is fetchExchangeRate's
  answer for a cross-currency pair (None when it found nothing, ignored for a same-currency pair)."""
  if _fx_rate_missing(transaction):
    return {
      "error": {
        "code": "MATCH_INVOICE_TX_FX_RATE_MISSING",
        "details": {"transactionCurrency": transaction["currency"], "transactionDate": transaction["date"]},
      }
    }
  tx_abs_sek = _tx_abs_sek(transaction)

  fx_conversion: dict[str, Any] = {"required": False}
  fx_paid: float | None = None
  if transaction["currency"] != invoice["currency"]:
    fx_conversion = {"required": True, "tx_currency": transaction["currency"], "invoice_currency": invoice["currency"]}
    if rate_info and to_double(rate_info["rate"]) > 0:
      fx_paid = fx_paid_in_invoice_currency(tx_abs_sek, rate_info["rate"], invoice)
      fx_conversion |= {"rate": rate_info["rate"], "rate_date": rate_info["date"], "paid_in_invoice_currency": fx_paid}
    else:
      fx_conversion["error"] = "rate_unavailable"
  # A payment whose rate is unavailable is never reported fully paid, nor refused, on a guess: the dialog collects a manual
  # rate and the POST recomputes the real figure.
  fx_rate_unavailable = "error" in fx_conversion

  paid_amount = fx_paid if fx_paid is not None else _num(transaction["amount"])
  pure_sek = transaction["currency"] == "SEK" and invoice["currency"] == "SEK"
  payment: dict[str, Any] | None = None
  unplaced_excess: Any = None
  if not fx_rate_unavailable:
    payment = plan_match_payment(invoice, paid_amount, pure_sek=pure_sek, overpayment_account=overpayment_account, fee_account=fee_account)
    if not payment["ok"]:
      if payment["code"] != "MATCH_AMOUNT_EXCEEDS_REMAINING" or not payment["absorbsOre"]:
        return {"error": {"code": payment["code"], "details": payment["details"]}}
      unplaced_excess = payment["details"]["excess"]
  planned = payment if payment and payment["ok"] else None
  # Any account the user may name settles the invoice in full.
  is_fully_paid = unplaced_excess is not None or (planned is not None and planned["plan"]["isFullyPaid"])
  overpayment = None
  if unplaced_excess is not None:
    overpayment = {"excess": unplaced_excess, "account": None}
  elif planned and planned["overpayment"]:
    overpayment = {"excess": planned["overpayment"]["amount"], "account": planned["overpayment"]["account"]}

  # A SEK payment short by what could be the payment provider's fee, before the user named it one.
  unplaced_fee: Any = None
  if planned and not planned["plan"]["isFullyPaid"] and pure_sek and not fee_account:
    remaining = round_ore(
      _num(invoice["remaining_amount"]) if invoice["remaining_amount"] is not None else _num(invoice["total"]) - _num(invoice["paid_amount"])
    )
    shortfall = payment_fee_shortfall(remaining, paid_amount)
    if shortfall > 0 and payment_fee_allowed(PAYMENT_FEE_ACCOUNT, shortfall, remaining):
      unplaced_fee = shortfall

  invoice_already_booked = bool(invoice.get("journal_entry_id"))

  def block_when(pays_remaining_in_full: bool) -> str | None:
    return cash_partial_block_reason(
      invoice_already_booked=invoice_already_booked,
      accounting_method=accounting_method,
      prior_paid_amount=invoice.get("paid_amount"),
      pays_remaining_in_full=pays_remaining_in_full,
    )

  # The POST refuses cash-method partials of never-booked invoices: never preview lines it will not book. A partial short by
  # what could be the provider's fee is not refused: the fee account settles it in full, so the dialog asks for it first.
  partial_refused = not fx_rate_unavailable and block_when(False) is not None and block_when(True) is None
  fee_required = False
  if not fx_rate_unavailable:
    cash_block = block_when(is_fully_paid)
    if cash_block and unplaced_fee is not None and partial_refused:
      fee_required = True
    elif cash_block:
      return {"error": {"code": "INVOICE_PAID_CASH_PARTIAL_UNSUPPORTED", "details": {"reason": cash_block}}}

  fee = planned["fee"] if planned else None
  payment_fee = None
  if fee:
    payment_fee = {"fee": fee["amount"], "account": fee["account"], "required": partial_refused}
  elif unplaced_fee is not None:
    payment_fee = {"fee": unplaced_fee, "account": None, "required": fee_required}
  return PreviewPayment(
    fx_conversion=fx_conversion,
    fx_paid=fx_paid,
    is_fully_paid=is_fully_paid,
    use_cash_entry=not invoice_already_booked and accounting_method == "cash" and (is_fully_paid or fee_required),
    needs_account=unplaced_excess is not None or fee_required,
    overpayment=overpayment,
    payment_fee=payment_fee,
    fee_account=fee["account"] if fee else None,
  )


def preview_body(
  transaction: dict[str, Any],
  invoice: dict[str, Any],
  accounting_method: str,
  entity_type: Any,
  payment_account: str,
  payment: PreviewPayment,
  sale_entry: dict[str, Any] | None = None,
  carried_sek: Any = None,
) -> dict[str, Any]:
  """The JSON the route answers. The rows come from the builders the POST books with, fed the POST's arguments, so what the
  dialog shows is what gets booked. `sale_entry` is the sale verifikat the POST books first (defer_invoice_booking),
  `carried_sek` what 1510 carries for the invoice. Pinned with preview_payment to the TS route by the parity fixture
  tests/parity/banking/match_invoice_preview.expected.json.gz."""
  customer = invoice.get("customer")
  overpayment = payment.overpayment
  overpayment_account = overpayment["account"] if overpayment else None
  if payment.needs_account:
    booked: list[dict[str, Any]] = []
  elif payment.use_cash_entry:
    booked = build_invoice_cash_lines(
      invoice,
      entity_type,
      (customer.get("name") if isinstance(customer, dict) else None) or None,
      payment_account,
      invoice_cash_bank_sek(transaction),
      overpayment_account,
      {"deferDeductionShare": accounting_method == "cash", "feeAccount": payment.fee_account},
    )["lines"]
  else:
    booked = build_invoice_match_clearing_lines(
      transaction, invoice_match_clearing_invoice_of(invoice, carried_sek), payment.fx_paid, payment_account, overpayment_account, payment.fee_account
    )["lines"]

  lines = []
  for line in booked:
    out = {
      "account_number": line["account_number"],
      "debit_amount": line["debit_amount"],
      "credit_amount": line["credit_amount"],
      "description": line.get("line_description") if line.get("line_description") is not None else "",
    }
    # A row the user edits keeps the bag it came with.
    if line.get("dimensions"):
      out["dimensions"] = line["dimensions"]
    lines.append(out)

  body: dict[str, Any] = {
    "entry_type": "cash" if payment.use_cash_entry else "clearing",
    "lines": lines,
    "invoice_already_booked": bool(invoice.get("journal_entry_id")),
    "accounting_method": accounting_method,
    "is_fully_paid": payment.is_fully_paid,
    "fx_conversion": payment.fx_conversion,
    "books_sale_first": sale_entry is not None,
    "sale_entry": sale_entry,
    # The accounts that may take the excess, and the one the user named.
    "overpayment": {
      "excess": overpayment["excess"],
      "accounts": [account for account in OVERPAYMENT_ACCOUNTS if overpayment_allowed(account, overpayment["excess"])],
      "account": overpayment["account"],
    }
    if overpayment
    else None,
    "payment_fee": payment.payment_fee,
  }
  # The settled invoice's bag, for a row the user adds while editing; left out (undefined) without one.
  document_dimensions = coerce_dimensions_bag(invoice.get("default_dimensions"))
  if document_dimensions is not None:
    body["document_dimensions"] = document_dimensions
  return body


# ── preview ────────────────────────────────────────────────────────────────────────────────────────────────────────


async def _settings_read(session: AsyncSession, company_id: Any) -> SettingsRead:
  """The company_settings row with its read error kept, for require_accounting_method."""
  try:
    async with session.begin_nested():
      row = (
        (await session.execute(text("SELECT accounting_method, entity_type FROM company_settings WHERE company_id = :c"), {"c": company_id}))
        .mappings()
        .one_or_none()
      )
  except DBAPIError as err:
    return SettingsRead(data=None, error=err)
  return SettingsRead(data=row)


@router.get("/transactions/{transaction_id}/match-invoice/preview", summary="Preview an invoice match", response_model=None)
@with_route_context("transaction.match_invoice_preview")
async def match_invoice_preview(request: Request, ctx: RouteContext, transaction_id: str) -> Response:
  """The journal entry lines match-invoice would create for this (transaction, invoice) pair. Read-only.

  `overpayment_account` (optional): where a SEK customer's excess of a krona or more goes, as the POST takes it. Without it
  such a match previews no rows and `overpayment` names the excess and the accounts that may take it (crm#1045).
  `fee_account` (optional, 6570): the mirror for a SEK payment short by what could be the payment provider's fee; without it
  the match is a partial payment, except on a never-booked kontantmetod invoice, where `payment_fee.required` asks for it
  (crm#1364)."""
  log = ctx.log
  query, field = _preview_query(request)
  if query is None:
    return error_response_from_code("VALIDATION_ERROR", log, request_id=ctx.request_id, details={"field": field, "message": _PREVIEW_QUERY_MESSAGES[field]})

  # Data minimization (GDPR Art.5(1)(c)): only what the bank-leg math and the settlement account need.
  transaction = await _one(
    ctx.session,
    "SELECT id, date, amount, amount_sek, currency, exchange_rate, cash_account_id FROM transactions WHERE id = CAST(:id AS uuid) AND company_id = :c",
    {"id": transaction_id, "c": ctx.company_id},
  )
  if transaction is None:
    return error_response_from_code("TX_CATEGORIZE_TX_NOT_FOUND", log, request_id=ctx.request_id)

  invoice = await _invoice(ctx.session, query.invoice_id, ctx.company_id, full_customer=False, credit_notes=False)
  if invoice is None:
    return error_response_from_code("MATCH_INVOICE_NOT_FOUND", log, request_id=ctx.request_id)

  # An unreadable method refuses rather than show a shape the match may not book (accounted#58).
  settings = await _settings_read(ctx.session, ctx.company_id)
  accounting_method = require_accounting_method(settings)
  entity_type = await resolve_company_entity_type(ctx.session, ctx.company_id, settings.data["entity_type"])

  payment_account = await resolve_settlement_account(ctx.session, ctx.company_id, transaction["cash_account_id"], log)

  # Cross-currency: the Riksbanken rate for invoice.currency on the payment date (ML 8 kap 21-23§), BEFORE the
  # paid/remaining math, which is in the invoice's currency.
  rate_info = (
    await riksbanken.fetch_exchange_rate(invoice["currency"], transaction["date"])
    if transaction["currency"] != invoice["currency"] and not _fx_rate_missing(transaction)
    else None
  )
  payment = preview_payment(transaction, invoice, accounting_method, rate_info, query.overpayment_account, query.fee_account)
  if isinstance(payment, dict):
    return error_response_from_code(payment["error"]["code"], log, request_id=ctx.request_id, details=payment["error"]["details"])

  # The POST books a deferring company's unbooked invoice first, through the Bokför step: its dry run is every check that
  # booking runs, and the verifikat the dialog shows above the payment.
  sale_plan = await sale_first.plan_sale_before_settlement(ctx.session, ctx.company_id, ctx.user.id, log, invoice, transaction["date"])
  if isinstance(sale_plan, sale_first.SaleFirstRefusal):
    return session_failure_response(sale_plan, log, ctx.request_id)
  carried_sek: Any = None
  if not payment.needs_account and not payment.use_cash_entry:
    carried_sek = sale_plan.receivable_sek if sale_plan.required else await carried_sek_of(ctx.session, ctx.company_id, "customer", invoice)
  sale_entry = sale_plan.entry if sale_plan.required else None
  return _json(preview_body(transaction, invoice, accounting_method, entity_type, payment_account, payment, sale_entry, carried_sek))


# ── POST ───────────────────────────────────────────────────────────────────────────────────────────────────────────


@router.post("/transactions/{transaction_id}/match-invoice", summary="Confirm an invoice match", response_model=None)
@with_route_context("transaction.match_invoice", require_write=True)
async def match_invoice(request: Request, ctx: RouteContext, transaction_id: str) -> Response:
  """Confirm an invoice match, partial payments included: storno a conflicting categorization verifikat, book the
  payment verifikat (clearing or kontantmetoden cash entry), settle the invoice under an optimistic lock, record the
  invoice_payments row and link the transaction. Every refusal that can be decided up front runs before anything is
  written; a failure after the first posted verifikat names it (`posted_ids`)."""
  try:
    body = zod_output(await validate_body(request, MatchInvoiceSchema, log=ctx.log, operation="transaction.match_invoice"))
  except ValidationFailed as failed:
    return failed.response
  session, company_id, user_id, request_id = ctx.session, ctx.company_id, ctx.user.id, ctx.request_id
  invoice_id = str(body["invoice_id"])
  force = bool(body.get("force"))
  expected_journal_entry_id = str(body["expected_journal_entry_id"]) if body.get("expected_journal_entry_id") else None
  custom_lines = body.get("lines")
  tx_log = ctx.log.bind(transactionId=transaction_id, invoiceId=invoice_id)

  transaction = await _one(session, "SELECT * FROM transactions WHERE id = CAST(:id AS uuid) AND company_id = :c", {"id": transaction_id, "c": company_id})
  if transaction is None:
    return error_response_from_code("TX_CATEGORIZE_TX_NOT_FOUND", tx_log, request_id=request_id)
  if _num(transaction["amount"]) <= 0:
    return error_response_from_code("MATCH_INVOICE_NOT_INCOME", tx_log, request_id=request_id, details={"amount": transaction["amount"]})
  if transaction["invoice_id"]:
    return error_response_from_code("MATCH_INVOICE_TX_ALREADY_LINKED", tx_log, request_id=request_id, details={"existingInvoiceId": transaction["invoice_id"]})

  invoice = await _invoice(session, invoice_id, company_id, full_customer=True, credit_notes=True)
  if invoice is None:
    return error_response_from_code("MATCH_INVOICE_NOT_FOUND", tx_log, request_id=request_id)

  # Defense in depth: a proforma or delivery note is not a faktura (ML 17 kap 24§).
  doc_type = invoice.get("document_type") or "invoice"
  if doc_type != "invoice":
    return error_response_from_code("MATCH_INVOICE_NOT_INVOICE_TYPE", tx_log, request_id=request_id, details={"documentType": doc_type})
  if invoice["credited_invoice_id"]:
    return error_response_from_code("MATCH_INVOICE_CREDIT_NOTE", tx_log, request_id=request_id)
  active_credit_notes = [cn for cn in invoice.get("credit_notes") or [] if cn.get("status") != "cancelled" and cn.get("creation_complete") is not False]
  if active_credit_notes:
    return error_response_from_code("MATCH_INVOICE_CREDIT_NOTE", tx_log, request_id=request_id, details={"reason": "active_credit_note"})
  if invoice["status"] not in ("sent", "overdue", "partially_paid"):
    return error_response_from_code("MATCH_INVOICE_NOT_OPEN", tx_log, request_id=request_id, details={"currentStatus": invoice["status"]})

  # A foreign row whose SEK value cannot be established is never booked at a guessed rate of 1.
  if _fx_rate_missing(transaction):
    return error_response_from_code(
      "MATCH_INVOICE_TX_FX_RATE_MISSING",
      tx_log,
      request_id=request_id,
      details={"transactionCurrency": transaction["currency"], "transactionDate": transaction["date"]},
    )
  tx_abs_sek = _tx_abs_sek(transaction)

  # Cross-currency settlement: tx SEK converted to the invoice currency at the payment date's rate (manual rate when
  # supplied), accumulated and recorded in invoice currency throughout.
  fx: dict[str, Any] = {"required": False}
  if transaction["currency"] != invoice["currency"]:
    manual = body.get("manual_exchange_rate")
    manual_rate = manual if is_number(manual) and manual > 0 else None
    rate: Any = manual_rate
    rate_date = transaction["date"]
    if rate is None:
      rate_info = await riksbanken.fetch_exchange_rate(invoice["currency"], transaction["date"])
      if rate_info and to_double(rate_info["rate"]) > 0:
        rate = rate_info["rate"]
        rate_date = rate_info["date"]
    if rate is None or to_double(rate) <= 0:
      return error_response_from_code(
        "MATCH_INVOICE_FX_RATE_UNAVAILABLE",
        tx_log,
        request_id=request_id,
        details={"transactionCurrency": transaction["currency"], "invoiceCurrency": invoice["currency"], "paymentDate": transaction["date"]},
      )
    fx = {
      "required": True,
      "rate": rate,
      "rate_date": rate_date,
      "paidInInvoiceCurrency": paid_in_invoice_currency(tx_abs_sek, rate),
      "source": "manual" if manual_rate is not None else "riksbanken",
    }

  # Hard-duplicate guard: a sent/overdue invoice that already carries a payment voucher (status leak).
  if invoice["status"] in ("sent", "overdue"):
    existing = await _one(
      session,
      "SELECT journal_entry_id FROM invoice_payments WHERE company_id = :c AND invoice_id = CAST(:i AS uuid) AND journal_entry_id IS NOT NULL LIMIT 1",
      {"c": company_id, "i": invoice_id},
    )
    if existing:
      return error_response_from_code(
        "MATCH_INVOICE_ALREADY_HAS_PAYMENT_VOUCHER", tx_log, request_id=request_id, details={"existing_journal_entry_id": existing["journal_entry_id"]}
      )

  # Soft-duplicate guard: a manual verifikation that already books this receipt. force=true is bound to the candidate
  # the user reviewed (expected_journal_entry_id), re-detected here.
  dismissed_candidate_id: str | None = None
  try:
    candidate = await invoices.detect_duplicate_payment_voucher(
      session,
      {
        "companyId": str(company_id),
        "transactionId": transaction_id,
        "transactionDate": transaction["date"],
        "transactionAmount": transaction["amount"],
        "transactionCurrency": transaction["currency"],
        "transactionAmountSek": transaction["amount_sek"],
        "transactionExchangeRate": transaction["exchange_rate"],
      },
    )
    if not force:
      if candidate:
        return error_response_from_code("MATCH_INVOICE_POSSIBLE_DUPLICATE", tx_log, request_id=request_id, details={"candidate": candidate})
    else:
      if not candidate or candidate["journal_entry_id"] != expected_journal_entry_id:
        return error_response_from_code(
          "MATCH_INVOICE_FORCE_CANDIDATE_MISMATCH",
          tx_log,
          request_id=request_id,
          details={"expected_journal_entry_id": expected_journal_entry_id, "detected_journal_entry_id": candidate["journal_entry_id"] if candidate else None},
        )
      dismissed_candidate_id = candidate["journal_entry_id"]
  except Exception as err:
    if force:
      tx_log.error("duplicate-payment-voucher detection failed under force=true", error=str(err))
      return error_response(err, tx_log, request_id=request_id)
    tx_log.warning("duplicate-payment-voucher detection failed (continuing)", error=str(err))

  if force and dismissed_candidate_id:
    tx_log.warning(
      "soft-duplicate guard bypassed",
      reason="force=true",
      requestId=request_id,
      transactionId=transaction_id,
      invoiceId=invoice_id,
      userId=str(user_id),
      dismissedJournalEntryId=dismissed_candidate_id,
    )

  # Vouchers this request has posted: a failure after the first names them (#842).
  posted_ids: dict[str, str] = {}

  def with_posted_ids(details: dict[str, Any] | None = None) -> Any:
    if posted_ids:
      return {**(details or {}), "posted_ids": dict(posted_ids)}
    return details

  def details_kw(details: Any) -> dict[str, Any]:
    return {} if details is None else {"details": details}

  def booking_failure(err: BaseException) -> Response:
    # AccountsNotInChart is fatal so the UI can open the activation dialog.
    if isinstance(err, AccountsNotInChartError):
      return error_response_from_code(err.code, tx_log, request_id=request_id, details=with_posted_ids({"account_numbers": err.accountNumbers}))
    code = getattr(err, "code", None)
    if code in ("MATCH_INVOICE_BOOKING_RATE_MISSING", "INVOICE_FX_RATE_MISSING") or is_bookkeeping_error(err):
      return error_response(err, tx_log, request_id=request_id, **details_kw(with_posted_ids()))
    return error_response_from_code(
      "MATCH_INVOICE_RECORD_PAYMENT_FAILED", tx_log, request_id=request_id, details=with_posted_ids({"reason": get_error_message(err, context="invoice")})
    )

  # Overshoot guard + paid/remaining math, shared with the v1 and agent paths.
  paid_amount_in_invoice_currency = fx["paidInInvoiceCurrency"] if fx["required"] else transaction["amount"]
  pure_sek = transaction["currency"] == "SEK" and invoice["currency"] == "SEK"
  payment = invoices.plan_invoice_payment(invoice, paid_amount_in_invoice_currency, {"absorbOreRounding": pure_sek})
  if not payment["ok"]:
    return error_response_from_code("MATCH_AMOUNT_EXCEEDS_REMAINING", tx_log, request_id=request_id, details=payment["details"])
  plan = payment["plan"]
  new_paid_amount, new_remaining, is_fully_paid, new_status = plan["newPaidAmount"], plan["newRemaining"], plan["isFullyPaid"], plan["newStatus"]
  paid_at = invoices.paid_at_from_date(transaction["date"]) if is_fully_paid else None

  settings = await _settings(session, company_id)
  accounting_method = (settings or {}).get("accounting_method") or "accrual"
  entity_type = await resolve_company_entity_type(session, company_id, (settings or {}).get("entity_type"))

  # The cash account THIS transaction settled into, never a hardcoded 1930 (BFL 5 kap 1-2§).
  payment_account = await resolve_settlement_account(session, company_id, transaction["cash_account_id"], tx_log)

  # Drive the shape from the invoice's booking state, not the company's current method.
  invoice_already_booked = bool(invoice.get("journal_entry_id"))
  use_cash_entry = not invoice_already_booked and accounting_method == "cash" and is_fully_paid

  cash_block = cash_partial_block_reason(
    invoice_already_booked=invoice_already_booked,
    accounting_method=accounting_method,
    prior_paid_amount=invoice.get("paid_amount"),
    pays_remaining_in_full=is_fully_paid,
  )
  if cash_block:
    return error_response_from_code(
      "INVOICE_PAID_CASH_PARTIAL_UNSUPPORTED",
      tx_log,
      request_id=request_id,
      details={"reason": cash_block, "payment_amount": paid_amount_in_invoice_currency, "invoice_total": invoice["total"]},
    )

  # User-edited rows from the match dialog must balance.
  if custom_lines:
    unbalanced = custom_lines_unbalanced(custom_lines)
    if unbalanced is not None:
      return error_response_from_code("INVOICE_PAID_LINES_UNBALANCED", tx_log, request_id=request_id, details=unbalanced)

  # One open period for every booking shape.
  fiscal_period_id = await engine.find_fiscal_period(session, company_id, transaction["date"])
  if not fiscal_period_id:
    return error_response_from_code("INVOICE_PAID_NO_FISCAL_PERIOD", tx_log, request_id=request_id, details={"paymentDate": transaction["date"]})

  # The verifikat's rows, built up front so the builders' refusals and the chart check come before any write.
  description = invoice_match_payment_description(invoice)
  customer = invoice.get("customer")
  customer_name = customer.get("name") if isinstance(customer, dict) else None
  try:
    if custom_lines:
      payment_lines = custom_lines
    elif use_cash_entry:
      payment_lines = build_invoice_cash_lines(invoice, entity_type, customer_name, payment_account, invoice_cash_bank_sek(transaction))["lines"]
    else:
      payment_lines = build_invoice_match_clearing_lines(
        {
          "amount": transaction["amount"],
          "amount_sek": transaction["amount_sek"],
          "currency": transaction["currency"],
          "exchange_rate": transaction["exchange_rate"],
        },
        {
          "currency": invoice["currency"],
          "exchange_rate": invoice["exchange_rate"],
          "remaining_amount": invoice["remaining_amount"],
          "total": invoice["total"],
          "paid_amount": invoice["paid_amount"],
          "invoice_number": invoice["invoice_number"],
          "customer": customer,
          "default_dimensions": invoice.get("default_dimensions"),
        },
        fx["paidInInvoiceCurrency"] if fx["required"] else None,
        payment_account,
      )["lines"]
  except Exception as err:
    return booking_failure(err)

  # An account the engine cannot resolve refuses here, not after the storno.
  unresolvable = await account_validation.find_unresolvable_accounts(session, company_id, [line["account_number"] for line in payment_lines])
  if unresolvable:
    return error_response(AccountsNotInChartError(unresolvable), tx_log, request_id=request_id)

  # A RECONCILIATION link is not a conflicting booking: nothing is detached here; the final update overwrites the
  # pointer and clears reconciliation_method in the same write.
  prior_reconciliation_link = (
    {"journalEntryId": transaction["journal_entry_id"], "method": transaction["reconciliation_method"]}
    if transaction["journal_entry_id"] and transaction.get("reconciliation_method")
    else None
  )

  # From here on the request writes. Storno the conflicting auto-categorization verifikat first.
  if transaction["journal_entry_id"] and not prior_reconciliation_link:
    try:
      reversal = await engine.reverse_entry(session, company_id, user_id, transaction["journal_entry_id"])
      posted_ids["reversal_journal_entry_id"] = str(reversal["id"])
      try:
        async with session.begin_nested():
          await session.execute(
            text("UPDATE transactions SET journal_entry_id = NULL WHERE id = CAST(:id AS uuid) AND company_id = :c"), {"id": transaction_id, "c": company_id}
          )
      except DBAPIError as e:
        tx_log.warning("failed to clear journal_entry_id after storno", error=pg_error_message(e))
      await invoices.log_match_event(
        session,
        user_id,
        transaction_id,
        "storno_conflict_resolved",
        {"invoiceId": invoice_id, "previousState": {"journal_entry_id": transaction["journal_entry_id"]}, "newState": {"journal_entry_id": None}},
      )
    except Exception as err:
      tx_log.error("failed to storno conflicting journal entry", error=str(err))
      return error_response(err, tx_log, request_id=request_id)

  journal_entry_id: str | None = None
  try:
    if use_cash_entry and not custom_lines:
      journal_entry = await invoice_entries.create_invoice_cash_entry(
        session, company_id, user_id, invoice, transaction["date"], entity_type, customer_name, payment_account, transaction
      )
    else:
      journal_entry = await engine.create_journal_entry(
        session,
        company_id,
        user_id,
        {
          "fiscal_period_id": fiscal_period_id,
          "entry_date": transaction["date"],
          "description": description,
          # Custom rows keep their routing's source_type for downstream payment-sync.
          "source_type": "invoice_cash_payment" if custom_lines and use_cash_entry else "invoice_paid",
          "source_id": invoice["id"],
          "bank_booking_context": [bank_booking_context(transaction, payment_account)],
          "lines": payment_lines,
        },
      )
    journal_entry_id = str(journal_entry["id"]) if journal_entry and journal_entry.get("id") else None
  except Exception as err:
    tx_log.error("failed to create payment journal entry", error=str(err), postedIds=posted_ids)
    return booking_failure(err)

  if not journal_entry_id:
    return error_response_from_code("MATCH_INVOICE_RECORD_PAYMENT_FAILED", tx_log, request_id=request_id, **details_kw(with_posted_ids()))
  posted_ids["payment_journal_entry_id"] = journal_entry_id

  # Underlag: re-attach the invoice PDF archived on send to the payment verifikat (a parallel row on the same WORM
  # storage_path). Non-blocking.
  if invoice.get("journal_entry_id"):
    try:
      invoice_doc = await _one(
        session,
        """
          SELECT storage_path, file_name, file_size_bytes, mime_type, sha256_hash FROM document_attachments
          WHERE journal_entry_id = CAST(:je AS uuid) AND company_id = :c AND is_current_version = true LIMIT 1
        """,
        {"je": invoice["journal_entry_id"], "c": company_id},
      )
      if invoice_doc:
        try:
          async with session.begin_nested():
            await session.execute(
              text("""
                INSERT INTO document_attachments (user_id, company_id, uploaded_by, upload_source, storage_path, file_name, file_size_bytes,
                                                  mime_type, sha256_hash, journal_entry_id)
                VALUES (:u, :c, :u, 'system', :path, :name, :size, :mime, :sha, CAST(:je AS uuid))
              """),
              {
                "u": user_id,
                "c": company_id,
                "path": invoice_doc["storage_path"],
                "name": invoice_doc["file_name"],
                "size": invoice_doc["file_size_bytes"],
                "mime": invoice_doc["mime_type"],
                "sha": invoice_doc["sha256_hash"],
                "je": journal_entry_id,
              },
            )
        except DBAPIError as e:
          tx_log.warning(
            "failed to attach invoice PDF to payment journal entry",
            attachError=pg_error_message(e),
            paymentJournalEntryId=journal_entry_id,
            invoiceJournalEntryId=invoice["journal_entry_id"],
          )
    except Exception as err:
      tx_log.warning("failed to attach invoice PDF to payment journal entry", error=str(err))

  # Optimistic lock: only while the invoice is still matchable.
  try:
    async with session.begin_nested():
      updated_rows = (
        await session.execute(
          text("""
            UPDATE invoices SET status = :status, paid_at = CAST(CAST(:paid_at AS text) AS timestamptz), paid_amount = :paid, remaining_amount = :remaining
            WHERE id = CAST(:id AS uuid) AND company_id = :c AND status IN ('sent', 'overdue', 'partially_paid') RETURNING id
          """),
          {"status": new_status, "paid_at": paid_at, "paid": new_paid_amount, "remaining": new_remaining, "id": invoice_id, "c": company_id},
        )
      ).all()
  except DBAPIError as e:
    tx_log.error("failed to update invoice status", error=pg_error_message(e), postedIds=posted_ids)
    return error_response(e, tx_log, request_id=request_id, **details_kw(with_posted_ids()))
  if not updated_rows:
    # Settled by a concurrent request: the payment verifikat posted above is named, not left behind silently.
    return error_response_from_code("MATCH_INVOICE_ALREADY_PAID", tx_log, request_id=request_id, **details_kw(with_posted_ids()))

  # Provenance of a manually supplied FX rate (BFL 5 kap 6-7§).
  manual_rate_note = (
    f"Manuell valutakurs {js_number(to_double(fx['rate']))} {invoice['currency']}/SEK (betalningsdatum {transaction['date']})"
    if fx["required"] and fx["source"] == "manual"
    else None
  )

  # The AR sub-ledger row through the single writer: amount = the amount APPLIED (#2250), rate = the one used.
  recorded = await invoices.record_invoice_payment_row(
    session,
    {
      "userId": str(user_id),
      "companyId": str(company_id),
      "invoice": {"id": invoice_id, "currency": invoice["currency"], "exchange_rate": invoice["exchange_rate"], "paid_amount": invoice["paid_amount"]},
      "paymentDate": transaction["date"],
      "newPaidAmount": new_paid_amount,
      "journalEntryId": journal_entry_id,
      "transactionId": transaction_id,
      "exchangeRate": fx["rate"] if fx["required"] else invoice["exchange_rate"],
      "notes": manual_rate_note,
    },
  )
  if not recorded["ok"]:
    if recorded.get("code") == "23505":
      return error_response_from_code("MATCH_INVOICE_DUPLICATE_PAYMENT", tx_log, request_id=request_id, **details_kw(with_posted_ids()))
    tx_log.error("failed to record invoice payment", error=recorded.get("error"), postedIds=posted_ids)
    return error_response_from_code("MATCH_INVOICE_RECORD_PAYMENT_FAILED", tx_log, request_id=request_id, **details_kw(with_posted_ids()))

  # The invoice is settled: every OTHER transaction still suggesting it is dead (issue #1259).
  if is_fully_paid:
    await invoices.clear_settled_invoice_suggestions(session, str(company_id), "invoice", invoice_id, {"exceptTransactionId": transaction_id})

  try:
    async with session.begin_nested():
      await session.execute(
        text("""
          UPDATE transactions SET invoice_id = CAST(:inv AS uuid), potential_invoice_id = NULL, journal_entry_id = CAST(:je AS uuid), is_business = true,
                 category = 'income_services', reconciliation_method = NULL
          WHERE id = CAST(:id AS uuid) AND company_id = :c
        """),
        {"inv": invoice_id, "je": journal_entry_id, "id": transaction_id, "c": company_id},
      )
  except DBAPIError as e:
    tx_log.error("failed to link transaction to invoice", error=pg_error_message(e), postedIds=posted_ids)
    return error_response_from_code("MATCH_INVOICE_LINK_TX_FAILED", tx_log, request_id=request_id, **details_kw(with_posted_ids()))

  # The deferred detach committed with the update above: record the release of the prior reconciliation link.
  if prior_reconciliation_link:
    await invoices.log_match_event(
      session,
      user_id,
      transaction_id,
      "unmatched",
      {
        "invoiceId": invoice_id,
        "previousState": {"journal_entry_id": prior_reconciliation_link["journalEntryId"], "reconciliation_method": prior_reconciliation_link["method"]},
        "newState": {"journal_entry_id": journal_entry_id, "reconciliation_method": None},
      },
    )

  await invoices.log_match_event(
    session,
    user_id,
    transaction_id,
    "matched",
    {
      "invoiceId": invoice_id,
      "matchConfidence": 1.0,
      "matchMethod": "manual_confirm",
      "newState": {
        "status": new_status,
        "paid_amount": new_paid_amount,
        "remaining_amount": new_remaining,
        "rate_source": fx["source"] if fx["required"] else None,
        "exchange_rate": fx["rate"] if fx["required"] else None,
      },
    },
  )

  settled_invoice = {**invoice, "status": new_status, "paid_at": paid_at, "paid_amount": new_paid_amount, "remaining_amount": new_remaining}
  try:
    await event_bus.emit(
      event(
        InvoiceMatchConfirmed(
          invoice=settled_invoice,
          transaction={
            **transaction,
            "invoice_id": invoice_id,
            "potential_invoice_id": None,
            "journal_entry_id": journal_entry_id,
            "is_business": True,
            "category": "income_services",
          },
          user_id=str(user_id),
          company_id=str(company_id),
        )
      ),
      session=session,
    )
  except Exception as err:
    tx_log.warning("invoice.match_confirmed event emission failed", error=str(err))
  # A match that settles the invoice in full is its invoice.paid transition; the CAS above admits one winner.
  await invoices.emit_invoice_paid_if_settled(
    session,
    {
      "newStatus": new_status,
      "invoice": settled_invoice,
      "paymentAmount": round_ore(to_double(new_paid_amount) - _num(invoice["paid_amount"] or 0)),
      "paymentDate": transaction["date"],
      "userId": str(user_id),
      "companyId": str(company_id),
    },
  )

  return _json(
    {
      "success": True,
      "invoice_status": new_status,
      "paid_at": paid_at,
      "paid_amount": new_paid_amount,
      "remaining_amount": new_remaining,
      "journal_entry_id": journal_entry_id,
      # Always null since a failed voucher aborts the whole match; kept for response-shape compatibility.
      "journal_entry_error": None,
      "category": "income_services",
    }
  )
