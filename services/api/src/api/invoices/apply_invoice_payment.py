"""src/lib/invoices/apply-invoice-payment.ts (ported early by invoicing.api.01): the single source of truth for
applying a payment amount to a customer invoice. It computes the new paid/remaining/status and REJECTS an
overpayment before the caller creates any journal entry, so a doomed match never burns a voucher number.

`payment_amount_in_invoice_currency` must already be in the invoice's currency; the caller owns any conversion.
The math runs in the TS's doubles through `round_ore`; amounts come back as Decimals. Result dicts keep the TS's
camelCase keys ({ok, plan: {newPaidAmount, newRemaining, isFullyPaid, newStatus, oreSettled}} or {ok, code,
details}), as the bank-match callers ported against the stub read them.
"""

from collections.abc import Mapping, Sequence
from typing import Any

from api.bookkeeping.customer_receivable_lines import is_customer_receivable_account
from api.bookkeeping.line_balance import stored_line_amount
from api.bookkeeping.ore_rounding import booked_ore_rounding, ore_settlement_residual
from api.currency.currency_utils import is_kronor_currency
from api.money import ORE_ROUNDING_ACCOUNT, ORE_ROUNDING_SETTLEMENT_MAX, ORE_TOLERANCE, from_double, round_ore, sum_ore, to_double

PAYMENT_OVERSHOOT_TOLERANCE = ORE_TOLERANCE
"""Half an öre: anything over the remaining by more than this is a real overpayment."""

ROT_RUT_RECEIVABLE_ACCOUNT = "1513"
"""BAS 1513, Kundfordringar delad faktura: Skatteverket's ROT/RUT share."""


def _d(value: Any) -> float:
  return to_double(value) if value is not None else 0.0


def _current_remaining(invoice: Mapping[str, Any]) -> float:
  """`invoice.remaining_amount ?? invoice.total - (invoice.paid_amount || 0)`."""
  remaining = invoice.get("remaining_amount")
  if remaining is not None:
    return to_double(remaining)
  return _d(invoice.get("total")) - (_d(invoice.get("paid_amount")) or 0.0)


def plan_invoice_payment(invoice: Mapping[str, Any], payment_amount_in_invoice_currency: Any, opts: Mapping[str, Any] | None = None) -> dict[str, Any]:
  """planInvoicePayment. With `absorbOreRounding`, an overshoot strictly inside the öre settlement band is accepted and
  a payment within the band settles in full (the 3740 line carries the residual); without it, the strict half-öre
  tolerance."""
  absorb_ore = bool(opts) and opts.get("absorbOreRounding") is True  # type: ignore[union-attr]
  payment = to_double(payment_amount_in_invoice_currency)
  current_remaining = _current_remaining(invoice)
  paid = _d(invoice.get("paid_amount")) or 0.0

  overshoot = round_ore(payment - current_remaining)
  is_overpayment = overshoot >= ORE_ROUNDING_SETTLEMENT_MAX if absorb_ore else payment > current_remaining + to_double(PAYMENT_OVERSHOOT_TOLERANCE)
  if is_overpayment:
    return {
      "ok": False,
      "code": "MATCH_AMOUNT_EXCEEDS_REMAINING",
      "details": {
        "transaction_amount": from_double(payment),
        "remaining_amount": round_ore(current_remaining),
        "excess": round_ore(payment - current_remaining),
      },
    }

  if absorb_ore and ore_settlement_residual(current_remaining, payment) != 0:
    return {
      "ok": True,
      "plan": {
        "newPaidAmount": round_ore(paid + current_remaining),
        "newRemaining": from_double(0.0),
        "isFullyPaid": True,
        "newStatus": "paid",
        "oreSettled": True,
      },
    }

  new_paid_amount = round_ore(paid + payment)
  new_remaining = max(from_double(0.0), round_ore(current_remaining - payment))
  is_fully_paid = new_remaining <= 0
  return {
    "ok": True,
    "plan": {
      "newPaidAmount": new_paid_amount,
      "newRemaining": new_remaining,
      "isFullyPaid": is_fully_paid,
      "newStatus": "paid" if is_fully_paid else "partially_paid",
      "oreSettled": False,
    },
  }


