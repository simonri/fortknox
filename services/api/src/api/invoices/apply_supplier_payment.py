"""src/lib/invoices/apply-supplier-payment.ts (invoicing.api.03): the single source of truth for applying a payment
to a SUPPLIER invoice, the supplier-side mirror of `plan_invoice_payment` (api.invoices.apply_invoice_payment).

`plan_supplier_payment` computes the new paid/remaining/status and REJECTS an overpayment before the caller creates any
journal entry, so a doomed match never burns a voucher number. With `absorbOreRounding` (callers pass it only for
same-currency SEK settlements) a payment within the öre band of the remaining settles the invoice in full and the
residual is booked on BAS 3740 by the line builder.

`plan_supplier_bank_match` is the whole plan of matching one bank row to one supplier invoice: the 6570 bank fee
split, the overshoot guard, öresavrundning, the SEK and kursdifferens resolution and the kontantmetoden refusals, so
every door (the dashboard POST, its preview and the v1 POST) plans the same way.

As in apply_invoice_payment, the math runs in the TS's doubles; amounts come back as Decimals, and the result dicts keep
the TS's camelCase keys, as the bank-match callers read them.
"""

from collections.abc import Mapping
from typing import Any

from api.bookkeeping.booking_mode import cash_partial_block_reason
from api.money import ORE_ROUNDING_SETTLEMENT_MAX, ORE_TOLERANCE, from_double, js_math_round, round_ore_double, to_double
from api.reconciliation.residual import RESIDUAL_MAX_AMOUNT

_ORE_MAX = to_double(ORE_ROUNDING_SETTLEMENT_MAX)
_ORE_TOL = to_double(ORE_TOLERANCE)


def _num(value: Any) -> float | None:
  return None if value is None else to_double(value)


def _dec(value: float | None) -> Any:
  return None if value is None else from_double(value)


def _round2(x: float) -> float:
  """`Math.round(x * 100) / 100`."""
  return js_math_round(x * 100) / 100


def _plan_supplier_payment(invoice: Mapping[str, Any], payment: float, absorb_ore: bool) -> dict[str, Any]:
  """planSupplierPayment on doubles: the plan's amounts stay doubles for plan_supplier_bank_match's own math."""
  paid = _num(invoice.get("paid_amount")) or 0.0
  stored_remaining = _num(invoice.get("remaining_amount"))
  current_remaining = stored_remaining if stored_remaining is not None else to_double(invoice["total"]) - paid

  # With öre absorption the band is open at one krona (a rounded-up whole-krona payment is not an overpayment, but an
  # excess of exactly one krona is); otherwise the strict half-öre tolerance.
  overshoots = round_ore_double(payment - current_remaining) >= _ORE_MAX if absorb_ore else payment > current_remaining + _ORE_TOL
  if overshoots:
    return {
      "ok": False,
      "code": "MATCH_SI_AMOUNT_EXCEEDS_REMAINING",
      "details": {
        "transaction_amount": payment,
        "remaining_amount": round_ore_double(current_remaining),
        "excess": round_ore_double(payment - current_remaining),
      },
    }

  diff = round_ore_double(current_remaining - payment)
  if absorb_ore and abs(diff) < _ORE_MAX:
    return {
      "ok": True,
      "plan": {
        "newPaidAmount": round_ore_double(paid + current_remaining),
        "newRemaining": 0.0,
        "isFullyPaid": True,
        "newStatus": "paid",
        # Only an actual residual needs a 3740 line; an exact payment does not.
        "oreSettled": abs(diff) >= _ORE_TOL,
      },
    }

  new_paid_amount = round_ore_double(paid + payment)
  new_remaining = max(0.0, round_ore_double(current_remaining - payment))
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


def _decimal_plan(result: dict[str, Any]) -> dict[str, Any]:
  if not result["ok"]:
    details = result["details"]
    return {
      "ok": False,
      "code": result["code"],
      "details": {key: from_double(details[key]) for key in ("transaction_amount", "remaining_amount", "excess")},
    }
  plan = result["plan"]
  return {"ok": True, "plan": {**plan, "newPaidAmount": from_double(plan["newPaidAmount"]), "newRemaining": from_double(plan["newRemaining"])}}


def plan_supplier_payment(invoice: Mapping[str, Any], payment_amount_in_invoice_currency: Any, opts: Mapping[str, Any] | None = None) -> dict[str, Any]:
  """planSupplierPayment: {ok: True, plan: {newPaidAmount, newRemaining, isFullyPaid, newStatus, oreSettled}} or {ok:
  False, code: 'MATCH_SI_AMOUNT_EXCEEDS_REMAINING', details: {transaction_amount, remaining_amount, excess}}.
  `payment_amount_in_invoice_currency` must already be in the invoice's currency."""
  absorb_ore = bool(opts) and opts.get("absorbOreRounding") is True  # type: ignore[union-attr]
  return _decimal_plan(_plan_supplier_payment(invoice, to_double(payment_amount_in_invoice_currency), absorb_ore))


