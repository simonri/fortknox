"""Förhöjt skatteavdrag, SFL 11 kap. 22 § (lib/salary/extra-tax.ts, salary.api.11).

Ported early: what lib/api/schemas.ts reads (platform.delta.03, stubs/platform.csv) and what the employee update rules
and commands read (salary.delta.01). computeExtraTax comes with salary.api.11.
"""

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from api.common.js_error import database_error_fields, prop
from api.money import round_ore_double

EXTRA_TAX_FIELDS = ("extra_tax_amount", "extra_tax_percentage")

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


def _field(fields: Any, key: str) -> Any:
  """A row dict's key, or a request model's attribute (the request schemas validate themselves)."""
  return fields.get(key) if isinstance(fields, Mapping) else getattr(fields, key, None)


def validate_extra_tax(fields: Any) -> list[ExtraTaxIssue]:
  """Kronor or percentage, never both (null and absent are both unset)."""
  amount = _field(fields, "extra_tax_amount")
  percentage = _field(fields, "extra_tax_percentage")
  if amount is not None and percentage is not None:
    return [ExtraTaxIssue("extra_tax_percentage", EXTRA_TAX_ONE_FORM)]
  return []


def touches_extra_tax(patch: Mapping[str, Any]) -> bool:
  """True when a sparse patch names either key (an explicit null counts)."""
  return any(key in patch for key in EXTRA_TAX_FIELDS)


EXTRA_TAX_CHECK_CONSTRAINT = "employees_extra_tax_one_form_check"


def extra_tax_issue_from_db_error(error: Any) -> ExtraTaxIssue | None:
  """The issue behind a rejection by employees_extra_tax_one_form_check, or None for any other error: the merged-state
  check passed against a snapshot another request changed in between (one set kronor, the other a percentage)."""
  if error is None:
    return None
  fields = database_error_fields(error)
  code = fields["code"] if fields is not None else prop(error, "code")
  message = fields["message"] if fields is not None else prop(error, "message")
  if code != "23514" or not isinstance(message, str) or f'"{EXTRA_TAX_CHECK_CONSTRAINT}"' not in message:
    return None
  return ExtraTaxIssue("extra_tax_percentage", EXTRA_TAX_ONE_FORM)