def derive_customer_settlement_amount(lines: Sequence[Mapping[str, Any]], deduction_cap_sek: Any) -> Any:
  """The customer-settlement amount of caller-supplied booking lines: the debit sum, less the net 1513 debit (the
  ROT/RUT deduction leg, which is Skatteverket's money) capped at the invoice's own deduction. With no deduction the
  plain debit sum (a JS double, as the TS returned it unrounded)."""
  total_debit = 0.0
  for line in lines:
    total_debit = total_debit + to_double(line["debit_amount"])
  cap = to_double(deduction_cap_sek)
  if cap <= 0:
    return from_double(total_debit)
  net = 0.0
  for line in lines:
    if line["account_number"] == ROT_RUT_RECEIVABLE_ACCOUNT:
      net = net + to_double(line["debit_amount"]) - to_double(line["credit_amount"])
  net1513 = to_double(round_ore(net))
  excluded = min(max(net1513, 0.0), cap)
  return round_ore(total_debit - excluded)


def plan_invoice_payment_for_lines(
  invoice: Mapping[str, Any], payment_amount_in_invoice_currency: Any, lines: Sequence[Mapping[str, Any]] | None, invoice_currency: str | None
) -> dict[str, Any]:
  """planInvoicePaymentForLines: absorb an öre residual only when the caller's lines book exactly that residual on 3740
  (net debit - credit equals remaining - payment); otherwise the strict plan."""
  absorb_eligible = lines is not None and invoice_currency == "SEK"
  payment = plan_invoice_payment(invoice, payment_amount_in_invoice_currency, {"absorbOreRounding": absorb_eligible})
  if not absorb_eligible or not payment["ok"] or not payment["plan"]["oreSettled"]:
    return payment

  current_remaining = _current_remaining(invoice)
  residual = ore_settlement_residual(current_remaining, to_double(payment_amount_in_invoice_currency))
  net = 0.0
  for line in lines or ():
    if line["account_number"] == ORE_ROUNDING_ACCOUNT:
      net = net + to_double(line["debit_amount"]) - to_double(line["credit_amount"])
  if round_ore(net) == residual:
    return payment
  return plan_invoice_payment(invoice, payment_amount_in_invoice_currency)


def paid_lines_ore_left(
  invoice: Mapping[str, Any], lines: Sequence[Mapping[str, Any]], invoice_currency: str | None, carried_sek: Any
) -> dict[str, Any] | None:
  """paidLinesOreLeft (at f55bc8614, ported early by banking.delta.02): what lines that settle a SEK customer invoice in
  full would leave on 1510, for an invoice whose own verifikat booked the öresavrundning (booked_ore_rounding non-zero):
  the INVOICE_PAID_ORE_LEFT details {carried, cleared, left}, for a door that plans the payment from the bank row. None
  when the lines clear what 1510 carries, or when 1510 carries the remainder.

  The lines clear their net 151x credit, each side as journal_entry_lines stores it. 1513 is Skatteverket's ROT/RUT
  share, never what 1510 carries for the customer."""
  if not is_kronor_currency(invoice_currency):
    return None
  if booked_ore_rounding(round_ore(_current_remaining(invoice)), carried_sek) == 0:
    return None
  cleared = sum_ore(
    to_double(stored_line_amount(line.get("credit_amount"))) - to_double(stored_line_amount(line.get("debit_amount")))
    for line in lines
    if is_customer_receivable_account(line["account_number"]) and line["account_number"] != ROT_RUT_RECEIVABLE_ACCOUNT
  )
  carried = round_ore(carried_sek)
  left = ore_settlement_residual(carried, cleared)
  return None if left == 0 else {"carried": carried, "cleared": cleared, "left": left}
