"""Förhöjt skatteavdrag, SFL 11 kap. 22 § (lib/salary/extra-tax.ts, salary.api.11).

Typed stub: only what lib/api/schemas.ts reads at the f55bc8614 pin, ported early by platform.delta.03
(stubs/platform.csv).
"""

import math
from dataclasses import dataclass
from typing import Any

from api.money import round_ore_double

EXTRA_TAX_ONE_FORM = "Extra skatteavdrag anges antingen i kronor eller i procent, inte båda. Töm det ena fältet"
EXTRA_TAX_AMOUNT_RANGE = "Extra skatteavdrag i kronor anges i hela kronor, från 1 till 1 000 000"
EXTRA_TAX_PERCENTAGE_RANGE = "Extra skatteavdrag i procent måste vara över 0 och högst 100, med högst två decimaler"
EXTRA_TAX_AMOUNT_MAX = 1_000_000


@dataclass(frozen=True, slots=True)
class ExtraTaxIssue:
  field: str
  message: str


def is_storable_extra_tax_percentage(value: float) -> bool:
  """Above 0, at most 100, with at most two decimals (roundOre(value) === value)."""
  return math.isfinite(value) and value > 0 and value <= 100 and round_ore_double(value) == value


def validate_extra_tax(fields: Any) -> list[ExtraTaxIssue]:
  """Kronor or percentage, never both (null and absent are both unset)."""
  amount = getattr(fields, "extra_tax_amount", None)
  percentage = getattr(fields, "extra_tax_percentage", None)
  if amount is not None and percentage is not None:
    return [ExtraTaxIssue("extra_tax_percentage", EXTRA_TAX_ONE_FORM)]
  return []
