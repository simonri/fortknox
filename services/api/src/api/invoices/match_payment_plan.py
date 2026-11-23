"""src/lib/invoices/match-payment-plan.ts (invoicing.api.07): the payment plan for matching ONE bank transaction to ONE
customer invoice: the FX resolution and the plan_invoice_payment call (overshoot guard, öresavrundning,
paid/remaining/status) the agent commit executor runs before it posts anything.

Shared with the MCP tools that STAGE that operation, so a match the approval would refuse is refused when it is staged,
from the same inputs: the two currencies, the pure-SEK öre absorption and the invoice's remaining amount after earlier
partial payments (crm#253).

Read-only: the only side effect is the exchange-rate cache fetch_exchange_rate maintains for a cross-currency match.
Result dicts keep the TS's camelCase keys ({ok, fx, paidAmount, plan} or {ok, code, ...}).
"""

from collections.abc import Mapping
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.format import _civil_from_days
from api.common.pdf.number_text import js_date_parse_ms
from api.currency import riksbanken
from api.currency.currency_utils import resolve_sek_amount
from api.invoices.apply_invoice_payment import plan_invoice_payment
from api.money import from_double, js_math_round, js_round2, to_double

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


async def plan_transaction_invoice_match(session: AsyncSession, transaction: Mapping[str, Any], invoice: Mapping[str, Any]) -> dict[str, Any]:
  """planTransactionInvoiceMatch. `transaction`: {amount, amount_sek?, currency, exchange_rate?, date}; `invoice`:
  {currency, total, paid_amount?, remaining_amount?}.

  paidAmount is denominated in the INVOICE's currency (the unit of invoices.paid_amount / remaining_amount and
  invoice_payments.amount). Pure-SEK settlements absorb sub-krona öresavrundning, as the dashboard and v1 routes do."""
  tx_currency = transaction.get("currency")
  tx_is_foreign = bool(tx_currency) and tx_currency != "SEK"
  exchange_rate = transaction.get("exchange_rate")
  amount_sek = transaction.get("amount_sek")
  if tx_is_foreign and amount_sek is None and not (exchange_rate is not None and to_double(exchange_rate) > 0):
    return {"ok": False, "code": "MATCH_INVOICE_TX_FX_RATE_MISSING"}

  tx_abs_sek = js_round2(
    resolve_sek_amount(abs(to_double(transaction["amount"])), abs(to_double(amount_sek)) if amount_sek is not None else None, tx_currency, exchange_rate)
  )

  fx: dict[str, Any] = {"required": False}
  if tx_currency != invoice["currency"]:
    rate = await _payment_day_rate(session, invoice["currency"], transaction["date"])
    if rate is None:
      return {"ok": False, "code": "MATCH_INVOICE_FX_RATE_UNAVAILABLE"}
    fx = {
      "required": True,
      "rate": from_double(rate),
      "paidInInvoiceCurrency": from_double(js_math_round((to_double(tx_abs_sek) / rate) * 10000) / 10000),
    }
  paid_amount = fx["paidInInvoiceCurrency"] if fx["required"] else transaction["amount"]

  pure_sek = tx_currency == "SEK" and invoice["currency"] == "SEK"
  payment = plan_invoice_payment(invoice, paid_amount, {"absorbOreRounding": pure_sek})
  if not payment["ok"]:
    return {"ok": False, "code": payment["code"], "currency": invoice["currency"], "absorbsOre": pure_sek, "details": payment["details"]}
  return {"ok": True, "fx": fx, "paidAmount": paid_amount, "plan": payment["plan"]}
