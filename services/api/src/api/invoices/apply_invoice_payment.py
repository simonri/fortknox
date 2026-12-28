"""src/lib/invoices/apply-invoice-payment.ts (ported early by invoicing.api.01): the single source of truth for
applying a payment amount to a customer invoice. It computes the new paid/remaining/status and REJECTS an
overpayment before the caller creates any journal entry, so a doomed match never burns a voucher number.

`payment_amount_in_invoice_currency` must already be in the invoice's currency; the caller owns any conversion.
The math runs in the TS's doubles through `round_ore`; amounts come back as Decimals. Result dicts keep the TS's
camelCase keys ({ok, plan: {newPaidAmount, newRemaining, isFullyPaid, newStatus, oreSettled}} or {ok, code,
details}), as the bank-match callers ported against the stub read them.
"""

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

from api.bookkeeping.customer_receivable_lines import is_customer_receivable_account
from api.bookkeeping.line_balance import stored_line_amount
from api.bookkeeping.ore_rounding import booked_ore_rounding, ore_settlement_residual
from api.currency.currency_utils import is_kronor_currency
from api.money import ORE_ROUNDING_ACCOUNT, ORE_ROUNDING_SETTLEMENT_MAX, ORE_TOLERANCE, equal_ore, from_double, is_zero_ore, round_ore, sum_ore, to_double

PAYMENT_OVERSHOOT_TOLERANCE = ORE_TOLERANCE
"""Half an öre: anything over the remaining by more than this is a real overpayment."""

ROT_RUT_RECEIVABLE_ACCOUNT = "1513"
"""BAS 1513, Kundfordringar delad faktura: Skatteverket's ROT/RUT share."""


def db_number(value: Any) -> Any:
  """An invoice amount as the numeric PostgREST wrote: a JS number's own digits (a double's shortest round-trip form), not
  its binary expansion."""
  return from_double(value) if isinstance(value, float) else value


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
  invoice: Mapping[str, Any],
  payment_amount_in_invoice_currency: Any,
  lines: Sequence[Mapping[str, Any]] | None,
  invoice_currency: str | None,
  carried_sek: Any = None,
) -> dict[str, Any]:
  """planInvoicePaymentForLines: absorb an öre residual only when the caller's lines book exactly that residual on 3740
  (net debit - credit equals remaining - payment); otherwise the strict plan.

  `carried_sek` (ledger_carried_sek.carried_sek_of): when the issue verifikat already booked the öresavrundning, the
  payment's 3740 carries only the rest of it, which is what the proposal books. For that invoice the lines settle in full
  exactly when they clear what 1510 carries: whatever reached the bank, 3740 takes the rest (999,75 paid where 1510
  carries 1 000: Dr 1930 999,75, Dr 3740 0,25, Cr 1510 1 000). Lines that would close the invoice with öre left on 1510
  (Cr 1510 999,75, the reskontra's figure) are refused with INVOICE_PAID_ORE_LEFT; details.carried is the figure to
  clear."""
  absorb_eligible = lines is not None and is_kronor_currency(invoice_currency)
  own_lines = lines or ()
  booked = _booked_ore_clearing(invoice, own_lines, carried_sek) if absorb_eligible else None
  if booked:
    remaining = booked["remaining"]
    # The payment is the remainder, or off it by öresavrundning only: a krona or more is planned as before (a part
    # payment, or refused as too much).
    pays_remainder = equal_ore(payment_amount_in_invoice_currency, remaining) or ore_settlement_residual(remaining, payment_amount_in_invoice_currency) != 0
    # 3740 takes öresavrundning only: a krona or more there is not rounding, and the old plan answers for it.
    net_3740 = _net_3740(own_lines)
    rounding_only = is_zero_ore(net_3740) or ore_settlement_residual(net_3740, 0) != 0
    if pays_remainder and rounding_only and equal_ore(booked["cleared"], booked["carried"]):
      return {
        "ok": True,
        "plan": {
          "newPaidAmount": round_ore((_d(invoice.get("paid_amount")) or 0.0) + to_double(remaining)),
          "newRemaining": from_double(0.0),
          "isFullyPaid": True,
          "newStatus": "paid",
          "oreSettled": not equal_ore(payment_amount_in_invoice_currency, remaining),
        },
      }

  payment = _plan_lines_payment(invoice, payment_amount_in_invoice_currency, own_lines, absorb_eligible, carried_sek)
  if not payment["ok"] or not booked or payment["plan"]["newStatus"] != "paid":
    return payment
  ore_left = _ore_left_by_booked_ore(booked)
  return {"ok": False, "code": "INVOICE_PAID_ORE_LEFT", "details": ore_left} if ore_left else payment


