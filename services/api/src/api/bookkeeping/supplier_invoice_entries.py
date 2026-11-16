"""Supplier-invoice verifikat generators (port of lib/bookkeeping/supplier-invoice-entries.ts, in part).

Ported early by bookkeeping.api.07 for the supplier bank match (supplier-bank-match-entry.ts): SI_FX_RATE_MISSING /
SupplierInvoiceFxRateMissingError, DEFAULT_SUPPLIER_PAYMENT_ACCOUNT, toSekOrThrow, the payment verifikat under
faktureringsmetoden (buildSupplierInvoicePaymentLines, createSupplierInvoicePaymentEntry) and under kontantmetoden
(buildSupplierInvoiceCashLines, createSupplierInvoiceCashEntry), with the private helpers they use (groupExpenseBuckets,
itemsHaveVat, groupVatByRate, groupBaseByRate, slpBaseSek, groupNonBasisBaseByRate). The registration, privately-paid
and credit-note generators stay with bookkeeping.api.08.

The arithmetic is the TS's, in doubles (plain left-to-right sums); line amounts leave as Decimal (the double's shortest
digits), as invoice_lines does. Invoices and items are the rows as dicts; the engine is called through its module.
"""

from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal
from typing import Any

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts import service as currency_utils
from api.bookkeeping import engine
from api.bookkeeping.invoice_entries import bank_booking_context
from api.bookkeeping.line_side import credit_natural, debit_natural
from api.bookkeeping.slp_lines import generate_slp_lines, is_slp_pension_account
from api.bookkeeping.supplier_invoice_description import build_supplier_description
from api.bookkeeping.supplier_payment_lines import (
  add_supplier_bank_fee_line,
  build_supplier_payment_clearing_lines,
  resolve_supplier_cash_settlement,
  supplier_ore_rounding_line,
)
from api.bookkeeping.vat_entries import (
  generate_reverse_charge_purchase_lines,
  is_reverse_charge_basis_account,
  resolve_reverse_charge_rate,
  reverse_charge_kind_for_supplier_type,
)
from api.common.js_json import js_number
from api.dimensions import service as dimensions
from api.money import from_double, js_math_round, round_ore_double, to_double
from api.supplier_invoices import service as purchasing
from api.vat import service as vat

log = structlog.get_logger("supplier-invoice-entries")

SI_FX_RATE_MISSING = "SI_FX_RATE_MISSING"
"""Stable code of the "foreign-currency supplier invoice without a rate" refusal (registered in the error registry)."""

DEFAULT_SUPPLIER_PAYMENT_ACCOUNT = "1930"
"""BAS account credited for a supplier payment when the caller names none (1930 Företagskonto, #2550)."""

_RC_SUPPLIER_TYPES = ("eu_business", "non_eu_business", "swedish_business")


class SupplierInvoiceFxRateMissingError(Exception):
  """A booking path was asked to translate a foreign-currency supplier invoice with no usable exchange rate: refuse
  rather than post 1 unit = 1 SEK (which balances, so nothing else would catch it, and understates rutor 20/21/30)."""

  code = SI_FX_RATE_MISSING

  def __init__(self, currency: str) -> None:
    super().__init__(f"Supplier invoice is in {currency} but has no exchange rate on file; refusing to post it as if 1 {currency} = 1 SEK.")
    self.currency = currency
    self.name = "SupplierInvoiceFxRateMissingError"


def _d(value: Any) -> float:
  return 0.0 if value is None else to_double(value)


def _r2(value: float) -> float:
  """`Math.round(x * 100) / 100` in doubles."""
  return js_math_round(value * 100) / 100


def _js_str(value: Any) -> str:
  """`${value}`."""
  return js_number(value) if isinstance(value, float) else str(value)


def to_sek_or_throw(amount: Any, currency: str | None, exchange_rate: Any) -> float:
  """An invoice-currency amount in SEK for a journal line: resolveSekAmount, except that a foreign invoice with no
  positive rate raises SupplierInvoiceFxRateMissingError."""
  if currency and currency != "SEK" and not (exchange_rate is not None and _d(exchange_rate) > 0):
    raise SupplierInvoiceFxRateMissingError(currency)
  return _d(currency_utils.resolve_sek_amount(amount, None, currency, exchange_rate))


