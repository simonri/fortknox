"""src/lib/invoices/match-payment-plan.ts (invoicing.api.07): the payment plan for matching ONE bank transaction to ONE
customer invoice: the FX resolution and the plan_invoice_payment call (overshoot guard, öresavrundning,
paid/remaining/status) the agent commit executor runs before it posts anything.

Shared with the MCP tools that STAGE that operation, so a match the approval would refuse is refused when it is staged,
from the same inputs: the two currencies, the pure-SEK öre absorption and the invoice's remaining amount after earlier
partial payments (crm#253).

At f55bc8614, ported early by banking.delta.02: the match-invoice preview and book_customer_bank_match run it.

Read-only: the only side effect is the exchange-rate cache fetch_exchange_rate maintains for a cross-currency match.
Result dicts keep the TS's camelCase keys ({ok, fx, paidAmount, plan, overpayment, fee} or {ok, code, ...}).
"""

from collections.abc import Mapping
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.fx_settlement import fx_settlement_outcome
from api.bookkeeping.overpayment import is_overpayment_account, overpayment_allowed
from api.bookkeeping.payment_fee import is_payment_fee_account, payment_fee_allowed, payment_fee_shortfall
from api.common.format import _civil_from_days
from api.common.pdf.number_text import js_date_parse_ms
from api.currency import riksbanken
from api.currency.currency_utils import resolve_sek_amount
from api.invoices.apply_invoice_payment import plan_invoice_payment
from api.money import from_double, round_ore, to_double

_MS_PER_DAY = 86_400_000