def _split_supplier_bank_fee(payment_amount: float, remaining: float, bank_sek: float | None, invoice_rate: float | None, absorb: bool) -> dict[str, Any]:
  unchanged = {"paymentAmount": payment_amount, "bankSek": bank_sek, "feeSek": 0.0}
  excess = round_ore_double(payment_amount - remaining)
  # With öre absorption the band is open at one krona, exactly where planSupplierPayment draws it: an excess strictly
  # under a krona is öresavrundning (3740), one of a krona or more is a fee.
  within_tolerance = excess < _ORE_MAX if absorb else payment_amount <= remaining + _ORE_TOL
  if within_tolerance:
    return unchanged

  if bank_sek is not None:
    fee_sek: float | None = round_ore_double((bank_sek * excess) / payment_amount)
  elif invoice_rate is not None and invoice_rate > 0:
    fee_sek = round_ore_double(excess * invoice_rate)
  else:
    fee_sek = None
  if fee_sek is None or fee_sek <= 0 or fee_sek > RESIDUAL_MAX_AMOUNT:
    return unchanged

  return {
    "paymentAmount": round_ore_double(remaining),
    "bankSek": round_ore_double(bank_sek - fee_sek) if bank_sek is not None else None,
    "feeSek": fee_sek,
  }


def split_supplier_bank_fee(args: Mapping[str, Any]) -> dict[str, Any]:
  """splitSupplierBankFee: split a same-currency bank row that pays MORE than the remaining balance into the invoice
  part and a bank fee (6570), the excess converted at the row's own rate when its SEK is known, else at
  `invoiceRate`. Unchanged (feeSek 0) when the row does not overpay, when the fee's SEK is unknown or when it exceeds
  RESIDUAL_MAX_AMOUNT. `args`: {paymentAmount, remaining, bankSek, invoiceRate, absorbOreRounding?}."""
  split = _split_supplier_bank_fee(
    to_double(args["paymentAmount"]),
    to_double(args["remaining"]),
    _num(args.get("bankSek")),
    _num(args.get("invoiceRate")),
    bool(args.get("absorbOreRounding")),
  )
  return {"paymentAmount": from_double(split["paymentAmount"]), "bankSek": _dec(split["bankSek"]), "feeSek": from_double(split["feeSek"])}


