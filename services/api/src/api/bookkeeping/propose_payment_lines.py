"""The payment dialog's proposed verifikat rows (port of lib/bookkeeping/propose-payment-lines.ts, ported early by
bookkeeping.api.06).

No DB: all inputs are plain data, with the TS's camelCase keys ({invoice, accountingMethod, entityType,
paymentAccount, exchangeRateDifference?, companyOreRounding?}; the caller names the account the money landed on). The
arithmetic is the TS's, in doubles; the rows carry the amounts as the strings the form holds ('' for zero).
"""

from collections.abc import Mapping
from typing import Any, Literal

from api.accounts import service as currency
from api.bookkeeping.invoice_lines import InvoiceFxRateMissingError, build_invoice_cash_lines
from api.bookkeeping.ledger_carried_sek import stated_settlement
from api.bookkeeping.ore_rounding import booked_ore_rounding, fx_difference_line, ore_rounding_line, ore_settlement_residual
from api.bookkeeping.propose_send_lines import to_form_amount, to_form_line
from api.currency.currency_utils import is_kronor_currency
from api.invoices import service as invoicing
from api.money import from_double, js_math_round, round_ore_double, to_double

_ORE_TOLERANCE = 0.005

type AccountingMethod = Literal["accrual", "cash"]


def _num(value: Any, default: float = 0.0) -> float:
  """`value ?? default` as a double."""
  return default if value is None else to_double(value)


def resolve_invoice_payment_source_type(
  *, invoice_already_booked: bool, accounting_method: AccountingMethod
) -> Literal["invoice_cash_payment", "invoice_paid"]:
  """resolveInvoicePaymentSourceType: revenue is recognised at payment (kontantmetoden, invoice_cash_payment) only
  when the invoice has no prior issuance verifikat and the company is on the cash method; otherwise the payment clears
  the receivable (invoice_paid). Shared by the dialog's preview and the mark-paid route so the series never drift."""
  use_cash_entry = not invoice_already_booked and accounting_method == "cash"
  return "invoice_cash_payment" if use_cash_entry else "invoice_paid"


def propose_payment_lines(input_: Mapping[str, Any]) -> list[dict[str, Any]]:
  """proposePaymentLines. Accrual: Dr paymentAccount, Cr 1510, optional kursdiff (3960/7960) or öresavrundning (3740).
  Cash: the kontantmetoden entry of build_invoice_cash_lines.

  invoice.carried_sek is what 1510 carries (carriedSekOf), for a foreign invoice and for a SEK invoice whose issue
  verifikat booked the öresavrundning: the proposal clears exactly that, so nothing is stranded on a paid invoice and
  the öre are not booked twice."""
  invoice = input_["invoice"]
  accounting_method = input_["accountingMethod"]
  entity_type = input_["entityType"]
  exchange_rate_difference = input_.get("exchangeRateDifference")
  payment_account = input_.get("paymentAccount")
  desc = f"Betalning faktura {invoice['invoice_number']}" if invoice.get("invoice_number") else "Betalning faktura"

  # #1717: an invoice with a prior partial payment gets a proposal that clears the actual remaining.
  remaining_aware = _propose_remaining_aware_lines(invoice, accounting_method, payment_account, desc)
  if remaining_aware is not None:
    return _with_invoice_dimensions(remaining_aware, invoice)

  # Öresavrundning: when it applies the customer pays the rounded "Att betala"; the bank leg is the rounded amount
  # and 3740 carries the residual. getDisplayTotal's delta is 0 whenever rounding does not apply.
  company_ore_rounding = input_.get("companyOreRounding")
  rounding_delta = invoicing.get_display_total(
    {"total": invoice["total"], "currency": invoice["currency"], "ore_rounding": invoice.get("ore_rounding")},
    None if company_ore_rounding is None else {"ore_rounding": company_ore_rounding},
  )["rounding_delta"]

  if accounting_method == "cash":
    return _propose_cash_lines(invoice, payment_account, entity_type, to_double(rounding_delta))

  # 1513 is a kronor receivable: the deduction converts with the invoice's booking rate or not at all.
  deduction_sek = _resolve_deduction_sek(invoice)

  return _with_invoice_dimensions(
    _propose_accrual_lines(invoice, payment_account, desc, exchange_rate_difference, to_double(rounding_delta), deduction_sek),
    invoice,
  )


