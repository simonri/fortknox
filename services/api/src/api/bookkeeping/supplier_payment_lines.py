"""The clearing lines of a supplier-invoice payment matched against a bank transaction (port of
lib/bookkeeping/supplier-payment-lines.ts, ported early and whole by bookkeeping.api.07 for the supplier bank match).

Under faktureringsmetoden the clearing is Dr 2440 / Cr <payment account>. A sub-krona difference between the debt and
the bank movement is öresavrundning on 3740 (bank paid less than owed: vinst, Cr 3740; more: förlust, Dr 3740) and
2440 clears in full. SEK only: cross-currency settlement carries 3960/7960 elsewhere. `supplier_ore_residual` and
`supplier_ore_rounding_line` are the one place the supplier side decides öresavrundning, for both accounting methods.

The arithmetic is the TS's, in doubles; amounts leave as Decimal (the double's shortest digits), as invoice_lines does.
"""

from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from api.bookkeeping.ore_rounding import ore_rounding_line, ore_settlement_residual
from api.money import from_double, round_ore_double, to_double
from api.reconciliation import service as reconciliation
from api.supplier_invoices import service as purchasing


def _d(value: Any) -> float:
  return 0.0 if value is None else to_double(value)


def supplier_ore_residual(owed_sek: Any, bank_sek: Any) -> Decimal:
  """roundOre(owed - bank) when non-zero and strictly inside ORE_ROUNDING_SETTLEMENT_MAX, else 0.
  > 0: the bank paid LESS than owed (vinst, Cr 3740); < 0: MORE (förlust, Dr 3740)."""
  return ore_settlement_residual(owed_sek, bank_sek)


def supplier_ore_rounding_line(residual: Any) -> dict[str, Any]:
  """The 3740 line for a non-zero supplier_ore_residual. 3740 carries no VAT."""
  return dict(ore_rounding_line(residual, "supplier"))


def add_supplier_bank_fee_line(lines: list[dict[str, Any]], payment_account: str, fee_sek: Any, dimensions: Mapping[str, str] | None = None) -> None:
  """Book a bank fee that left the bank with a supplier payment: Dr 6570 Bankavgift, and the payment-account credit
  grows by the same amount so it equals the whole bank row. Mutates `lines`. `dimensions`: the settled invoice's bag,
  for a builder that tags its lines as it builds them (copied per line)."""
  fee = round_ore_double(_d(fee_sek))
  if fee <= 0:
    return

  def tag() -> dict[str, Any]:
    return {"dimensions": dict(dimensions)} if dimensions else {}

  bank_line = next((line for line in lines if line["account_number"] == payment_account and _d(line["credit_amount"]) > 0), None)
  if bank_line is not None:
    bank_line["credit_amount"] = from_double(round_ore_double(_d(bank_line["credit_amount"]) + fee))
  else:
    lines.append(
      {"account_number": payment_account, "debit_amount": Decimal(0), "credit_amount": from_double(fee), "line_description": "Utbetalning från bank", **tag()}
    )
  bank_fee = reconciliation.RESIDUAL_KINDS["bank_fee"]
  lines.append(
    {"account_number": bank_fee["account"], "debit_amount": from_double(fee), "credit_amount": Decimal(0), "line_description": bank_fee["label_sv"], **tag()}
  )


def resolve_supplier_cash_settlement(*, invoice: Mapping[str, Any], owed_sek: Any, known_bank_sek: Any = None) -> dict[str, Decimal]:
  """What a kontantmetoden supplier payment credits the payment account with ({bankSek, oreDiffSek}). SEK invoices
  only. With a known bank row the row is the payment (a sub-krona difference is öresavrundning); without one the user
  was told to pay `toPay` (supplierInvoiceDisplayFigures)."""
  owed = round_ore_double(_d(owed_sek))
  if invoice.get("currency") != "SEK" or owed <= 0:
    return {"bankSek": from_double(owed), "oreDiffSek": Decimal(0)}
  target = known_bank_sek if known_bank_sek is not None and _d(known_bank_sek) > 0 else purchasing.supplier_invoice_display_figures(invoice)["toPay"]
  ore_diff = supplier_ore_residual(owed, target)
  return {"bankSek": from_double(round_ore_double(owed - to_double(ore_diff))), "oreDiffSek": ore_diff}


def build_supplier_payment_clearing_lines(*, ap_sek: Any, bank_sek: Any, payment_account: str, bank_fee_sek: Any = None) -> dict[str, Any]:
  """The verifikat lines of a supplier payment matched against a SEK bank row ({apSek, bankSek, oreDiffSek, lines}).

  |apSek - bankSek| < ORE_ROUNDING_SETTLEMENT_MAX (and != 0): clear the full apSek off 2440, credit the bank amount,
  3740 the residual. Otherwise (exact, or a genuine partial): clear min(bankSek, apSek), no 3740 line.
  """
  ap = round_ore_double(_d(ap_sek))
  bank = round_ore_double(_d(bank_sek))
  diff = supplier_ore_residual(ap, bank)
  lines: list[dict[str, Any]] = []

  if diff != 0:
    # Clear the FULL debt off 2440 so the invoice reaches paid; the bank leg is what was paid; 3740 the residual.
    lines.append({"account_number": "2440", "debit_amount": from_double(ap), "credit_amount": Decimal(0), "line_description": "Kvittning leverantörsskuld"})
    lines.append(
      {"account_number": payment_account, "debit_amount": Decimal(0), "credit_amount": from_double(bank), "line_description": "Utbetalning från bank"}
    )
    lines.append(supplier_ore_rounding_line(diff))
    add_supplier_bank_fee_line(lines, payment_account, bank_fee_sek)
    return {"apSek": from_double(ap), "bankSek": from_double(bank), "oreDiffSek": diff, "lines": lines}

  amount = round_ore_double(min(bank, ap))
  lines.append({"account_number": "2440", "debit_amount": from_double(amount), "credit_amount": Decimal(0), "line_description": "Kvittning leverantörsskuld"})
  lines.append(
    {"account_number": payment_account, "debit_amount": Decimal(0), "credit_amount": from_double(amount), "line_description": "Utbetalning från bank"}
  )
  add_supplier_bank_fee_line(lines, payment_account, bank_fee_sek)
  return {"apSek": from_double(ap), "bankSek": from_double(bank), "oreDiffSek": Decimal(0), "lines": lines}