def plan_supplier_bank_match(args: Mapping[str, Any]) -> dict[str, Any]:
  """planSupplierBankMatch: the whole payment plan of matching one bank row (`args.transaction` {amount (negative),
  currency, amount_sek?}) to one supplier invoice (`args.invoice` {total, paid_amount?, remaining_amount?, currency,
  exchange_rate?, registration_journal_entry_id?}) under `args.accountingMethod`. Pure, and it refuses up front what
  the generator would refuse mid-booking, so no voucher number is burnt.

  {ok: True, plan: {newPaidAmount, newRemaining, isFullyPaid, newStatus, oreSettled, settledAmount, bankFeeSek,
  booking}} (booking {kind: 'cash', settledBankSek, bankFeeSek} | {kind: 'clearing', paymentAmount,
  exchangeRateDifference?, sekClearingDebt?, bankFeeSek}; settledBankSek is None where the TS left it undefined) or
  {ok: False, code, details}."""
  invoice, transaction = args["invoice"], args["transaction"]
  accounting_method = args.get("accountingMethod") or "accrual"
  invoice_currency, transaction_currency = invoice["currency"], transaction["currency"]
  tx_amount_abs = abs(to_double(transaction["amount"]))
  paid = _num(invoice.get("paid_amount"))
  stored_remaining = _num(invoice.get("remaining_amount"))
  remaining = stored_remaining if stored_remaining is not None else round_ore_double(to_double(invoice["total"]) - (paid or 0.0))
  same_currency = transaction_currency == invoice_currency

  # Pure SEK settlements clear through the SEK clearing builder (3740); foreign legs keep the kursdifferens path.
  is_pure_sek = transaction_currency == "SEK" and invoice_currency == "SEK"

  # SEK that left the bank for the whole row, when known. The raw foreign amount must never stand in for it.
  amount_sek = _num(transaction.get("amount_sek"))
  if transaction_currency == "SEK":
    bank_sek_row: float | None = tx_amount_abs
  else:
    bank_sek_row = abs(amount_sek) if amount_sek is not None else None

  # A same-currency row that pays MORE than the remaining settles the invoice in full with the excess on 6570; a
  # cross-currency match settles whatever remains.
  invoice_fx_rate = _num(invoice.get("exchange_rate"))
  fee_split = (
    _split_supplier_bank_fee(tx_amount_abs, remaining, bank_sek_row, 1.0 if invoice_currency == "SEK" else invoice_fx_rate, is_pure_sek)
    if same_currency
    else None
  )
  bank_fee_sek = fee_split["feeSek"] if fee_split else 0.0
  payment_amount_invoice_currency = fee_split["paymentAmount"] if fee_split else remaining

  ledger = _plan_supplier_payment(
    {"total": invoice["total"], "paid_amount": invoice.get("paid_amount"), "remaining_amount": remaining},
    payment_amount_invoice_currency,
    is_pure_sek,
  )
  if not ledger["ok"]:
    return _decimal_plan(ledger)

  # SEK the invoice was booked at for this portion, rounded as the registration entry rounded it.
  if invoice_currency == "SEK":
    booked_sek: float | None = payment_amount_invoice_currency
  elif invoice_fx_rate and invoice_fx_rate > 0:
    booked_sek = _round2(payment_amount_invoice_currency * invoice_fx_rate)
  else:
    booked_sek = None

  # SEK that left the bank for the invoice part (net of any fee); with neither on file, refuse.
  bank_sek_stored = fee_split["bankSek"] if fee_split else bank_sek_row
  actual_bank_sek = bank_sek_stored if bank_sek_stored is not None else booked_sek
  if actual_bank_sek is None:
    return {"ok": False, "code": "SI_FX_RATE_MISSING", "details": {"transaction_currency": transaction_currency, "invoice_currency": invoice_currency}}
  original_booked_sek = booked_sek if booked_sek is not None else actual_bank_sek
  # Positive = kursvinst, negative = kursförlust.
  exchange_rate_difference = _round2(original_booked_sek - actual_bank_sek)

  full_settlement = not same_currency or ledger["plan"]["isFullyPaid"]

  # Route on the invoice's booking state: only a true kontantmetoden invoice (no registration verifikat) books expense
  # and VAT at payment.
  invoice_already_booked = bool(invoice.get("registration_journal_entry_id"))
  use_cash_entry = not invoice_already_booked and accounting_method == "cash"

  if use_cash_entry and exchange_rate_difference != 0 and not full_settlement:
    return {
      "ok": False,
      "code": "MATCH_SI_CASH_FX_UNSUPPORTED",
      "details": {
        "exchangeRateDifference": from_double(exchange_rate_difference),
        "invoiceCurrency": invoice_currency,
        "transactionCurrency": transaction_currency,
      },
    }

  cash_block = cash_partial_block_reason(
    invoice_already_booked=invoice_already_booked,
    accounting_method=accounting_method,
    prior_paid_amount=invoice.get("paid_amount"),
    pays_remaining_in_full=full_settlement,
  )
  if cash_block:
    return {
      "ok": False,
      "code": "SI_CASH_PARTIAL_UNSUPPORTED",
      "details": {"reason": cash_block, "payment_amount": from_double(tx_amount_abs), "remaining_amount": from_double(remaining)},
    }

  booking: dict[str, Any]
  if use_cash_entry:
    settled_bank_sek = actual_bank_sek if is_pure_sek or exchange_rate_difference != 0 else None
    # Without a settlement SEK the cash builder translates at the invoice's own rate; a foreign invoice with none
    # would throw mid-booking, so refuse here with the same code.
    if settled_bank_sek is None and invoice_currency != "SEK" and booked_sek is None:
      return {"ok": False, "code": "SI_FX_RATE_MISSING", "details": {"transaction_currency": transaction_currency, "invoice_currency": invoice_currency}}
    booking = {"kind": "cash", "settledBankSek": _dec(settled_bank_sek), "bankFeeSek": from_double(bank_fee_sek)}
  elif is_pure_sek:
    booking = {
      "kind": "clearing",
      "paymentAmount": from_double(actual_bank_sek),
      "sekClearingDebt": from_double(remaining),
      "bankFeeSek": from_double(bank_fee_sek),
    }
  elif exchange_rate_difference != 0:
    booking = {
      "kind": "clearing",
      "paymentAmount": from_double(original_booked_sek),
      "exchangeRateDifference": from_double(exchange_rate_difference),
      "bankFeeSek": from_double(bank_fee_sek),
    }
  else:
    booking = {"kind": "clearing", "paymentAmount": from_double(actual_bank_sek), "bankFeeSek": from_double(bank_fee_sek)}

  plan = _decimal_plan(ledger)["plan"]
  return {
    "ok": True,
    "plan": {
      **plan,
      "settledAmount": from_double(round_ore_double(ledger["plan"]["newPaidAmount"] - (paid or 0.0))),
      "bankFeeSek": from_double(bank_fee_sek),
      "booking": booking,
    },
  }