def _propose_remaining_aware_lines(invoice: Mapping[str, Any], accounting_method: str, payment_account: str, desc: str) -> list[dict[str, Any]] | None:
  """The remaining-aware proposal for a partially paid invoice (#1717), or None where the full-total proposal applies.

  SEK + accrual + no ROT/RUT deduction only (or a deduction Skatteverket refused, whose share the reclaim voucher
  moved back to 1510). 0 < remaining < 1 kr: a bank-less write-off Dr 3740 / Cr 1510. Otherwise Dr bank / Cr 1510."""
  if accounting_method != "accrual":
    return None
  if invoice.get("currency") != "SEK":
    return None
  reclaimed = _num(invoice.get("deduction_reclaimed_total"))
  if _num(invoice.get("deduction_total")) > 0 and not reclaimed > 0:
    return None

  total = round_ore_double(to_double(invoice["total"]) - _num(invoice.get("deduction_total")) + reclaimed)
  remaining_amount = invoice.get("remaining_amount")
  remaining = round_ore_double(to_double(remaining_amount) if remaining_amount is not None else total - _num(invoice.get("paid_amount")))
  has_partial = remaining > _ORE_TOLERANCE and total - remaining > _ORE_TOLERANCE
  if not has_partial:
    return None

  # The issue verifikat booked the öresavrundning (carriedSekOf): 1510 gives up what it carries, the bank the remaining,
  # and 3740 the difference, so the öre on the issue verifikat are not booked twice.
  carried_sek = invoice.get("carried_sek")
  if booked_ore_rounding(from_double(remaining), carried_sek) != 0:
    carried = round_ore_double(to_double(carried_sek))
    lines = [
      {"account_number": payment_account, "debit_amount": to_form_amount(remaining), "credit_amount": "", "line_description": desc},
      {"account_number": "1510", "debit_amount": "", "credit_amount": to_form_amount(carried), "line_description": desc},
    ]
    issue_ore = ore_settlement_residual(from_double(carried), from_double(remaining))
    if issue_ore != 0:
      lines.append(to_form_line(ore_rounding_line(issue_ore, "customer")))
    return lines

  # Nothing arrives at the bank, so the whole remaining is the residual; öresavrundning only inside the band.
  residual = ore_settlement_residual(from_double(remaining), 0)
  if residual != 0:
    return [
      to_form_line(ore_rounding_line(residual, "customer")),
      {"account_number": "1510", "debit_amount": "", "credit_amount": to_form_amount(remaining), "line_description": desc},
    ]

  return [
    {"account_number": payment_account, "debit_amount": to_form_amount(remaining), "credit_amount": "", "line_description": desc},
    {"account_number": "1510", "debit_amount": "", "credit_amount": to_form_amount(remaining), "line_description": desc},
  ]


def _with_invoice_dimensions(lines: list[dict[str, Any]], invoice: Mapping[str, Any]) -> list[dict[str, Any]]:
  """Dimensions PR7: the invoice's default bag on every proposed leg (as the payment verifikat stamps it)."""
  bag = invoice.get("default_dimensions")
  if bag:
    return [{**line, "dimensions": dict(bag)} for line in lines]
  return lines


def _resolve_deduction_sek(invoice: Mapping[str, Any]) -> float:
  deduction = _num(invoice.get("deduction_total"))
  if deduction <= 0:
    return 0.0
  sek = currency.resolve_sek_amount_or_null(invoice.get("deduction_total"), None, invoice.get("currency"), invoice.get("exchange_rate"))
  if sek is None:
    raise InvoiceFxRateMissingError(invoice.get("currency"))  # type: ignore[arg-type]
  return round_ore_double(to_double(sek))


def _propose_accrual_lines(
  invoice: Mapping[str, Any],
  payment_account: str,
  desc: str,
  exchange_rate_difference: Any = None,
  rounding_delta: float = 0.0,
  deduction_sek: float = 0.0,
) -> list[dict[str, Any]]:
  # The customer's share only: 1510 was debited total minus the ROT/RUT deduction at issue (1513 took the rest).
  resolved = to_double(currency.resolve_sek_amount(invoice["total"], invoice.get("total_sek"), invoice.get("currency"), invoice.get("exchange_rate")))
  sek_at_rate = round_ore_double(resolved - deduction_sek)
  carried_sek = invoice.get("carried_sek")
  booked_sek_amount = sek_at_rate if carried_sek is None else to_double(carried_sek)
  lines: list[dict[str, Any]] = []

  erd = 0.0 if exchange_rate_difference is None else to_double(exchange_rate_difference)
  if erd and erd != 0:
    bank_sek, gain_sek = stated_settlement(cleared=booked_sek_amount, sek_at_rate=sek_at_rate, difference=erd)
    lines.append({"account_number": payment_account, "debit_amount": to_form_amount(bank_sek), "credit_amount": "", "line_description": desc})
    lines.append({"account_number": "1510", "debit_amount": "", "credit_amount": to_form_amount(booked_sek_amount), "line_description": desc})
    if gain_sek != 0:
      lines.append(to_form_line(fx_difference_line(gain_sek)))
  else:
    amount = js_math_round(booked_sek_amount * 100) / 100
    # The customer pays "Att betala": the total plus the öresavrundning. On a SEK invoice whose issue verifikat booked
    # that rounding, 1510 carries it already (carried_sek), so the residual below is 0 and 3740 is not booked twice. A
    # foreign invoice has no rounding: the bank takes what 1510 carries.
    bank = round_ore_double((sek_at_rate if is_kronor_currency(invoice.get("currency")) else amount) + rounding_delta)
    lines.append({"account_number": payment_account, "debit_amount": to_form_amount(bank), "credit_amount": "", "line_description": desc})
    lines.append({"account_number": "1510", "debit_amount": "", "credit_amount": to_form_amount(amount), "line_description": desc})
    residual = ore_settlement_residual(amount, bank)
    if residual != 0:
      lines.append(to_form_line(ore_rounding_line(residual, "customer")))

  return lines


def _propose_cash_lines(invoice: Mapping[str, Any], payment_account: str, entity_type: str, rounding_delta: float = 0.0) -> list[dict[str, Any]]:
  """The kontantmetoden proposal: build_invoice_cash_lines, the builder the cash verifikat books on every other door.
  With öresavrundning the customer pays the rounded "Att betala", given to the builder as the known bank amount.
  Kontantmetoden only reaches here: a ROT/RUT invoice books its first step (the customer's share)."""

  def build(known_bank_sek: Any = None) -> dict[str, Any]:
    return build_invoice_cash_lines(invoice, entity_type, invoice.get("customer_name"), payment_account, known_bank_sek, None, {"deferDeductionShare": True})

  lines = build()["lines"]
  if rounding_delta != 0:
    # The builder's first line is the settlement debit: the customer share.
    lines = build(from_double(round_ore_double(to_double(lines[0]["debit_amount"]) + rounding_delta)))["lines"]
  return [to_form_line(line) for line in lines]
