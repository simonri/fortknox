"""Engångsskatt on a one-off payslip line (port of src/lib/salary/one-off-tax.ts, ported early by salary.api.01)."""

import math
from decimal import Decimal
from typing import Any

from api.money import from_double, js_math_round, to_double

ONE_OFF_TAX_ITEM_TYPES = ("bonus", "commission", "other", "correction", "semesterersattning")

ONE_OFF_TAX_VALIDATION_MESSAGE = (
  "Engångsskatt kräver ett positivt skattepliktigt lönetillägg (bonus, provision, övrigt, korrigering eller semesterersättning) "
  + "och en procentsats mellan 0 och 100"
)


def _is_number(value: Any) -> bool:
  return isinstance(value, int | float | Decimal) and not isinstance(value, bool)


def validate_one_off_tax_line(line: dict[str, Any]) -> str | None:
  """None when the line may carry its one_off_tax_percent (or carries none), else the Swedish message."""
  rate = line.get("one_off_tax_percent")
  if rate is None:
    return None
  if not _is_number(rate) or not math.isfinite(rate) or rate < 0 or rate > 100:
    return ONE_OFF_TAX_VALIDATION_MESSAGE
  # A parsed body carries the amount as a Decimal (ZMoney), a row read back as a float: both compare as `> 0` did.
  amount = line.get("amount")
  if not (_is_number(amount) and amount > 0):
    return ONE_OFF_TAX_VALIDATION_MESSAGE
  if line.get("item_type") not in ONE_OFF_TAX_ITEM_TYPES:
    return ONE_OFF_TAX_VALIDATION_MESSAGE
  if not line.get("is_taxable") or line.get("is_gross_deduction") or line.get("is_net_deduction"):
    return ONE_OFF_TAX_VALIDATION_MESSAGE
  return None


def group_one_off_bases_by_rate(lines: list[dict[str, Any]]) -> dict[Any, Decimal]:
  """The one-off basis per rate (insertion order kept, as the TS Map), summed in whole öre from the amounts' doubles
  (lines carry `amount` and `oneOffTaxPercent`)."""
  by_rate: dict[Any, float] = {}
  for line in lines:
    rate = line.get("oneOffTaxPercent")
    if rate is None:
      continue
    by_rate[rate] = by_rate.get(rate, 0.0) + js_math_round(to_double(line["amount"]) * 100)
  return {rate: from_double(ore / 100) for rate, ore in by_rate.items()}


def one_off_tax_for_group(basis: Any, percent: Any, rounding: str) -> int:
  """Whole-krona engångsskatt of one rate group: truncated (Skatteverket) or nearest."""
  basis_ore = js_math_round(to_double(basis) * 100)
  percent_hundredths = js_math_round(to_double(percent) * 100)
  exact = (basis_ore * percent_hundredths) / 1_000_000
  kronor = js_math_round(exact) if rounding == "nearest" else float(math.trunc(exact))
  return 0 if kronor == 0 else int(kronor)
