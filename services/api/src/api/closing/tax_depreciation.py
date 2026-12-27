"""The year's skattemässiga avskrivning on the pooled machinery and equipment (src/lib/bokslut/assets/tax-depreciation.ts,
IL 18 kap.). Deliberately separate from the per-asset plan: the 30, 20 and 25 percent rules value a pool for tax, they are
not book depreciation methods of an individual asset. Results carry the keys the depreciation routes return."""

import re
from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from typing import Literal, TypedDict

from api.common.shared_types import AssetCategory
from api.money import Number, from_double, round_ore, sum_ore, to_double

type TaxDepreciationMethod = Literal["rakenskapsenlig", "restvarde"]
type TaxDepreciationRule = Literal["huvudregel_30", "kompletteringsregel_20"]

TAX_DEPRECIATION_CATEGORIES: tuple[AssetCategory, ...] = ("machinery", "equipment", "vehicle", "computer")

_ZERO = Decimal(0)


class TaxDepreciationCohort(TypedDict):
  label: str
  acquisitionCost: Decimal
  # Sum of the fiscal period lengths from the acquisition period through the current one: the 20 percent rule applies a
  # full period's adjusted rate regardless of the acquisition date inside that period.
  elapsedMonths: int


class ValuedCohort(TaxDepreciationCohort):
  remainingRate: Decimal
  closingValue: Decimal


class TaxDepreciationAlternative(TypedDict):
  rule: Literal["huvudregel_30", "kompletteringsregel_20", "restvarde_25"]
  rate: Decimal | None
  deduction: Decimal
  closingTaxValue: Decimal


class TaxDepreciationResult(TypedDict):
  method: TaxDepreciationMethod
  selectedRule: TaxDepreciationRule | None
  openingTaxValue: Decimal
  additions: Decimal
  disposals: Decimal
  basis: Decimal
  periodMonths: int
  maximumDeduction: Decimal
  deduction: Decimal
  closingTaxValue: Decimal
  excessDisposals: Decimal
  alternatives: list[TaxDepreciationAlternative]
  cohorts: list[ValuedCohort]


class ElectedDeductionError(ValueError):
  """The deduction elected for the year is negative or above the statutory maximum."""


def compute_tax_depreciation(
  *,
  method: TaxDepreciationMethod,
  opening_tax_value: Number,
  additions: Number,
  disposals: Number,
  period_months: int,
  cohorts: Sequence[TaxDepreciationCohort],
  selected_rule: TaxDepreciationRule | None = None,
  elected_deduction: Number | None = None,
) -> TaxDepreciationResult:
  """The pool's tax value for the year. Without `elected_deduction` the statutory maximum is deducted."""
  _assert_non_negative("openingTaxValue", opening_tax_value)
  _assert_non_negative("additions", additions)
  _assert_non_negative("disposals", disposals)
  if not 1 <= period_months <= 18:
    raise ValueError("periodMonths must be an integer between 1 and 18")

  opening, added, disposed = round_ore(opening_tax_value), round_ore(additions), round_ore(disposals)
  gross = opening + added
  basis = round_ore(max(_ZERO, gross - disposed))
  valued = [_valued(cohort) for cohort in cohorts]

  if method == "restvarde":
    if selected_rule is not None:
      raise ValueError("selectedRule is only valid for rakenskapsenlig depreciation")
    selected = _at_rate("restvarde_25", basis, 0.25 * (period_months / 12))
    alternatives = [selected]
  else:
    if not selected_rule:
      raise ValueError("selectedRule is required for rakenskapsenlig depreciation")
    # IL 18 kap. 17 §: the 20-rule's lowest permitted closing value is derived from acquisition-year cohorts. A positive
    # basis without any cohort would come out as a full write-off, which the cohort evidence does not support.
    if selected_rule == "kompletteringsregel_20" and not valued and basis > 0:
      raise ValueError("kompletteringsregel_20 requires at least one acquisition cohort for a non-zero basis")
    main = _at_rate("huvudregel_30", basis, 0.3 * (period_months / 12))
    closing = min(basis, sum_ore(cohort["closingValue"] for cohort in valued))
    complementary = TaxDepreciationAlternative(
      rule="kompletteringsregel_20", rate=None, deduction=round_ore(basis - closing), closingTaxValue=round_ore(closing)
    )
    alternatives = [main, complementary]
    selected = main if selected_rule == "huvudregel_30" else complementary

  maximum = selected["deduction"]
  deduction = maximum if elected_deduction is None else _elected(elected_deduction, maximum)
  return TaxDepreciationResult(
    method=method,
    selectedRule=selected_rule,
    openingTaxValue=opening,
    additions=added,
    disposals=disposed,
    basis=basis,
    periodMonths=period_months,
    maximumDeduction=maximum,
    deduction=deduction,
    closingTaxValue=round_ore(basis - deduction),
    excessDisposals=round_ore(max(_ZERO, disposed - gross)),
    alternatives=alternatives,
    cohorts=valued,
  )


def fiscal_period_months(period_start: str, period_end: str) -> int:
  """The calendar months of the period, counted inclusively."""
  start, end = _parse_iso_date(period_start), _parse_iso_date(period_end)
  if end < start:
    raise ValueError("Fiscal period end must not precede its start")
  return (end.year - start.year) * 12 + end.month - start.month + 1


def _parse_iso_date(value: str) -> date:
  if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
    raise ValueError(f"Invalid ISO date: {value}")
  try:
    return date.fromisoformat(value)
  except ValueError:
    raise ValueError(f"Invalid ISO date: {value}") from None


def _valued(cohort: TaxDepreciationCohort) -> ValuedCohort:
  _assert_non_negative("cohort acquisitionCost", cohort["acquisitionCost"])
  if cohort["elapsedMonths"] < 1:
    raise ValueError("cohort elapsedMonths must be a positive integer")
  remaining = max(0.0, min(1.0, 1 - 0.2 * (cohort["elapsedMonths"] / 12)))
  return ValuedCohort(
    label=cohort["label"],
    acquisitionCost=round_ore(cohort["acquisitionCost"]),
    elapsedMonths=cohort["elapsedMonths"],
    remainingRate=from_double(remaining),
    closingValue=round_ore(to_double(cohort["acquisitionCost"]) * remaining),
  )


def _at_rate(rule: Literal["huvudregel_30", "restvarde_25"], basis: Decimal, rate: float) -> TaxDepreciationAlternative:
  deduction = min(basis, round_ore(to_double(basis) * rate))
  return TaxDepreciationAlternative(rule=rule, rate=from_double(rate), deduction=deduction, closingTaxValue=round_ore(basis - deduction))


def _elected(value: Number, maximum: Decimal) -> Decimal:
  _assert_non_negative("electedDeduction", value, ElectedDeductionError)
  deduction = round_ore(value)
  if deduction > maximum:
    raise ElectedDeductionError("electedDeduction must not exceed the statutory maximum")
  return deduction


def _assert_non_negative(label: str, value: Number, error: type[ValueError] = ValueError) -> None:
  # NaN and the infinities fail the chained comparison too.
  if not 0 <= to_double(value) < float("inf"):
    raise error(f"{label} must be non-negative")
