"""The lines a supplier invoice's registration verifikat books, as pure data (port of
lib/bookkeeping/supplier-invoice-registration-lines.ts, ported early by bookkeeping.delta.22 for
supplier_invoice_entries).

create_supplier_invoice_registration_entry posts exactly supplier_invoice_registration_lines; the kontantmetoden and
utlägg builders use the same grouping helpers, so all three book ingående moms by one rule. The company's momskoder (the
only thing a reverse charge reads from the database) come in as an argument.

The arithmetic is the TS's, in doubles; line amounts leave as Decimal. Invoices and items are the rows as dicts, and a
line whose TS `dimensions` was undefined carries `dimensions: None`.
"""

from collections.abc import Callable, Mapping, Sequence
from typing import Any, TypedDict

from api.accounts import service as currency_utils
from api.bookkeeping.accruals_accounts import resolve_booking_account
from api.bookkeeping.gross_split import net_vat
from api.bookkeeping.line_side import credit_natural, debit_natural
from api.bookkeeping.slp_lines import generate_slp_lines, is_slp_pension_account
from api.bookkeeping.vat_entries import (
  generate_reverse_charge_purchase_lines,
  resolve_reverse_charge_rate,
  reverse_charge_on_account,
  supplier_invoice_reverse_charge_kind,
)
from api.bookkeeping.voucher_line_vat_code import ReverseChargeAccountConflict, reverse_charge_account_conflict
from api.common.js_json import js_number
from api.dimensions import service as dimensions
from api.money import from_double, js_math_round, round_ore_double, to_double
from api.supplier_invoices import service as purchasing
from api.vat import service as vat

SI_FX_RATE_MISSING = "SI_FX_RATE_MISSING"
"""Stable code of the "foreign-currency supplier invoice without a rate" refusal (registered in the error registry)."""

_RC_SUPPLIER_TYPES = ("eu_business", "non_eu_business", "swedish_business")

type ChartVatTreatments = Mapping[str, dict[str, Any]]
"""vat-entries.ts ChartVatTreatments: {default_vat_treatment, default_vat_rate} by account number."""


class SupplierInvoiceFxRateMissingError(Exception):
  """A booking path was asked to translate a foreign-currency supplier invoice with no usable exchange rate: refuse
  rather than post 1 unit = 1 SEK (which balances, so nothing else would catch it, and understates rutor 20/21/30)."""

  code = SI_FX_RATE_MISSING

  def __init__(self, currency: str) -> None:
    super().__init__(f"Supplier invoice is in {currency} but has no exchange rate on file; refusing to post it as if 1 {currency} = 1 SEK.")
    self.currency = currency
    self.name = "SupplierInvoiceFxRateMissingError"


class ExpenseBucket(TypedDict):
  account: str
  dimensions: dict[str, str] | None
  amount: float


class ReverseChargeGroup(TypedDict):
  base: float
  basisBase: float


class ReverseChargeLineConflict(TypedDict):
  index: int
  account: str
  conflict: ReverseChargeAccountConflict


def _d(value: Any) -> float:
  return 0.0 if value is None else to_double(value)


def _row_rate(item: Mapping[str, Any]) -> float:
  """`item.vat_rate ?? 0.25`."""
  return to_double(item["vat_rate"]) if item.get("vat_rate") is not None else 0.25


def to_sek_or_throw(amount: Any, currency: str | None, exchange_rate: Any) -> float:
  """toSekOrThrow: an invoice-currency amount in SEK for a journal line: resolveSekAmount, except that a foreign invoice
  with no positive rate raises SupplierInvoiceFxRateMissingError."""
  if currency and currency != "SEK" and not (exchange_rate is not None and _d(exchange_rate) > 0):
    raise SupplierInvoiceFxRateMissingError(currency)
  return _d(currency_utils.resolve_sek_amount(amount, None, currency, exchange_rate))


