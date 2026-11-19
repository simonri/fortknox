"""Engångsskatt on a one-off payslip line (port of src/lib/salary/one-off-tax.ts, ported early by salary.api.01)."""

import math
from typing import Any

from api.money import js_math_round

ONE_OFF_TAX_ITEM_TYPES = ("bonus", "commission", "other", "correction", "semesterersattning")

ONE_OFF_TAX_VALIDATION_MESSAGE = (
  "Engångsskatt kräver ett positivt skattepliktigt lönetillägg (bonus, provision, övrigt, korrigering eller semesterersättning) "
  + "och en procentsats mellan 0 och 100"
)


def validate_one_off_tax_line(line: dict[str, Any]) -> str | None:
  """None when the line may carry its one_off_tax_percent (or carries none), else the Swedish message."""
  rate = line.get("one_off_tax_percent")
  if rate is None:
    return None
  if not math.isfinite(rate) or rate < 0 or rate > 100:
    return ONE_OFF_TAX_VALIDATION_MESSAGE
  amount = line.get("amount")
  if not (isinstance(amount, int | float) and amount > 0):
    return ONE_OFF_TAX_VALIDATION_MESSAGE
  if line.get("item_type") not in ONE_OFF_TAX_ITEM_TYPES:
    return ONE_OFF_TAX_VALIDATION_MESSAGE
  if not line.get("is_taxable") or line.get("is_gross_deduction") or line.get("is_net_deduction"):
    return ONE_OFF_TAX_VALIDATION_MESSAGE
  return None


def group_one_off_bases_by_rate(lines: list[dict[str, Any]]) -> dict[float, float]:
  """The one-off basis per rate, summed in whole öre (lines carry `amount` and `oneOffTaxPercent`)."""
  by_rate: dict[float, int] = {}
  for line in lines:
    rate = line.get("oneOffTaxPercent")
    if rate is None:
      continue
    by_rate[rate] = by_rate.get(rate, 0) + int(js_math_round(line["amount"] * 100))
  return {rate: ore / 100 for rate, ore in by_rate.items()}


def one_off_tax_for_group(basis: float, percent: float, rounding: str) -> int:
  """Whole-krona engångsskatt of one rate group: truncated (Skatteverket) or nearest."""
  basis_ore = int(js_math_round(basis * 100))
  percent_hundredths = int(js_math_round(percent * 100))
  exact = (basis_ore * percent_hundredths) / 1_000_000
  kronor = int(js_math_round(exact)) if rounding == "nearest" else math.trunc(exact)
  return 0 if kronor == 0 else kronor