def paid_lines_ore_left(
  invoice: Mapping[str, Any], lines: Sequence[Mapping[str, Any]], invoice_currency: str | None, carried_sek: Any
) -> dict[str, Any] | None:
  """paidLinesOreLeft: what lines that settle a SEK customer invoice in full would leave on 1510 ({carried, cleared,
  left}), for an invoice whose own verifikat booked the öresavrundning: the refusal plan_invoice_payment_for_lines
  answers, for a door that plans the payment from something other than the lines, as the bank match does from the bank
  row. None when the lines clear what 1510 carries, or when 1510 carries the remainder."""
  if not is_kronor_currency(invoice_currency):
    return None
  booked = _booked_ore_clearing(invoice, lines, carried_sek)
  return _ore_left_by_booked_ore(booked) if booked else None


def _ore_left_by_booked_ore(booked: Mapping[str, Any]) -> dict[str, Any] | None:
  left = ore_settlement_residual(booked["carried"], booked["cleared"])
  return None if left == 0 else {"carried": booked["carried"], "cleared": booked["cleared"], "left": left}


def _plan_lines_payment(
  invoice: Mapping[str, Any], payment_amount_in_invoice_currency: Any, lines: Sequence[Mapping[str, Any]], absorb_eligible: bool, carried_sek: Any
) -> dict[str, Any]:
  payment = plan_invoice_payment(invoice, payment_amount_in_invoice_currency, {"absorbOreRounding": absorb_eligible})
  if not absorb_eligible or not payment["ok"] or not payment["plan"]["oreSettled"]:
    return payment
  current_remaining = _current_remaining(invoice)
  residual = round_ore(
    to_double(ore_settlement_residual(current_remaining, to_double(payment_amount_in_invoice_currency)))
    - to_double(booked_ore_rounding(round_ore(current_remaining), carried_sek))
  )
  return payment if _net_3740(lines) == residual else plan_invoice_payment(invoice, payment_amount_in_invoice_currency)


def _net_3740(lines: Sequence[Mapping[str, Any]]) -> Decimal:
  """The lines' net 3740, debit less credit."""
  net = 0.0
  for line in lines:
    if line["account_number"] == ORE_ROUNDING_ACCOUNT:
      net = net + to_double(line["debit_amount"]) - to_double(line["credit_amount"])
  return round_ore(net)


def _booked_ore_clearing(invoice: Mapping[str, Any], lines: Sequence[Mapping[str, Any]], carried_sek: Any) -> dict[str, Decimal] | None:
  """For a SEK invoice whose own verifikat booked the öresavrundning (booked_ore_rounding non-zero): what is still owed,
  what 1510 carries for it, and what the lines clear, their net 151x credit. 1513 is Skatteverket's ROT/RUT share, never
  what 1510 carries for the customer. None for every other invoice: the lines are planned as they always were."""
  remaining = round_ore(_current_remaining(invoice))
  if booked_ore_rounding(remaining, carried_sek) == 0:
    return None
  cleared = sum_ore(
    # Each side as journal_entry_lines stores it: rows of 333,334 x 3 clear 999,99 on 1510, not the 1 000 of their sum.
    stored_line_amount(line["credit_amount"]) - stored_line_amount(line["debit_amount"])
    for line in lines
    if is_customer_receivable_account(line["account_number"]) and line["account_number"] != ROT_RUT_RECEIVABLE_ACCOUNT
  )
  return {"remaining": remaining, "carried": round_ore(carried_sek), "cleared": cleared}