def _group_expense_buckets(
  items: Sequence[Mapping[str, Any]],
  resolve_account: Callable[[Mapping[str, Any]], str],
  to_sek: Callable[[Mapping[str, Any]], float],
  default_dimensions: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
  """Item amounts per (booking account, merged dimensions bag), first-seen order."""
  buckets: dict[str, dict[str, Any]] = {}
  for item in items:
    account = resolve_account(item)
    bag = dimensions.merge_dimension_bags(default_dimensions, item.get("dimensions"))
    key = f"{account}\u0000{dimensions.dimensions_bag_key(bag)}"
    bucket = buckets.get(key) or {"account": account, "dimensions": bag, "amount": 0.0}
    bucket["amount"] = bucket["amount"] + to_sek(item)
    buckets[key] = bucket
  return list(buckets.values())


def _items_have_vat(items: Sequence[Mapping[str, Any]], vat_treatment: str | None) -> bool:
  """Under exempt/export no 2641 line may be emitted whatever the stored rates say (#2553)."""
  if not vat.treatment_deducts_input_vat(vat_treatment):
    return False
  for item in items:
    if _d(item.get("vat_amount")) > 0:
      return True
    rate = _d(item["vat_rate"]) if item.get("vat_rate") is not None else 0.25
    if rate > 0 and _d(item.get("line_total")) > 0:
      return True
  return False


def _group_vat_by_rate(
  items: Sequence[Mapping[str, Any]], currency: str | None, exchange_rate: Any, vat_treatment: str | None, use_absolute_values: bool = False
) -> dict[float, float]:
  vat_by_rate: dict[float, float] = {}
  if not vat.treatment_deducts_input_vat(vat_treatment):
    return vat_by_rate
  for item in items:
    rate = _d(item["vat_rate"]) if item.get("vat_rate") is not None else 0.25
    stored_vat = _d(item.get("vat_amount"))
    computed_vat = _r2(_d(item.get("line_total")) * rate) if rate > 0 else 0.0
    source_vat = stored_vat if stored_vat > 0 else computed_vat
    vat_sek = to_sek_or_throw(source_vat, currency, exchange_rate)
    if use_absolute_values:
      vat_sek = abs(vat_sek)
    vat_by_rate[rate] = (vat_by_rate.get(rate) or 0.0) + vat_sek
  return vat_by_rate


def _group_base_by_rate(items: Sequence[Mapping[str, Any]], currency: str | None, exchange_rate: Any, use_absolute_values: bool = False) -> dict[float, float]:
  """line_total in SEK per self-assessed reverse-charge rate (resolveReverseChargeRate), skipping the öresavrundning
  item."""
  base_by_rate: dict[float, float] = {}
  for item in items:
    if purchasing.is_supplier_invoice_rounding_item(item, item.get("line_total"), currency):
      continue
    rate = to_double(resolve_reverse_charge_rate(dict(item)))
    base_sek = to_sek_or_throw(item.get("line_total"), currency, exchange_rate)
    if use_absolute_values:
      base_sek = abs(base_sek)
    base_by_rate[rate] = (base_by_rate.get(rate) or 0.0) + base_sek
  return base_by_rate


def _slp_base_sek(items: Sequence[Mapping[str, Any]], currency: str | None, exchange_rate: Any, use_absolute_values: bool = False) -> float:
  """The SLP base in SEK: items flagged apply_slp on a 741x pension-premium account."""
  base = 0.0
  for item in items:
    if item.get("apply_slp") is not True:
      continue
    if not is_slp_pension_account(item["account_number"]):
      continue
    sek = to_sek_or_throw(item.get("line_total"), currency, exchange_rate)
    if use_absolute_values:
      sek = abs(sek)
    base += sek
  return base


def _group_non_basis_base_by_rate(
  items: Sequence[Mapping[str, Any]], currency: str | None, exchange_rate: Any, use_absolute_values: bool = False
) -> dict[float, float]:
  """As _group_base_by_rate, without items already booked on a 44xx/45xx basis account (they report ruta 20-24)."""
  base_by_rate: dict[float, float] = {}
  for item in items:
    if purchasing.is_supplier_invoice_rounding_item(item, item.get("line_total"), currency):
      continue
    if is_reverse_charge_basis_account(item["account_number"]):
      continue
    rate = to_double(resolve_reverse_charge_rate(dict(item)))
    item_sek = to_sek_or_throw(item.get("line_total"), currency, exchange_rate)
    if use_absolute_values:
      item_sek = abs(item_sek)
    base_by_rate[rate] = (base_by_rate.get(rate) or 0.0) + item_sek
  return base_by_rate


def _decimal_amounts(line: Mapping[str, Any]) -> dict[str, Any]:
  return {**line, "debit_amount": from_double(_d(line["debit_amount"])), "credit_amount": from_double(_d(line["credit_amount"]))}


def build_supplier_invoice_payment_lines(invoice: Mapping[str, Any], options: Mapping[str, Any]) -> dict[str, Any]:
  """buildSupplierInvoicePaymentLines: the verifikat of a supplier payment under faktureringsmetoden, pure
  ({description, creditAccount, lines, oreDiffSek}).

    Debit  2440 [payment amount] / Credit 1930 [payment amount]
    with a kursdifferens: Debit 2440 [booked SEK] / Credit 1930 [SEK paid] / Credit 3960 or Debit 7960 [difference]
    SEK clearing of a matched bank row (`sekClearingDebt`): buildSupplierPaymentClearingLines (3740, 6570).

  options: paymentAmount (SEK), exchangeRateDifference?, supplierName?, paymentAccount?, bankFeeSek?, sekClearingDebt?
  """
  payment_amount = _d(options["paymentAmount"])
  exchange_rate_difference = options.get("exchangeRateDifference")
  bank_fee_sek = options.get("bankFeeSek")
  sek_clearing_debt = options.get("sekClearingDebt")
  if sek_clearing_debt is not None and exchange_rate_difference:
    raise ValueError("buildSupplierInvoicePaymentLines: a SEK clearing has no exchange rate difference")
  credit_account = options.get("paymentAccount") or DEFAULT_SUPPLIER_PAYMENT_ACCOUNT

  desc = build_supplier_description(
    "Utbetalning leverantörsfaktura", invoice["supplier_invoice_number"], options.get("supplierName"), f"(ankomstnr {_js_str(invoice['arrival_number'])})"
  )
  lines: list[dict[str, Any]] = []
  default_dimensions = dimensions.coerce_dimensions_bag(invoice.get("default_dimensions"))
  ore_diff_sek: Any = Decimal(0)

  if sek_clearing_debt is not None:
    clearing = build_supplier_payment_clearing_lines(
      ap_sek=sek_clearing_debt, bank_sek=payment_amount, payment_account=credit_account, bank_fee_sek=bank_fee_sek
    )
    lines.extend(clearing["lines"])
    ore_diff_sek = clearing["oreDiffSek"]
  elif exchange_rate_difference and _d(exchange_rate_difference) != 0:
    difference = _d(exchange_rate_difference)
    original_sek_amount = payment_amount
    actual_sek_paid = payment_amount - difference
    lines.append({"account_number": "2440", "debit_amount": from_double(_r2(original_sek_amount)), "credit_amount": Decimal(0), "line_description": desc})
    lines.append({"account_number": credit_account, "debit_amount": Decimal(0), "credit_amount": from_double(_r2(actual_sek_paid)), "line_description": desc})
    if difference > 0:
      lines.append(
        {"account_number": "3960", "debit_amount": Decimal(0), "credit_amount": from_double(_r2(abs(difference))), "line_description": "Valutakursvinst"}
      )
    else:
      lines.append(
        {"account_number": "7960", "debit_amount": from_double(_r2(abs(difference))), "credit_amount": Decimal(0), "line_description": "Valutakursförlust"}
      )
  else:
    lines.append({"account_number": "2440", "debit_amount": from_double(_r2(payment_amount)), "credit_amount": Decimal(0), "line_description": desc})
    lines.append({"account_number": credit_account, "debit_amount": Decimal(0), "credit_amount": from_double(_r2(payment_amount)), "line_description": desc})
  # The clearing builder above books the fee itself.
  if sek_clearing_debt is None:
    add_supplier_bank_fee_line(lines, credit_account, bank_fee_sek)

  if default_dimensions:
    # A copy per line: a shared bag would let one line's mutation leak into every other line.
    for line in lines:
      line["dimensions"] = dict(default_dimensions)

  return {"description": desc, "creditAccount": credit_account, "lines": lines, "oreDiffSek": ore_diff_sek}


async def create_supplier_invoice_payment_entry(
  session: AsyncSession,
  company_id: Any,
  user_id: Any,
  invoice: Mapping[str, Any],
  payment_amount: Any,
  payment_date: str,
  exchange_rate_difference: Any = None,
  supplier_name: str | None = None,
  payment_account: str | None = None,
  bank_transaction: Mapping[str, Any] | None = None,
  bank_fee_sek: Any = None,
  sek_clearing_debt: Any = None,
) -> dict[str, Any] | None:
  """createSupplierInvoicePaymentEntry: the lines of build_supplier_invoice_payment_lines, booked in the open period
  of the payment date (source_type supplier_invoice_paid). None when no open period covers it."""
  built = build_supplier_invoice_payment_lines(
    invoice,
    {
      "paymentAmount": payment_amount,
      "exchangeRateDifference": exchange_rate_difference,
      "supplierName": supplier_name,
      "paymentAccount": payment_account,
      "bankFeeSek": bank_fee_sek,
      "sekClearingDebt": sek_clearing_debt,
    },
  )
  fiscal_period_id = await engine.find_fiscal_period(session, company_id, payment_date)
  if not fiscal_period_id:
    log.warning("No open fiscal period found for payment date:", paymentDate=payment_date)
    return None

  input_: dict[str, Any] = {
    "fiscal_period_id": fiscal_period_id,
    "entry_date": payment_date,
    "description": built["description"],
    "source_type": "supplier_invoice_paid",
    "source_id": invoice["id"],
  }
  if bank_transaction:
    input_["bank_booking_context"] = [bank_booking_context(dict(bank_transaction), built["creditAccount"])]
  input_["lines"] = built["lines"]
  return await engine.create_journal_entry(session, company_id, user_id, input_)


def build_supplier_invoice_cash_lines(
  invoice: Mapping[str, Any], items: Sequence[Mapping[str, Any]], supplier_type: str, options: Mapping[str, Any] | None = None
) -> dict[str, Any]:
  """buildSupplierInvoiceCashLines: the kontantmetoden payment verifikat, pure ({description, lines, bankSek,
  oreDiffSek}). The single source of the cash entry and its previews.

  Under kontantmetoden the affärshändelse is the payment: with the SEK that settled a foreign invoice the whole entry
  is translated at the implied payment-date rate, a sub-öre residual folded into the largest expense line. Reverse
  charge books the fiktiv-moms and basis pairs per rate; otherwise 2641 per rate; the SLP pair when flagged. The
  payment account carries what left the bank, a sub-krona difference on 3740 (#2852), the bank fee on 6570.
  Raises SupplierInvoiceFxRateMissingError for a foreign invoice with no usable rate.

  options: supplierName?, paymentAccount?, settledBankSek?, bankFeeSek?
  """
  options = options or {}
  settled_bank_sek = options.get("settledBankSek")
  bank_fee_sek = options.get("bankFeeSek")
  credit_account = options.get("paymentAccount") or DEFAULT_SUPPLIER_PAYMENT_ACCOUNT
  invoice_currency = invoice.get("currency")

  is_foreign = invoice_currency != "SEK"
  use_settlement_rate = settled_bank_sek is not None and _d(settled_bank_sek) > 0 and is_foreign and _d(invoice["total"]) > 0
  effective_rate = _d(settled_bank_sek) / _d(invoice["total"]) if use_settlement_rate else invoice.get("exchange_rate")

  desc = build_supplier_description("Kontantbetalning leverantörsfaktura", invoice["supplier_invoice_number"], options.get("supplierName"))
  lines: list[dict[str, Any]] = []
  default_dimensions = dimensions.coerce_dimensions_bag(invoice.get("default_dimensions"))
  expense_lines: list[dict[str, Any]] = []

  expense_buckets = _group_expense_buckets(
    items, lambda item: item["account_number"], lambda item: to_sek_or_throw(item.get("line_total"), invoice_currency, effective_rate), default_dimensions
  )
  for bucket in expense_buckets:
    line: dict[str, Any] = {
      "account_number": bucket["account"],
      **debit_natural(bucket["amount"]),
      "line_description": desc,
      "dimensions": bucket["dimensions"],
    }
    lines.append(line)
    expense_lines.append(line)

  is_reverse_charge = supplier_type in _RC_SUPPLIER_TYPES and invoice.get("reverse_charge")

  if is_reverse_charge:
    base_by_rate = _group_base_by_rate(items, invoice_currency, effective_rate)
    non_basis_base_by_rate = _group_non_basis_base_by_rate(items, invoice_currency, effective_rate)
    for rate, base_amount in base_by_rate.items():
      if rate > 0 and base_amount > 0:
        rc_lines = generate_reverse_charge_purchase_lines(
          base=base_amount,
          rate=rate,
          kind=reverse_charge_kind_for_supplier_type(supplier_type),  # type: ignore[arg-type]
          basis_base=non_basis_base_by_rate.get(rate) or 0.0,
        )
        lines.extend({**_decimal_amounts(rc), "dimensions": default_dimensions} for rc in rc_lines)
  elif _items_have_vat(items, invoice.get("vat_treatment")):
    vat_by_rate = _group_vat_by_rate(items, invoice_currency, effective_rate, invoice.get("vat_treatment"))
    for rate, amount in vat_by_rate.items():
      if amount > 0:
        lines.append(
          {
            "account_number": "2641",
            "debit_amount": from_double(_r2(amount)),
            "credit_amount": Decimal(0),
            "line_description": f"Ingående moms {js_number(js_math_round(rate * 100))}% {desc}",
            "dimensions": default_dimensions,
          }
        )

  # SLP: the self-balancing 7533 D / 2514 K pair at the effective rate; the payment-account credit is untouched.
  slp_base = _slp_base_sek(items, invoice_currency, effective_rate)
  if slp_base > 0:
    lines.extend({**_decimal_amounts(slp), "dimensions": default_dimensions} for slp in generate_slp_lines(slp_base))

  # Öresavrundning of a foreign invoice at the payment-date rate: fold the per-line rounding residual (at most a
  # krona) into the largest expense line so the payment-account credit is the SEK that left the bank.
  if use_settlement_rate and expense_lines:
    debit_sum = credit_sum = 0.0
    for line in lines:
      debit_sum += _d(line["debit_amount"])
      credit_sum += _d(line["credit_amount"])
    provisional_credit = round_ore_double(debit_sum - credit_sum)
    residual = round_ore_double(_d(settled_bank_sek) - provisional_credit)
    if residual != 0 and abs(residual) <= 1:
      target = expense_lines[0]
      for candidate in expense_lines[1:]:
        if _d(candidate["debit_amount"]) >= _d(target["debit_amount"]):
          target = candidate
      target["debit_amount"] = from_double(round_ore_double(_d(target["debit_amount"]) + residual))

  total_debits = total_credits = 0.0
  for line in lines:
    total_debits += _d(line["debit_amount"])
    total_credits += _d(line["credit_amount"])

  settlement = resolve_supplier_cash_settlement(invoice=invoice, owed_sek=total_debits - total_credits, known_bank_sek=None if is_foreign else settled_bank_sek)
  lines.append(
    {
      "account_number": credit_account,
      **credit_natural(settlement["bankSek"] if settlement["oreDiffSek"] != 0 else from_double(total_debits - total_credits)),
      "line_description": desc,
      "dimensions": default_dimensions,
    }
  )
  if settlement["oreDiffSek"] != 0:
    lines.append({**supplier_ore_rounding_line(settlement["oreDiffSek"]), "dimensions": default_dimensions})
  # The fee is part of this invoice's payment: it carries the same bag.
  add_supplier_bank_fee_line(lines, credit_account, bank_fee_sek, default_dimensions)

  return {"description": desc, "lines": lines, "bankSek": settlement["bankSek"], "oreDiffSek": settlement["oreDiffSek"]}


async def create_supplier_invoice_cash_entry(
  session: AsyncSession,
  company_id: Any,
  user_id: Any,
  invoice: Mapping[str, Any],
  items: Sequence[Mapping[str, Any]],
  payment_date: str,
  supplier_type: str,
  supplier_name: str | None = None,
  payment_account: str | None = None,
  settled_bank_sek: Any = None,
  bank_transaction: Mapping[str, Any] | None = None,
  bank_fee_sek: Any = None,
) -> dict[str, Any] | None:
  """createSupplierInvoiceCashEntry: the kontantmetoden payment verifikat (source_type supplier_invoice_cash_payment),
  lines from build_supplier_invoice_cash_lines. None when no open period covers the payment date."""
  fiscal_period_id = await engine.find_fiscal_period(session, company_id, payment_date)
  if not fiscal_period_id:
    log.warning("No open fiscal period found for payment date:", paymentDate=payment_date)
    return None

  built = build_supplier_invoice_cash_lines(
    invoice,
    items,
    supplier_type,
    {"supplierName": supplier_name, "paymentAccount": payment_account, "settledBankSek": settled_bank_sek, "bankFeeSek": bank_fee_sek},
  )
  input_: dict[str, Any] = {
    "fiscal_period_id": fiscal_period_id,
    "entry_date": payment_date,
    "description": built["description"],
    "source_type": "supplier_invoice_cash_payment",
    "source_id": invoice["id"],
  }
  if bank_transaction:
    input_["bank_booking_context"] = [bank_booking_context(dict(bank_transaction), payment_account or DEFAULT_SUPPLIER_PAYMENT_ACCOUNT)]
  input_["lines"] = built["lines"]
  return await engine.create_journal_entry(session, company_id, user_id, input_)
