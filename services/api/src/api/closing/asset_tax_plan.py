"""Tax depreciation of buildings and markanläggningar (IL 19 kap. 4-5 a §§, 20 kap. 4-5 §§) and the INK2S punkt 4.9
adjustment it gives (src/lib/bokslut/assets/building-tax.ts). Pure.

The tax plan is straight-line on the tax basis: a percentage a year (set by the building's economic life, IL 19:5; at most
five percent for a markanläggning, ten for täckdiken and skogsvägar, IL 20:5) from the day the building was completed or
acquired, pro rata for the part of a fiscal year it is held, scaled by the year's length in months. A hyreshus newly built,
extended or rebuilt adds the primäravdrag (IL 19:5 a): two percentage points a year for the six years from completion. The
plan never deducts more than the basis.

The tax basis is the acquisition value: for a K3 component asset the depreciable components, never the mark component (mark
is never written off, for tax either).

INK2S 4.9 corrects the books to the tax plan: the year's book depreciation and net write-down on buildings, markanläggningar
and mark are added back (7666), the year's tax depreciation deducted (7765), filed net in whichever field it falls.

Shares of a year are computed on doubles as in the TS; every amount in and out is a Decimal.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, TypedDict

from api.closing.component_depreciation import active_components_of, has_components
from api.closing.plan_calendar import add_days_iso, add_months_iso, months_between
from api.money import from_double, js_math_round, round_ore, to_double

_ZERO = Decimal(0)
_HALF_ORE = Decimal("0.005")


def is_tax_real_property(asset: Mapping[str, Any]) -> bool:
  """The categories IL 19 and 20 kap. cover in the register."""
  return asset["category"] in ("building", "land_improvement", "land")


@dataclass(frozen=True)
class TaxPlan:
  basis: Decimal
  # Percent a year.
  rate: Decimal
  start: str
  primary_allowance: bool
  # Last day held: the disposal date, if any.
  until: str | None


def tax_plan_of(asset: Mapping[str, Any]) -> TaxPlan | None:
  """The asset's tax plan, or None when none is stated (or it is mark)."""
  rate = Decimal(asset["tax_depreciation_rate"] or 0)
  if asset["category"] == "land" or rate <= 0:
    return None
  if has_components(asset):
    basis = round_ore(sum((component.cost for component in active_components_of(asset) if component.useful_life_months is not None), _ZERO))
  else:
    basis = round_ore(asset["acquisition_cost"])
  return TaxPlan(
    basis=basis,
    rate=rate,
    start=max(asset["tax_depreciation_from"] or "", asset["acquisition_date"]),
    primary_allowance=asset["category"] == "building" and asset["tax_primary_allowance"] is True,
    until=asset["disposed_at"],
  )


def tax_plan_for_year(asset: Mapping[str, Any], year_start: str) -> TaxPlan | None:
  """The asset's tax plan for the fiscal year starting `year_start`, or None when the plan does not reach that year: it was
  stated after the year was closed, locked or put behind the lock date (tax_plan_applies_from, set by the database). Such a
  year keeps the declaration it was filed with, so INK2S 4.9 and its taxable result never move."""
  applies_from = asset["tax_plan_applies_from"]
  return None if applies_from and year_start < applies_from else tax_plan_of(asset)


def _plan_years(plan: TaxPlan, start: str, end_inclusive: str, cap: str | None = None) -> float:
  """Months the plan runs within [start, end_inclusive], as a share of 12 a year."""
  first = max(start, plan.start)
  last = min(day for day in (end_inclusive, plan.until, cap) if day)
  return 0.0 if last < first else months_between(first, add_days_iso(last, 1)) / 12


def _planned(plan: TaxPlan, start: str, end_inclusive: str) -> float:
  """The tax depreciation of [start, end_inclusive] before the cap: the base rate, and the primäravdrag inside its six
  years."""
  basis = to_double(plan.basis)
  base = basis * (to_double(plan.rate) / 100) * _plan_years(plan, start, end_inclusive)
  if not plan.primary_allowance:
    return base
  six_years_end = add_days_iso(add_months_iso(plan.start, 72), -1)
  return base + basis * 0.02 * _plan_years(plan, start, end_inclusive, six_years_end)


def tax_depreciation_before(plan: TaxPlan, day: str) -> Decimal:
  """The tax depreciation deducted before a day (the plan from its start)."""
  if day <= plan.start:
    return _ZERO
  return round_ore(min(to_double(plan.basis), _planned(plan, plan.start, add_days_iso(day, -1))))


def tax_depreciation_for_year(plan: TaxPlan, period: Mapping[str, Any]) -> Decimal:
  """The year's tax depreciation (whole kronor), never past the basis."""
  left = round_ore(plan.basis - tax_depreciation_before(plan, period["period_start"]))
  if left <= 0:
    return _ZERO
  amount = from_double(js_math_round(_planned(plan, period["period_start"], period["period_end"])))
  return round_ore(min(amount, left))


def tax_value_at(plan: TaxPlan, day: str) -> Decimal:
  """The tax value at the end of a day: the basis less the tax depreciation through it."""
  return round_ore(max(_ZERO, plan.basis - tax_depreciation_before(plan, add_days_iso(day, 1))))


class BuildingTaxLine(TypedDict):
  """One asset's part of INK2S 4.9."""

  asset_id: str
  name: str
  # The year's book depreciation and net write-down (added back).
  book: Decimal
  # The year's tax depreciation (deducted); None without a tax plan.
  tax: Decimal | None


class BuildingTaxAdjustment(TypedDict):
  # Net 4.9: positive files on 7666 (+), negative on 7765 (-).
  net: Decimal
  lines: list[BuildingTaxLine]
  warnings: list[str]


def building_tax_adjustment(inputs: Iterable[tuple[Mapping[str, Any], Decimal]], period: Mapping[str, Any]) -> BuildingTaxAdjustment:
  """INK2S 4.9 for the year from each asset's (row, book charge) and tax plan. An asset without a tax plan (and not mark)
  makes no adjustment and a warning: its book depreciation stands as the deduction, as before this existed."""
  lines: list[BuildingTaxLine] = []
  warnings: list[str] = []
  net = _ZERO
  for asset, book in inputs:
    disposed_at = asset["disposed_at"]
    if not is_tax_real_property(asset) or (disposed_at and disposed_at < period["period_start"]):
      continue
    line = BuildingTaxLine(asset_id=asset["id"], name=asset["name"], book=book, tax=None)
    if asset["category"] == "land":
      # Mark is never written off for tax: a book write-down is added back.
      if abs(book) >= _HALF_ORE:
        lines.append({**line, "tax": _ZERO})
        net = round_ore(net + book)
      continue
    plan = tax_plan_for_year(asset, period["period_start"])
    if plan is None:
      if abs(book) >= _HALF_ORE:
        warnings.append(
          f"{asset['name']}: ange skattemässig avskrivning (procent per år, IL 19 kap. 5 § eller 20 kap. 5 §) i "
          + "anläggningsregistret. Utan den görs ingen justering i INK2S 4.9 och den bokförda avskrivningen står som avdrag."
        )
      lines.append(line)
      continue
    tax = tax_depreciation_for_year(plan, period)
    lines.append({**line, "tax": tax})
    net = round_ore(net + book - tax)
    if disposed_at and disposed_at <= period["period_end"]:
      warnings.append(
        f"{asset['name']} har avyttrats under året: fyll i den skattemässiga vinsten eller förlusten (INK2S 4.10, fastighetsförsäljning) separat."
      )
  return {"net": net, "lines": lines, "warnings": warnings}
