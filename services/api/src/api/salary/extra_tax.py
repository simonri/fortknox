"""Förhöjt skatteavdrag: extra preliminary tax the employee asked for, SFL 11 kap. 22 § (port of
src/lib/salary/extra-tax.ts). The payer "ska" make the higher deduction from the main income (huvudinkomsten), no later
than from the first payment two weeks after the request; no decision from Skatteverket is needed.

Two forms on the employee row, at most one set (employees_extra_tax_one_form_check): extra_tax_amount, whole kronor on
top of the statutory tax every run, or extra_tax_percentage, a requested total: the higher of the statutory tax and this
share of the taxable income. The engine adds the extra in the table and jämkning branches only and caps it at the cash
pay left, so it never comes out of tax-free reimbursements.

The employee form's extraTaxPatch is web only (apps/web/src/lib/salary/extra-tax.ts).
"""

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from api.common.format import intl_decimal
from api.common.js_error import database_error_fields, prop
from api.common.js_json import js_number
from api.money import js_math_round, round_ore_double, to_double, truncate_to_whole_kronor, whole_krona_percentage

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
  if code != "23514":
    return None
  named = prop(error, "constraint") == EXTRA_TAX_CHECK_CONSTRAINT or (isinstance(message, str) and f'"{EXTRA_TAX_CHECK_CONSTRAINT}"' in message)
  return ExtraTaxIssue("extra_tax_percentage", EXTRA_TAX_ONE_FORM) if named else None


# Which statutory branch the engine's Step 6 ran.
type StatutoryTaxBranch = Literal["f_skatt", "not_verified", "sidoinkomst", "jamkning", "table", "fallback"]

EXTRA_TAX_STEP_LABEL = "Extra skatteavdrag (begärt)"

_NOT_APPLIED_REASON = {
  "f_skatt": "F-skatt, inget skatteavdrag görs",
  "not_verified": "skattsedeln är inte verifierad, 30 % dras",
  "sidoinkomst": "sidoinkomst, förhöjt avdrag görs bara från huvudinkomsten",
  "fallback": "ingen skattetabell, 30 % dras",
}


@dataclass(frozen=True, slots=True)
class ExtraTaxResult:
  extra: float
  # The breakdown row; None when the employee asked for nothing.
  step: dict[str, Any] | None


def _kr(amount: float) -> str:
  return f"{intl_decimal(js_math_round(amount))} kr"


def compute_extra_tax(
  *,
  amount: float | None,
  percentage: float | None,
  branch: StatutoryTaxBranch,
  taxable_income: float,
  gross_salary: float,
  net_deductions: float,
  statutory_tax: float,
) -> ExtraTaxResult:
  """The extra on top of the statutory tax, in whole kronor, in the table and jämkning branches only: the requested
  kronor, or what lifts the tax to the requested percentage of the taxable income (öre dropped, SFF 22 kap. 1 §). Capped
  at the cash pay left after the statutory tax and the net deductions."""
  if amount is None and percentage is None:
    return ExtraTaxResult(0, None)
  request: dict[str, Any] = {"requested_amount": amount} if amount is not None else {"requested_percentage": percentage}

  if branch not in ("table", "jamkning"):
    step = {"label": EXTRA_TAX_STEP_LABEL, "formula": f"tillämpas inte: {_NOT_APPLIED_REASON[branch]}", "input": request, "output": 0}
    return ExtraTaxResult(0, step)

  if amount is not None:
    requested = amount
    formula = f"begärt belopp {_kr(amount)} per lön"
  else:
    assert percentage is not None
    target = to_double(whole_krona_percentage(taxable_income, percentage))
    requested = max(0, target - statutory_tax)
    request["target_tax"] = target
    share = f"{js_number(percentage)} % av skattegrundande inkomst ({_kr(target)})"
    formula = f"{share} − skatteavdrag ({_kr(statutory_tax)})" if requested > 0 else f"{share} är inte mer än skatteavdraget ({_kr(statutory_tax)})"

  cap = max(0, to_double(truncate_to_whole_kronor(round_ore_double(gross_salary - net_deductions))) - statutory_tax)
  extra = min(requested, cap)
  if extra < requested:
    formula += f", begränsat till kontant lön kvar efter skatt och nettoavdrag ({_kr(cap)})" if cap > 0 else ", ingen kontant lön kvar att dra från"
  return ExtraTaxResult(
    extra, {"label": EXTRA_TAX_STEP_LABEL, "formula": formula, "input": {**request, "statutory_tax": statutory_tax, "cash_left": cap}, "output": extra}
  )
