"""Planenlig avskrivning per K3 component (BFNAR 2012:1 17.4, 17.13), from the component's own history
(src/lib/bokslut/assets/component-depreciation.ts). Pure.

Each component is a depreciation unit: its cost less salvage value is written off linearly from the day it can be used
(17.18) to the end of its useful life. The charge for a fiscal year is computed prospectively from what is left: the
remaining depreciable amount (cost - salvage - opening accumulated depreciation - depreciation already posted - net
impairment + revaluation) spread over the remaining life, the year's share by its days in use. A changed useful life
or salvage value is therefore applied from the year it is changed (K3 10.9-10.10) and never re-charges what was posted
before; the year that reaches the end of the life takes exactly what is left, so whole-krona rounding never strands
öre on the component. An unchanged plan reproduces the straight-line charge.

A component without a useful life (mark, 17.13) is never depreciated. A component derecognised in or before the year
had its last charge on the derecognition voucher (17.21A) and is not charged again.

Shares of a year are computed on doubles as in the TS; every amount in and out is a Decimal.
"""

from collections.abc import Callable, Iterable, Mapping, Set
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from api.closing.plan_calendar import add_days_iso, add_months_iso, days_inclusive, months_between
from api.money import from_double, js_math_round, round_ore, to_double

_ZERO = Decimal(0)


@dataclass(frozen=True)
class PlanOpening:
  """Accumulated depreciation on the books before the history in Accounted, stated per `date` (inclusive)."""

  amount: Decimal
  date: str


@dataclass(frozen=True)
class DepreciationUnit:
  # The component id (or a synthetic key for a legacy JSONB element).
  key: str
  name: str
  cost: Decimal
  salvage: Decimal
  # None: not depreciated.
  useful_life_months: int | None
  # First day of depreciation (K3 17.18).
  start_date: str
  opening: PlanOpening | None
  # Depreciation posted in Accounted for the unit before this period.
  posted_before: Decimal
  # Net accumulated impairment (impairments less reversals) before this period.
  written_down_before: Decimal
  # Accumulated revaluation (uppskrivning, ÅRL 4:6) before this period.
  revalued_before: Decimal
  # Last day the unit is on the books (disposal), inclusive; None when it stays.
  end_date: str | None
  # True when the register holds the unit's whole history from its anchor (its start, or the day after its opening
  # date) to this period: every year in between has its depreciation posted in Accounted. Only then is "what is left"
  # known, so only then is the plan re-spread over the remaining life and trued up at its end. Otherwise years booked
  # outside the register would be charged again: the straight-line charge stands, capped at what is left.
  history_complete: bool


@dataclass(frozen=True)
class UnitCharge:
  amount: Decimal
  pro_rated: bool


def remaining_depreciable(unit: DepreciationUnit) -> Decimal:
  """The depreciable amount still to be charged at the start of the period."""
  opening = unit.opening.amount if unit.opening else _ZERO
  return round_ore(unit.cost + unit.revalued_before - unit.salvage - opening - unit.posted_before - unit.written_down_before)


def compute_unit_charge(unit: DepreciationUnit, period: Mapping[str, Any]) -> UnitCharge:
  """The planenlig avskrivning of one unit for one period (see the module docstring)."""
  none = UnitCharge(_ZERO, False)
  if unit.useful_life_months is None or unit.useful_life_months <= 0:
    return none
  remaining = remaining_depreciable(unit)
  if remaining <= 0:
    return none

  period_start, period_end = period["period_start"], period["period_end"]
  life_end_exclusive = add_months_iso(unit.start_date, unit.useful_life_months)
  life_last_day = add_days_iso(life_end_exclusive, -1)
  remaining_start = plan_anchor(unit.start_date, unit.opening)

  window_start = max(remaining_start, period_start)
  window_end = min(period_end, life_last_day)
  if unit.end_date:
    window_end = min(window_end, unit.end_date)
  if window_end < window_start:
    return none

  fraction = days_inclusive(window_start, window_end) / days_inclusive(period_start, period_end)
  pro_rated = fraction < 0.999
  # The year's months in use: its day share of the fiscal year's length in months (a förlängt or förkortat year counts
  # its own months, K2 10.23 kommentar and the same rule under K3).
  months_in_use = fraction * months_between(period_start, add_days_iso(period_end, 1))
  prospective = unit.history_complete or unit.written_down_before != 0 or unit.revalued_before != 0

  if not prospective:
    # The straight-line plan from the anchor, as booked when the estimates were made, capped at what is left.
    anchor_base = round_ore(unit.cost - unit.salvage - (unit.opening.amount if unit.opening else _ZERO))
    anchor_months = months_between(remaining_start, life_end_exclusive)
    if anchor_months <= 0:
      return UnitCharge(_ZERO, pro_rated)
    return UnitCharge(_planned(anchor_base, months_in_use, anchor_months, remaining), pro_rated)

  if window_end >= life_last_day:
    return UnitCharge(remaining, pro_rated)
  # What is left over the months left of the life from the window's first day.
  months_left = months_between(window_start, life_end_exclusive)
  if months_left <= 0:
    return UnitCharge(remaining, pro_rated)
  return UnitCharge(_planned(remaining, months_in_use, months_left, remaining), pro_rated)