def group_expense_buckets(
  items: Sequence[Mapping[str, Any]],
  resolve_account: Callable[[Mapping[str, Any]], str],
  to_sek: Callable[[Mapping[str, Any]], float],
  default_dimensions: dict[str, str] | None = None,
) -> list[ExpenseBucket]:
  """groupExpenseBuckets: item amounts per (booking account, merged dimensions bag), in first-seen order, so two items on
  one account with different tags stay on separate journal lines."""
  buckets: dict[str, ExpenseBucket] = {}
  for item in items:
    account = resolve_account(item)
    bag = dimensions.merge_dimension_bags(default_dimensions, item.get("dimensions"))
    bucket = buckets.setdefault(f"{account}\u0000{dimensions.dimensions_bag_key(bag)}", {"account": account, "dimensions": bag, "amount": 0.0})
    bucket["amount"] += to_sek(item)
  return list(buckets.values())


def _row_input_vat(item: Mapping[str, Any]) -> float:
  """rowInputVat: the ingående moms one row carries, with the row's sign: its stored vat_amount, or line_total x rate
  when nothing is stored (legacy import paths leave vat_amount at the column default of 0)."""
  stored_vat = _d(item.get("vat_amount"))
  if stored_vat != 0:
    return stored_vat
  return net_vat(_d(item.get("line_total")), _row_rate(item))


def rate_for_stored_row_vat(line_total: float, rate: float, vat_amount: float) -> float:
  """rateForStoredRowVat: the rate to store on a row whose moms the create path settled on, so the row's moms reads back:
  a row whose moms is truly 0 is stored at rate 0, since a stored 0 reads as "nothing stored" (#3571)."""
  return 0 if vat_amount == 0 and net_vat(line_total, rate) != 0 else rate


def items_have_vat(items: Sequence[Mapping[str, Any]], vat_treatment: str | None) -> bool:
  """itemsHaveVat: whether any item carries ingående moms, whatever its sign. Under exempt/export no 2641 line may be
  emitted whatever the stored rates say (#2553)."""
  if not vat.treatment_deducts_input_vat(vat_treatment):
    return False
  return any(_row_input_vat(item) != 0 for item in items)


def group_vat_by_rate(items: Sequence[Mapping[str, Any]], to_amount: Callable[[float], float], vat_treatment: str | None) -> dict[float, float]:
  """groupVatByRate: the rows' ingående moms by momssats, each row's converted by `to_amount` and counted with its sign, so
  a rabatt row lowers its rate's moms the way it lowers the invoice's."""
  vat_by_rate: dict[float, float] = {}
  if not vat.treatment_deducts_input_vat(vat_treatment):
    return vat_by_rate
  for item in items:
    rate = _row_rate(item)
    vat_by_rate[rate] = vat_by_rate.get(rate, 0.0) + to_amount(_row_input_vat(item))
  return vat_by_rate


def input_vat_lines(vat_by_rate: Mapping[float, float], description: str, line_dimensions: dict[str, str] | None) -> list[dict[str, Any]]:
  """inputVatLines: one 2641 line per rate, on the side its net gives it: a rate whose rabatter outweigh its rows credits
  2641 (ML 2023:200 17 kap 22-23 §§), one that nets to zero books nothing."""
  lines: list[dict[str, Any]] = []
  for rate, amount in vat_by_rate.items():
    rounded = round_ore_double(amount)
    if rounded == 0:
      continue
    lines.append(
      {
        "account_number": "2641",
        **debit_natural(rounded),
        "line_description": f"Ingående moms {js_number(js_math_round(rate * 100))}% {description}",
        "dimensions": line_dimensions,
      }
    )
  return lines


