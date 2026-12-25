"""The zero-VAT 3740 öresavrundning item of a supplier invoice: port of src/lib/bookkeeping/supplier-invoice-rounding-item.ts
(purchasing.api.06)."""

import math
from collections.abc import Mapping
from decimal import Decimal
from typing import Any, TypedDict

from api.money import ORE_ROUNDING_ACCOUNT, round_ore, to_double


class SupplierInvoiceRoundingItem(TypedDict):
  description: str
  account_number: str
  amount: Decimal
  vat_rate: int


def _strict_number(value: Any) -> float | None:
  """A numeric value as a double; None for anything `=== 0` could never be true of (null, strings, booleans)."""
  if value is None or isinstance(value, bool | str):
    return None
  return to_double(value)


def _abs_operand(value: Any) -> float:
  """Math.abs's operand: null is 0, anything not numeric is NaN."""
  if value is None:
    return 0.0
  if isinstance(value, bool | str):
    return math.nan
  return to_double(value)


def is_supplier_invoice_rounding_item(item: Mapping[str, Any], amount: Any, currency: str | None) -> bool:
  """Scope the VAT-base exclusion to the adjustment the SEK editor creates. Nearest-krona rounding can change a total
  by at most half a krona: this identifies supported adjustment rows, not a general tax tolerance."""
  return (
    currency == "SEK" and item.get("account_number") == ORE_ROUNDING_ACCOUNT and _strict_number(item.get("vat_rate")) == 0 and abs(_abs_operand(amount)) <= 0.5
  )


def supplier_invoice_rounding_item(delta: Any, currency: str | None) -> SupplierInvoiceRoundingItem | None:
  """The zero-VAT 3740 item that carries a supplier invoice's rounding so the booked debt matches the billed total
  (crm#110). `delta` is the billed total minus the lines incl. moms: positive when the supplier rounded up (a debit on
  3740), negative when down. None when there is no öre to carry or the item would fall outside
  is_supplier_invoice_rounding_item (SEK, at most half a krona)."""
  amount = round_ore(delta)
  if amount == 0:
    return None
  item: SupplierInvoiceRoundingItem = {"description": "Öresavrundning", "account_number": ORE_ROUNDING_ACCOUNT, "amount": amount, "vat_rate": 0}
  return item if is_supplier_invoice_rounding_item(item, amount, currency) else None