def _planned(base: Decimal, months_in_use: float, months: float, cap: Decimal) -> Decimal:
  """Whole kronor of `base` for the months in use, never more than `cap`."""
  return round_ore(min(from_double(js_math_round(to_double(base) * months_in_use / months)), cap))


def plan_anchor(start_date: str, opening: PlanOpening | None) -> str:
  """The day a unit's plan runs from: its start, or the day after its opening."""
  return max(add_days_iso(opening.date, 1), start_date) if opening else start_date


def history_complete_from(anchor: str, period_start: str, periods: Iterable[Mapping[str, Any]], posted_period_ids: Set[str]) -> bool:
  """Whether the register holds a unit's whole history before `period_start`: the company's fiscal periods reach back
  to the anchor, and every period from the one holding the anchor to the one before `period_start` has the asset's
  depreciation posted. With nothing before the period (the anchor falls in it), the history is trivially whole."""
  if anchor >= period_start:
    return True
  before = sorted((p for p in periods if p["period_start"] < period_start and p["period_end"] >= anchor), key=lambda p: p["period_start"])
  if not before or before[0]["period_start"] > anchor:
    return False
  next_starts = [*(p["period_start"] for p in before[1:]), period_start]
  return all(p["id"] in posted_period_ids and add_days_iso(p["period_end"], 1) == start for p, start in zip(before, next_starts, strict=True))


@dataclass(frozen=True)
class ComponentPlan:
  """A component as the engine reads it."""

  id: str
  name: str
  cost: Decimal
  salvage: Decimal
  useful_life_months: int | None
  acquisition_date: str
  depreciation_start_date: str
  opening: PlanOpening | None
  derecognised_at: str | None
  sort_order: int
  # True for a row of asset_components, whose id the posting RPCs know.
  registered: bool


def _money(value: Any) -> Decimal:
  return round_ore(Decimal(value or 0))


def plan_opening(amount: Any, stated_per: str | None) -> PlanOpening | None:
  """The opening of a register row: None without a positive amount and its date."""
  value = _money(amount)
  return PlanOpening(value, stated_per) if value > 0 and stated_per else None


def components_of(asset: Mapping[str, Any]) -> list[ComponentPlan]:
  """The asset's components in register order: the rows of asset_components when they were loaded (derecognised ones
  included), else the read-only projection on k3_components, so a caller that selected only the asset row still sees
  its active components."""
  rows = asset.get("components")
  if isinstance(rows, list):
    return [
      ComponentPlan(
        id=row["id"],
        name=row["name"],
        cost=_money(row["cost"]),
        salvage=_money(row.get("salvage_value")),
        useful_life_months=row["useful_life_months"],
        acquisition_date=row["acquisition_date"],
        depreciation_start_date=row.get("depreciation_start_date") or row["acquisition_date"],
        opening=plan_opening(row.get("opening_accumulated_depreciation"), row.get("opening_depreciation_date")),
        derecognised_at=row.get("derecognised_at"),
        sort_order=row["sort_order"],
        registered=True,
      )
      for row in sorted(rows, key=lambda row: (row["sort_order"], row["created_at"], row["id"]))
    ]
  plans: list[ComponentPlan] = []
  for index, element in enumerate(asset.get("k3_components") or []):
    acquisition_date = element.get("acquisition_date") or asset["acquisition_date"]
    plans.append(
      ComponentPlan(
        id=element.get("component_id") or f"k3-{index}",
        name=(element.get("name") or "").strip() or f"Komponent {index + 1}",
        cost=_money(element["cost"]),
        salvage=_money(element.get("salvage_value")),
        useful_life_months=element.get("useful_life_months"),
        acquisition_date=acquisition_date,
        depreciation_start_date=element.get("depreciation_start_date") or acquisition_date,
        opening=plan_opening(element.get("opening_accumulated_depreciation"), element.get("opening_depreciation_date")),
        derecognised_at=None,
        sort_order=index,
        # The projection names its rows; a legacy value without ids has none.
        registered=bool(element.get("component_id")),
      )
    )
  return plans


