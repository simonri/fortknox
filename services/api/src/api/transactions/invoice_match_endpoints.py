"""Customer-invoice match routes (ports of src/app/api/transactions/[id]/match-invoice/route.ts and
match-invoice/preview/route.ts, banking.api.02, at f55bc8614 by banking.delta.02):

  GET  /transactions/{id}/match-invoice/preview?invoice_id=   the verifikat rows match-invoice would book (read-only)
  POST /transactions/{id}/match-invoice                       confirm the match: book the payment and settle the invoice
                                                              (api.invoices.book_customer_bank_match)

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

from api.agent.service import session_failure_response
from api.bookkeeping.booking_mode import cash_partial_block_reason
from api.bookkeeping.fiscal_year_service import OperationContext
from api.bookkeeping.invoice_lines import build_invoice_cash_lines, invoice_cash_bank_sek
from api.bookkeeping.invoice_payment_lines import build_invoice_match_clearing_lines, invoice_match_clearing_invoice_of
from api.bookkeeping.ledger_carried_sek import carried_sek_of
from api.bookkeeping.overpayment import CUSTOMER_ADVANCE_ACCOUNT, OVERPAYMENT_ACCOUNTS, overpayment_allowed
from api.bookkeeping.payment_fee import PAYMENT_FEE_ACCOUNT, payment_fee_allowed, payment_fee_shortfall
from api.bookkeeping.rows import pg_row
from api.bookkeeping.settlement_account import resolve_settlement_account
from api.common import zod
from api.common.api_schemas.banking import DashboardMatchInvoiceSchema
from api.common.errors import error_response_from_code
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import ZodModel, zod_output
from api.companies.accounting_method import SettingsRead, require_accounting_method
from api.companies.entity_type import resolve_company_entity_type
from api.currency import riksbanken
from api.currency.currency_utils import resolve_sek_amount
from api.dimensions.resolver import coerce_dimensions_bag
from api.invoices import sale_first
from api.invoices import service as invoices
from api.invoices.match_payment_plan import fx_paid_in_invoice_currency, plan_match_payment
from api.money import ORE_ROUNDING_ACCOUNT, round_ore, to_double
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


async def _invoice(session: AsyncSession, invoice_id: str, company_id: Any) -> dict[str, Any] | None:
  """`select('*, customer:customers(name), items:invoice_items(*)')`."""
  return await _one(
    session,
    f"""
      SELECT i.*, (SELECT json_build_object('name', cu.name) FROM customers cu WHERE cu.id = i.customer_id) AS customer, {_ITEMS} AS items
      FROM invoices i WHERE i.id = CAST(:id AS uuid) AND i.company_id = :c
    """,
    {"id": invoice_id, "c": company_id},
  )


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
      fx_paid = to_double(fx_paid_in_invoice_currency(tx_abs_sek, rate_info["rate"], invoice))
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

  invoice = await _invoice(ctx.session, query.invoice_id, ctx.company_id)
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
  sale_plan = await sale_first.plan_sale_before_settlement(
    sale_first.SaleFirstContext(ctx.session, ctx.company_id, ctx.user.id, log), invoice, settlement_date=transaction["date"]
  )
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
  """Match an income row to a customer invoice: a person confirms a suggestion in the match dialog. The booking itself (the
  guards, the verifikat, the row and invoice compare-and-sets, the payment row, the invoice PDF, the log and the events) is
  book_customer_bank_match, shared with the v1 door and the approval of a staged match. A row that is already booked answers
  409 MATCH_INVOICE_TX_ALREADY_BOOKED, naming the verifikat and how to undo it first; nothing here reverses anything."""
  try:
    body = zod_output(await validate_body(request, DashboardMatchInvoiceSchema, log=ctx.log, operation="transaction.match_invoice"))
  except ValidationFailed as failed:
    return failed.response
  tx_log = ctx.log.bind(transactionId=transaction_id, invoiceId=str(body["invoice_id"]))

  outcome = await invoices.book_customer_bank_match(
    OperationContext(session=ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, log=tx_log),
    {
      "transactionId": transaction_id,
      "invoiceId": str(body["invoice_id"]),
      "customLines": body.get("lines"),
      "manualExchangeRate": body.get("manual_exchange_rate"),
      "overpaymentAccount": body.get("overpayment_account"),
      "overpaymentAmount": body.get("overpayment_amount"),
      "feeAccount": body.get("fee_account"),
      "feeAmount": body.get("fee_amount"),
      "force": body.get("force"),
      "expectedJournalEntryId": str(body["expected_journal_entry_id"]) if body.get("expected_journal_entry_id") else None,
      "overrideVia": "dashboard_force",
    },
  )
  if not outcome["ok"]:
    return session_failure_response(outcome, tx_log, ctx.request_id)

  response = {
    "success": True,
    "invoice_status": outcome["invoiceStatus"],
    "paid_at": outcome["paidAt"],
    "paid_amount": outcome["paidAmount"],
    "remaining_amount": outcome["remainingAmount"],
    "journal_entry_id": outcome["journalEntryId"],
    # Always null since a failed voucher aborts the whole match; the field survives for response-shape compatibility.
    "journal_entry_error": None,
    "category": outcome["category"],
  }
  # The sale verifikat this match booked first (defer_invoice_booking).
  if outcome["saleJournalEntryId"]:
    response["sale_journal_entry_id"] = outcome["saleJournalEntryId"]
  if outcome["saleWarnings"]:
    response["warnings"] = [{"code": warning["code"], "message": warning["message_sv"]} for warning in outcome["saleWarnings"]]
  return _json(response)