def group_reverse_charge_by_rate(
  items: Sequence[Mapping[str, Any]],
  chart: ChartVatTreatments,
  booked_account: Callable[[Mapping[str, Any]], str],
  currency: str | None,
  exchange_rate: Any,
) -> dict[float, ReverseChargeGroup]:
  """groupReverseChargeByRate: per self-assessed rate, the base in SEK and the part of it that needs the basis pair.

  Each item is assessed on the account its net is booked on (reverse_charge_on_account, crm#1096): on an account that
  reports ruta 20-24 itself at that account's momssats without a basis pair, any other at its self-assessed rate
  (resolve_reverse_charge_rate, never the 0 % the supplier charged) with the pair. The öresavrundning item is skipped."""
  by_rate: dict[float, ReverseChargeGroup] = {}
  for item in items:
    if purchasing.is_supplier_invoice_rounding_item(item, item.get("line_total"), currency):
      continue
    assessed = reverse_charge_on_account(booked_account(item), to_double(resolve_reverse_charge_rate(dict(item))), chart)
    base_sek = to_sek_or_throw(item.get("line_total"), currency, exchange_rate)
    group = by_rate.setdefault(to_double(assessed["rate"]), {"base": 0.0, "basisBase": 0.0})
    group["base"] += base_sek
    if assessed["basisPair"]:
      group["basisBase"] += base_sek
  return by_rate


def reverse_charge_lines(
  by_rate: Mapping[float, ReverseChargeGroup], supplier_type: str | None, invoice_kind: str | None, line_dimensions: dict[str, str] | None
) -> list[dict[str, Any]]:
  """The loop every builder runs over group_reverse_charge_by_rate: the fiktiv moms (2645|2647 D / 26x4 K) and the basis
  pair (44xx|45xx D / 4598 K) per rate, so rutor 20-24 match rutor 30-32 (FK004)."""
  lines: list[dict[str, Any]] = []
  kind = supplier_invoice_reverse_charge_kind(supplier_type, invoice_kind)  # type: ignore[arg-type]
  for rate, group in by_rate.items():
    if rate > 0 and group["base"] > 0:
      generated = generate_reverse_charge_purchase_lines(base=group["base"], rate=rate, kind=kind, basis_base=group["basisBase"])
      lines.extend({**decimal_amounts(line), "dimensions": line_dimensions} for line in generated)
  return lines


def supplier_invoice_reverse_charge_account_conflict(items: Sequence[Mapping[str, Any]], chart: ChartVatTreatments) -> ReverseChargeLineConflict | None:
  """supplierInvoiceReverseChargeAccountConflict: the first line of a reverse-charge supplier invoice whose cost account
  cannot take the reverse charge (reverse_charge_account_conflict), or None: the basis pair beside such a line would
  declare the purchase a second time. Read on the account the line's cost is for: a reverse-charge invoice takes no
  periodisering. Asked by every door that stores a line, never by the builders.

  No box is compared (no stated kind): the invoice's box is read off the supplier, and an account with its own ruta 20-24
  keeps deciding it (reverse_charge_on_account)."""
  for index, item in enumerate(items):
    account = item["account_number"]
    conflict = reverse_charge_account_conflict(account, chart.get(account))
    if conflict is not None:
      return {"index": index, "account": account, "conflict": conflict}
  return None


def slp_base_sek(items: Sequence[Mapping[str, Any]], currency: str | None, exchange_rate: Any) -> float:
  """slpBaseSek: the SLP base in SEK: items flagged apply_slp on a 741x pension-premium account."""
  base = 0.0
  for item in items:
    if item.get("apply_slp") is True and is_slp_pension_account(item["account_number"]):
      base += to_sek_or_throw(item.get("line_total"), currency, exchange_rate)
  return base


def slp_pair_lines(base: float, line_dimensions: dict[str, str] | None) -> list[dict[str, Any]]:
  """The self-balancing 7533 D / 2514 K pair of a positive SLP base, else nothing."""
  if not base > 0:
    return []
  return [{**decimal_amounts(line), "dimensions": line_dimensions} for line in generate_slp_lines(base)]


def is_supplier_invoice_reverse_charge(header: Mapping[str, Any], supplier_type: str | None) -> bool:
  """isSupplierInvoiceReverseCharge: the flag, and a supplier type the reverse-charge sets exist for. The only case a
  builder needs the company's momskoder."""
  return supplier_type in _RC_SUPPLIER_TYPES and header.get("reverse_charge") is True