def active_components_of(asset: Mapping[str, Any]) -> list[ComponentPlan]:
  """The components still on the books."""
  return [component for component in components_of(asset) if component.derecognised_at is None]


def has_components(asset: Mapping[str, Any]) -> bool:
  """True when the asset is depreciated per component."""
  return len(active_components_of(asset)) > 0


@dataclass(frozen=True)
class ComponentHistoryBefore:
  """Per-component history before a period, by component id."""

  posted: Mapping[str, Decimal] = field(default_factory=dict)
  written_down: Mapping[str, Decimal] = field(default_factory=dict)
  revalued: Mapping[str, Decimal] = field(default_factory=dict)
  # Whether every year from a plan anchor to the period has its depreciation posted (history_complete_from). None: only
  # a plan anchored in the period itself counts as whole.
  is_complete: Callable[[str], bool] | None = None


def component_unit(component: ComponentPlan, history: ComponentHistoryBefore, end_date: str | None, period_start: str) -> DepreciationUnit:
  anchor = plan_anchor(component.depreciation_start_date, component.opening)
  return DepreciationUnit(
    key=component.id,
    name=component.name,
    cost=component.cost,
    salvage=component.salvage,
    useful_life_months=component.useful_life_months,
    start_date=component.depreciation_start_date,
    opening=component.opening,
    posted_before=round_ore(history.posted.get(component.id, _ZERO)),
    written_down_before=round_ore(history.written_down.get(component.id, _ZERO)),
    revalued_before=round_ore(history.revalued.get(component.id, _ZERO)),
    end_date=end_date,
    history_complete=anchor >= period_start or (history.is_complete is not None and history.is_complete(anchor)),
  )


@dataclass(frozen=True)
class ComponentCharge:
  component_id: str
  name: str
  amount: Decimal
  # The component's opening snapshot the charge was computed from (the posting RPC refuses it when it changed in
  # between).
  opening_amount: Decimal
  opening_date: str | None
  # False for a legacy component with no register row: no split is posted.
  registered: bool


@dataclass(frozen=True)
class ComponentDepreciationResult:
  # Sum of the per-component charges.
  amount: Decimal
  # True if any component was charged for part of the period.
  pro_rated: bool
  # One line per component on the books in the period (zero charges included, so the posting covers every active
  # component); sums exactly to `amount`.
  per_component: list[ComponentCharge]


def compute_component_depreciation(
  asset: Mapping[str, Any], fiscal_period: Mapping[str, Any], history: ComponentHistoryBefore | None = None
) -> ComponentDepreciationResult:
  """The asset's planenlig avskrivning for a period, per component. Components derecognised on or before the period's
  last day are left out: their last charge was on the derecognition voucher. The asset's disposal date (when set) ends
  every component's window."""
  history = history or ComponentHistoryBefore()
  per_component: list[ComponentCharge] = []
  total = _ZERO
  pro_rated = False
  for component in components_of(asset):
    if component.derecognised_at is not None and component.derecognised_at <= fiscal_period["period_end"]:
      continue
    end_date = asset.get("disposed_at") or component.derecognised_at
    charge = compute_unit_charge(component_unit(component, history, end_date, fiscal_period["period_start"]), fiscal_period)
    if charge.pro_rated and charge.amount > 0:
      pro_rated = True
    total = round_ore(total + charge.amount)
    per_component.append(
      ComponentCharge(
        component_id=component.id,
        name=component.name,
        amount=charge.amount,
        opening_amount=component.opening.amount if component.opening else _ZERO,
        opening_date=component.opening.date if component.opening else None,
        registered=component.registered,
      )
    )
  return ComponentDepreciationResult(total, pro_rated, per_component)


@dataclass(frozen=True)
class ComponentBalance:
  """The register's view of a component on a date: what is on the books."""

  component_id: str
  name: str
  cost: Decimal
  # Opening plus everything posted (and the given charge to date).
  accumulated_depreciation: Decimal
  written_down: Decimal
  revalued: Decimal
  carrying_amount: Decimal