def _utc_day(value: str) -> str | None:
  """`new Date(value).toISOString().split('T')[0]`, None for an Invalid Date (toISOString would throw)."""
  ms = js_date_parse_ms(value)
  if ms is None:
    return None
  return riksbanken.iso_day(*_civil_from_days(ms // _MS_PER_DAY))


async def _payment_day_rate(session: AsyncSession, currency: str, payment_date: str) -> float | None:
  try:
    day = None
    if currency != "SEK":
      day = _utc_day(payment_date)
      if day is None:
        return None
    rate_info = await riksbanken.fetch_exchange_rate(currency, day, session)  # type: ignore[arg-type]
  except Exception:
    return None
  if rate_info and to_double(rate_info["rate"]) > 0:
    return to_double(rate_info["rate"])
  return None


def _remaining_of(invoice: Mapping[str, Any]) -> Any:
  """`roundOre(invoice.remaining_amount ?? invoice.total - (invoice.paid_amount || 0))`."""
  remaining = invoice.get("remaining_amount")
  if remaining is not None:
    return round_ore(remaining)
  return round_ore(to_double(invoice["total"]) - to_double(invoice.get("paid_amount") or 0))


def plan_match_payment(
  invoice: Mapping[str, Any], paid_amount: Any, *, pure_sek: bool, overpayment_account: str | None = None, fee_account: str | None = None
) -> dict[str, Any]:
  """planMatchPayment: the payment step of a match once the payment is in the invoice's currency. The overshoot guard and
  the paid/remaining math of plan_invoice_payment (pure SEK absorbs a sub-krona öresavrundning); an overshoot of a krona or
  more settles at exactly the remaining amount when the caller named an account that may take the excess (crm#1045), and a
  shortfall settles in full when the caller named the payment provider's fee account and the gap may be one (crm#1364).
  Pure SEK only for both: a named account that may not take the gap is refused, never quietly dropped.

  {ok: True, paidAmount, plan, overpayment: {account, amount} | None, fee: {account, amount} | None} or {ok: False, code,
  currency, details[, absorbsOre]}."""
  currency = invoice["currency"]
  payment = plan_invoice_payment(invoice, paid_amount, {"absorbOreRounding": pure_sek})
  if payment["ok"]:
    if not is_payment_fee_account(fee_account) or payment["plan"]["isFullyPaid"]:
      return {"ok": True, "paidAmount": paid_amount, "plan": payment["plan"], "overpayment": None, "fee": None}
    remaining = _remaining_of(invoice)
    details = {
      "transaction_amount": paid_amount,
      "remaining_amount": remaining,
      "shortfall": round_ore(to_double(remaining) - to_double(paid_amount)),
    }
    if not pure_sek:
      return {"ok": False, "code": "MATCH_PAYMENT_FEE_NOT_ALLOWED", "currency": currency, "details": {**details, "reason": "currency"}}
    fee = payment_fee_shortfall(remaining, paid_amount)
    if fee == 0 or not payment_fee_allowed(fee_account, fee, remaining):  # type: ignore[arg-type]
      return {"ok": False, "code": "MATCH_PAYMENT_FEE_NOT_ALLOWED", "currency": currency, "details": {**details, "reason": "cap"}}
    settled = plan_invoice_payment(invoice, remaining, {"absorbOreRounding": True})
    if settled["ok"]:
      return {"ok": True, "paidAmount": remaining, "plan": settled["plan"], "overpayment": None, "fee": {"account": fee_account, "amount": fee}}
    return {"ok": True, "paidAmount": paid_amount, "plan": payment["plan"], "overpayment": None, "fee": None}

  if pure_sek and is_overpayment_account(overpayment_account):
    excess, remaining = payment["details"]["excess"], payment["details"]["remaining_amount"]
    if not overpayment_allowed(overpayment_account, excess):  # type: ignore[arg-type]
      return {"ok": False, "code": "MATCH_OVERPAYMENT_ROUNDING_CAP", "currency": currency, "details": payment["details"]}
    exact = plan_invoice_payment(invoice, remaining, {"absorbOreRounding": True})
    if exact["ok"]:
      return {
        "ok": True,
        "paidAmount": remaining,
        "plan": exact["plan"],
        "overpayment": {"account": overpayment_account, "amount": excess},
        "fee": None,
      }
  return {"ok": False, "code": payment["code"], "currency": currency, "absorbsOre": pure_sek, "details": payment["details"]}


def fx_paid_in_invoice_currency(sek_amount: Any, rate: Any, invoice: Mapping[str, Any]) -> float:
  """fxPaidInInvoiceCurrency: a SEK payment of a foreign invoice in the invoice's currency, as fx_settlement_outcome reads
  it: the whole remaining inside the band, else sek / rate."""
  return to_double(fx_settlement_outcome(sek_amount, rate, _remaining_of(invoice), "customer").paid_in_invoice_currency)


async def plan_transaction_invoice_match(
  session: AsyncSession, transaction: Mapping[str, Any], invoice: Mapping[str, Any], opts: Mapping[str, Any] | None = None
) -> dict[str, Any]:
  """planTransactionInvoiceMatch. `transaction`: {amount, amount_sek?, currency, exchange_rate?, date}; `invoice`:
  {currency, total, paid_amount?, remaining_amount?}; `opts`: {overpaymentAccount?, feeAccount?, manualExchangeRate?}.

  paidAmount is denominated in the INVOICE's currency (the unit of invoices.paid_amount / remaining_amount and
  invoice_payments.amount). The overshoot guard, the paid/remaining math and the named accounts are plan_match_payment, the
  one step the preview runs too. `fx` is {required: False} or {required: True, rate, paidInInvoiceCurrency, source}, the
  source 'manual' for a rate the caller supplied, else 'riksbanken'."""
  opts = opts or {}
  tx_currency = transaction.get("currency")
  tx_is_foreign = bool(tx_currency) and tx_currency != "SEK"
  exchange_rate = transaction.get("exchange_rate")
  amount_sek = transaction.get("amount_sek")
  if tx_is_foreign and amount_sek is None and not (exchange_rate is not None and to_double(exchange_rate) > 0):
    return {"ok": False, "code": "MATCH_INVOICE_TX_FX_RATE_MISSING"}

  tx_abs_sek = round_ore(
    resolve_sek_amount(abs(to_double(transaction["amount"])), abs(to_double(amount_sek)) if amount_sek is not None else None, tx_currency, exchange_rate)
  )

  fx: dict[str, Any] = {"required": False}
  if tx_currency != invoice["currency"]:
    manual = opts.get("manualExchangeRate")
    manual_rate = to_double(manual) if manual is not None and to_double(manual) > 0 else None
    rate = manual_rate if manual_rate is not None else await _payment_day_rate(session, invoice["currency"], transaction["date"])
    if rate is None:
      return {"ok": False, "code": "MATCH_INVOICE_FX_RATE_UNAVAILABLE"}
    fx = {
      "required": True,
      "rate": from_double(rate),
      "paidInInvoiceCurrency": from_double(fx_paid_in_invoice_currency(tx_abs_sek, rate, invoice)),
      "source": "manual" if manual_rate is not None else "riksbanken",
    }
  paid_amount = fx["paidInInvoiceCurrency"] if fx["required"] else transaction["amount"]

  step = plan_match_payment(
    invoice,
    paid_amount,
    pure_sek=tx_currency == "SEK" and invoice["currency"] == "SEK",
    overpayment_account=opts.get("overpaymentAccount"),
    fee_account=opts.get("feeAccount"),
  )
  return {**step, "fx": fx} if step["ok"] else step