def supplier_invoice_row_lines(
  header: Mapping[str, Any],
  items: Sequence[Mapping[str, Any]],
  supplier_type: str | None,
  desc: str,
  chart: ChartVatTreatments | None,
  *,
  defer_accruals: bool = True,
) -> list[dict[str, Any]]:
  """supplierInvoiceRowLines: every line the registration books for the invoice's rows, all but the skuld on 2440: cost
  per (account, dimensions), ingående moms per rate or the reverse-charge sets, and the SLP pair, each on the side the
  row's sign gives it. The kreditfaktura books these same lines on the other side. `chart` is read only for a
  reverse-charge invoice, which cannot be built without it.

  `defer_accruals` books a periodiserad row's net on its 17xx/29xx interim account (moms is never deferred). Only a caller
  that also creates the accrual schedule may leave it on; the kontantmetoden year-end carry passes False."""

  def booking_account(item: Mapping[str, Any]) -> str:
    return resolve_booking_account("expense", item, item["account_number"]) if defer_accruals else item["account_number"]

  currency, exchange_rate = header.get("currency"), header.get("exchange_rate")
  default_dimensions = dimensions.coerce_dimensions_bag(header.get("default_dimensions"))
  lines: list[dict[str, Any]] = [
    {"account_number": bucket["account"], **debit_natural(bucket["amount"]), "line_description": desc, "dimensions": bucket["dimensions"]}
    for bucket in group_expense_buckets(
      items, booking_account, lambda item: to_sek_or_throw(item.get("line_total"), currency, exchange_rate), default_dimensions
    )
  ]

  if is_supplier_invoice_reverse_charge(header, supplier_type):
    if chart is None:
      raise ValueError("supplierInvoiceRowLines: a reverse-charge invoice needs the company momskoder (fetchChartVatTreatments)")
    by_rate = group_reverse_charge_by_rate(items, chart, booking_account, currency, exchange_rate)
    lines.extend(reverse_charge_lines(by_rate, supplier_type, header.get("reverse_charge_kind"), default_dimensions))
  elif items_have_vat(items, header.get("vat_treatment")):
    vat_by_rate = group_vat_by_rate(items, lambda amount: to_sek_or_throw(amount, currency, exchange_rate), header.get("vat_treatment"))
    lines.extend(input_vat_lines(vat_by_rate, desc, default_dimensions))

  lines.extend(slp_pair_lines(slp_base_sek(items, currency, exchange_rate), default_dimensions))
  return lines


def supplier_invoice_registration_lines(
  header: Mapping[str, Any],
  items: Sequence[Mapping[str, Any]],
  supplier_type: str | None,
  desc: str,
  chart: ChartVatTreatments | None,
  *,
  defer_accruals: bool = True,
) -> list[dict[str, Any]]:
  """supplierInvoiceRegistrationLines: the whole registration verifikat: the row lines and the skuld on 2440 by their
  balance. An invoice whose rows net below zero books 2440 on the debit side."""
  lines = supplier_invoice_row_lines(header, items, supplier_type, desc, chart, defer_accruals=defer_accruals)
  total_debits, total_credits = side_sums(lines)
  currency = header.get("currency")
  lines.append(
    {
      "account_number": "2440",
      **credit_natural(total_debits - total_credits),
      "line_description": desc,
      "dimensions": dimensions.coerce_dimensions_bag(header.get("default_dimensions")),
      **currency_utils.build_currency_metadata(currency, header.get("total") if currency != "SEK" else None, header.get("exchange_rate")),
    }
  )
  return lines


def decimal_amounts(line: Mapping[str, Any]) -> dict[str, Any]:
  return {**line, "debit_amount": from_double(_d(line["debit_amount"])), "credit_amount": from_double(_d(line["credit_amount"]))}


def side_sums(lines: Sequence[Mapping[str, Any]]) -> tuple[float, float]:
  """`lines.reduce((sum, l) => sum + l.debit_amount, 0)` and the same for the credits, in doubles."""
  debit_sum = credit_sum = 0.0
  for line in lines:
    debit_sum += _d(line["debit_amount"])
    credit_sum += _d(line["credit_amount"])
  return debit_sum, credit_sum
