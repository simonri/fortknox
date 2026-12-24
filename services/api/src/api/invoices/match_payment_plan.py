"""src/lib/invoices/match-payment-plan.ts: the payment plan for matching ONE bank transaction to ONE customer invoice:
the FX resolution and the plan_invoice_payment call (overshoot guard, öresavrundning, paid/remaining/status) the booking
runs before it posts anything.

Shared with the MCP tools that STAGE that operation, so a match the approval would refuse is refused when it is staged,
from the same inputs: the two currencies, the pure-SEK öre absorption and the invoice's remaining amount after earlier
partial payments (crm#253).

An overshoot of a krona or more is refused unless the caller names where the excess goes (`overpaymentAccount`, pure SEK
only, api.bookkeeping.overpayment): the invoice then settles for exactly its remaining amount and `overpayment` carries
the excess. The mirror: a SEK row a krona or more SHORT is a partial payment unless the caller names `feeAccount` (6570,
api.bookkeeping.payment_fee): the invoice then settles in full and `fee` carries the shortfall (crm#1364). That step,
after FX, is plan_match_payment.

Read-only: the only side effect is the exchange-rate cache fetch_exchange_rate maintains for a cross-currency match.
Result dicts keep the TS's camelCase keys ({ok, fx, paidAmount, plan, overpayment, fee} or {ok, code, ...}).
"""

from collections.abc import Mapping
from decimal import Decimal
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
from api.money import Number, from_double, round_ore, to_double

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


def _remaining(invoice: Mapping[str, Any]) -> Decimal:
  remaining = invoice.get("remaining_amount")
  return round_ore(remaining if remaining is not None else to_double(invoice["total"]) - to_double(invoice.get("paid_amount") or 0))


def plan_match_payment(
  invoice: Mapping[str, Any], paid_amount: Any, *, pure_sek: bool, overpayment_account: str | None = None, fee_account: str | None = None
) -> dict[str, Any]:
  """planMatchPayment: the payment step of a match once the payment is in the invoice's currency. Pure. The agent stage
  and commit paths, the dashboard match route and its preview all run this one step, so the preview cannot show a
  booking the route refuses (crm#1045).

  `fee_account`: a payment short of the remaining amount settles it in full when the caller names the account for the
  payment provider's fee, pure SEK only and under its cap; otherwise the named account is refused rather than quietly
  booking a partial payment the caller did not ask for. Unused when the payment settles anyway."""
  currency = invoice["currency"]
  payment = plan_invoice_payment(invoice, paid_amount, {"absorbOreRounding": pure_sek})
  if payment["ok"]:
    as_paid = {"ok": True, "paidAmount": paid_amount, "plan": payment["plan"], "overpayment": None, "fee": None}
    if fee_account is None or not is_payment_fee_account(fee_account) or payment["plan"]["isFullyPaid"]:
      return as_paid
    remaining = _remaining(invoice)
    details = {
      "transaction_amount": paid_amount,
      "remaining_amount": remaining,
      "shortfall": round_ore(to_double(remaining) - to_double(paid_amount)),
    }
    if not pure_sek:
      return {"ok": False, "code": "MATCH_PAYMENT_FEE_NOT_ALLOWED", "currency": currency, "details": {**details, "reason": "currency"}}
    fee = payment_fee_shortfall(remaining, paid_amount)
    if fee == 0 or not payment_fee_allowed(fee_account, fee, remaining):
      return {"ok": False, "code": "MATCH_PAYMENT_FEE_NOT_ALLOWED", "currency": currency, "details": {**details, "reason": "cap"}}
    # Exactly the remaining amount: plan_invoice_payment settles it in full.
    settled = plan_invoice_payment(invoice, remaining, {"absorbOreRounding": True})
    if settled["ok"]:
      return {"ok": True, "paidAmount": remaining, "plan": settled["plan"], "overpayment": None, "fee": {"account": fee_account, "amount": fee}}
    return as_paid

  # The user named where the excess goes: settle exactly the remaining amount and hand the excess to the verifikat
  # builders. Pure SEK only: a cross-currency excess has no SEK amount the user agreed to.
  if pure_sek and overpayment_account is not None and is_overpayment_account(overpayment_account):
    excess, remaining = payment["details"]["excess"], payment["details"]["remaining_amount"]
    if not overpayment_allowed(overpayment_account, excess):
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


def fx_paid_in_invoice_currency(sek_amount: Number, rate: Number, invoice: Mapping[str, Any]) -> Decimal:
  """fxPaidInInvoiceCurrency: a SEK payment of a foreign-currency invoice, in the invoice's currency, as
  fx_settlement_outcome reads it: the whole remaining inside the band, else sek / rate. An amount above the band goes on
  to the overshoot guard in plan_match_payment, the refusal."""
  return fx_settlement_outcome(sek_amount, rate, _remaining(invoice), "customer").paid_in_invoice_currency


async def plan_transaction_invoice_match(
  session: AsyncSession, transaction: Mapping[str, Any], invoice: Mapping[str, Any], opts: Mapping[str, Any] | None = None
) -> dict[str, Any]:
  """planTransactionInvoiceMatch. `transaction`: {amount, amount_sek?, currency, exchange_rate?, date}; `invoice`:
  {currency, total, paid_amount?, remaining_amount?}; `opts`: {overpaymentAccount?, feeAccount?, manualExchangeRate?}.

  paidAmount is denominated in the INVOICE's currency (the unit of invoices.paid_amount / remaining_amount and
  invoice_payments.amount). Pure-SEK settlements absorb sub-krona öresavrundning, as the dashboard and v1 routes do.
  `fx.source` is the rate's provenance: 'manual' (the caller's, from a bank statement) or 'riksbanken'."""
  options = opts or {}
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
    manual = options.get("manualExchangeRate")
    manual_rate = to_double(manual) if manual is not None and to_double(manual) > 0 else None
    rate = manual_rate if manual_rate is not None else await _payment_day_rate(session, invoice["currency"], transaction["date"])
    if rate is None:
      return {"ok": False, "code": "MATCH_INVOICE_FX_RATE_UNAVAILABLE"}
    fx = {
      "required": True,
      "rate": from_double(rate),
      "paidInInvoiceCurrency": fx_paid_in_invoice_currency(tx_abs_sek, rate, invoice),
      "source": "manual" if manual_rate is not None else "riksbanken",
    }
  paid_amount = fx["paidInInvoiceCurrency"] if fx["required"] else transaction["amount"]

  step = plan_match_payment(
    invoice,
    paid_amount,
    pure_sek=tx_currency == "SEK" and invoice["currency"] == "SEK",
    overpayment_account=options.get("overpaymentAccount"),
    fee_account=options.get("feeAccount"),
  )
  return {**step, "fx": fx} if step["ok"] else step
