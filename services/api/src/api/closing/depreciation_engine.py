"""Planenlig avskrivning of an asset for a fiscal period (src/lib/bokslut/assets/depreciation-engine.ts): the pure
engine. The proposal and the posting of the year are depreciation_postings.

Ordinary depreciation is always linear at asset level and pro-rates by the active-life overlap, scaled by the fiscal
year's length. The pooled 30, 20 and 25 percent tax rules never create ordinary per-asset postings.

Shares of a year are computed on doubles as in the TS; every amount in and out is a Decimal.
"""

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from api.closing.component_depreciation import ComponentCharge, PlanOpening, compute_component_depreciation, plan_opening
from api.closing.plan_calendar import add_months, months_between_dates
from api.money import Number, from_double, js_math_round, round_ore, to_double

_ZERO = Decimal(0)
_ONE_DAY = timedelta(1)


@dataclass(frozen=True)
class PostedDepreciationPeriod:
  """Planenlig avskrivning Accounted posted for an asset in one earlier fiscal period: the period's dates and the
  posted (journal-linked) amount."""

  period_start: str
  period_end: str
  amount: Decimal


# Depreciation booked IN ACCOUNTED for the asset before the period, as the engine is told it. The opening balance from
# a previous system is never in here: it is read from the asset itself.
#
# - The posted periods (preferred). The engine then knows whether the posted history is the plan that the asset's
#   current useful life and salvage value give. When it is not (the life or salvage value was changed after
#   depreciation was posted), what is left is spread over the remaining life from the period start: a changed estimate
#   is applied prospectively. When the register holds the whole history, the period that reaches the end of the life
#   takes exactly what is left.
# - A bare total (older callers). The charge is capped at what is left, but without the periods the engine cannot tell
#   a changed estimate from history that is missing from the register, so it neither re-plans nor trues up the final
#   period (the opening path keeps its own true-up).
type PriorDepreciation = Number | Sequence[PostedDepreciationPeriod]


@dataclass(frozen=True)
class AnnualDepreciation:
  amount: Decimal
  pro_rated: bool


_NOTHING = AnnualDepreciation(_ZERO, False)


def compute_annual_depreciation(asset: Mapping[str, Any], fiscal_period: Mapping[str, Any], prior: PriorDepreciation = 0) -> AnnualDepreciation:
  """The asset's avskrivning for the period. `prior` is the depreciation booked in Accounted for it before the period:
  the posted periods, or (older callers) their total."""
  if asset.get("disposed_at") and asset["disposed_at"] < fiscal_period["period_start"]:
    return _NOTHING

  # The K3 component approach (BFNAR 2012:1 17.4): each component is depreciated linearly on its own life and the
  # amounts are summed. The asset's `depreciation_method` and `salvage_value` are ignored: components carry their own.
  if asset.get("k3_components"):
    result = compute_component_depreciation(asset, fiscal_period)
    return AnnualDepreciation(result.amount, result.pro_rated)

  opening = opening_depreciation_of(asset)
  plan = _linear_plan_from_opening(asset, opening) if opening else _linear_plan(asset)
  return _settle_linear(plan, asset, fiscal_period, prior)


def prior_depreciation_total(prior: PriorDepreciation, period_start: str) -> Decimal:
  """The total depreciation booked in Accounted before the period, from either form of PriorDepreciation. Posted
  periods that do not end before the period starts are not before it and are left out."""
  if not isinstance(prior, Sequence):
    return round_ore(prior)
  return round_ore(sum((row.amount for row in _posted_before(prior, period_start)), _ZERO))


def posted_depreciation_history(rows: Iterable[Mapping[str, Any]], periods: Iterable[Mapping[str, Any]]) -> list[PostedDepreciationPeriod] | None:
  """The posted history in the form the engine wants, from posted depreciation_schedules rows and the company's fiscal
  periods. Unposted rows are skipped (a row without the column is a posted one). None when a posted row's period is
  unknown: the caller then passes the bare total instead."""
  by_id = {period["id"]: period for period in periods}
  history: list[PostedDepreciationPeriod] = []
  for row in rows:
    if row.get("journal_entry_id", "") is None:
      continue
    period = by_id.get(row["fiscal_period_id"])
    if period is None:
      return None
    history.append(PostedDepreciationPeriod(period["period_start"], period["period_end"], Decimal(row["planned_depreciation"] or 0)))
  return history


def opening_depreciation_of(asset: Mapping[str, Any]) -> PlanOpening | None:
  """The asset's opening accumulated depreciation (booked in a previous system before the asset entered Accounted), or
  None when there is none. It is part of the accumulated depreciation on the books but was never posted by Accounted,
  so every place that sums posted schedules must add it."""
  return plan_opening(asset.get("opening_accumulated_depreciation"), asset.get("opening_depreciation_date"))


def component_split_of(charges: Sequence[ComponentCharge]) -> list[dict[str, Any]] | None:
  """The per-component split the posting RPCs record with a depreciation, with the opening snapshot each charge was
  computed from (AssetComponentSplitLine); None for a legacy asset whose components have no register rows."""
  if not charges or any(not charge.registered for charge in charges):
    return None
  return [
    {
      "component_id": charge.component_id,
      "amount": charge.amount,
      "expected_opening_amount": charge.opening_amount,
      "expected_opening_date": charge.opening_date,
    }
    for charge in charges
  ]


@dataclass(frozen=True)
class _PlanCharge:
  """One period's charge under a linear plan, before any cap."""

  # Whole kronor.
  amount: Decimal
  pro_rated: bool
  # The period runs to the last day of the useful life.
  reaches_life_end: bool


@dataclass(frozen=True)
class _LinearPlan:
  """A linear depreciation plan for one asset (the non-component paths). It spreads `depreciable` from `start` to the
  end of the useful life; `charge` gives one period's whole-krona amount, pro-rated and scaled by the fiscal year's
  length, before any cap at what is left."""

  # Öre-rounded amount the plan spreads: cost less salvage, less any opening amount.
  depreciable: Decimal
  # First day the plan depreciates.
  start: date
  life_end_exclusive: date
  # The opening path trues up its final period from the opening anchor whatever Accounted knows about the periods in
  # between.
  anchored: bool
  charge: Callable[[str, str], _PlanCharge | None]


def _linear_plan(asset: Mapping[str, Any]) -> _LinearPlan | None:
  """The original plan: (cost - salvage) x 12 / useful life a year from the acquisition date."""
  depreciable_base = to_double(asset["acquisition_cost"]) - to_double(asset["salvage_value"])
  if depreciable_base <= 0:
    return None
  useful_life_months = asset["useful_life_months"]
  acquisition = date.fromisoformat(asset["acquisition_date"])
  life_end_exclusive = add_months(acquisition, useful_life_months)

  def charge(period_start: str, period_end: str) -> _PlanCharge | None:
    window = _life_window(asset, period_start, period_end, acquisition, life_end_exclusive)
    if window is None:
      return None
    annual_amount = depreciable_base * (12 / useful_life_months)
    return window.charge(annual_amount)

  return _LinearPlan(round_ore(depreciable_base), acquisition, life_end_exclusive, False, charge)


def _linear_plan_from_opening(asset: Mapping[str, Any], opening: PlanOpening) -> _LinearPlan | None:
  """Linear planenlig avskrivning for an asset that arrived partly depreciated.

  The remaining depreciable amount (cost - salvage - opening accumulated depreciation) is spread linearly over the
  remaining useful life, which runs from the day after the opening date to the end of the original life. Depreciation
  for periods on or before the opening date is 0: it is already in the opening amount.

  When the previous system followed the same linear plan this reproduces the original schedule exactly. When it did
  not, the plan continues from the actual book value, so the asset is fully depreciated exactly when the life ends and
  never below its salvage value."""
  remaining_base = round_ore(to_double(asset["acquisition_cost"]) - to_double(asset["salvage_value"]) - to_double(opening.amount))
  if remaining_base <= 0:
    return None
  acquisition = date.fromisoformat(asset["acquisition_date"])
  life_end_exclusive = add_months(acquisition, asset["useful_life_months"])
  remaining_start = max(date.fromisoformat(opening.date) + _ONE_DAY, acquisition)
  remaining_months = months_between_dates(remaining_start, life_end_exclusive)

  def charge(period_start: str, period_end: str) -> _PlanCharge | None:
    # A life that ended on or before the opening date leaves nothing to plan.
    if remaining_months <= 0:
      return None
    window = _life_window(asset, period_start, period_end, remaining_start, life_end_exclusive)
    return window.charge(to_double(remaining_base) * 12 / remaining_months) if window else None

  return _LinearPlan(remaining_base, remaining_start, life_end_exclusive, True, charge)


@dataclass(frozen=True)
class _LifeWindow:
  fraction: float
  pro_rated: bool
  year_length: float
  reaches_life_end: bool

  def charge(self, annual_amount: float) -> _PlanCharge:
    amount = from_double(js_math_round(annual_amount * self.fraction * self.year_length))
    return _PlanCharge(amount, self.pro_rated, self.reaches_life_end)


def _life_window(asset: Mapping[str, Any], period_start: str, period_end: str, start: date, life_end_exclusive: date) -> _LifeWindow | None:
  """The overlap between the period and the asset's life from `start` (cut at the disposal date) as a share of the
  period's days, with the period's length factor. None when they do not overlap.

  The length factor is the fiscal year's length in months over 12: exactly 1 for every 12-month year, 1.25 for a
  förlängt 15-month first year, 0.5 for a förkortat 6-month year (K2, BFNAR 2016:10 punkt 10.23, BFN's kommentar:
  "Omfattar räkenskapsåret annan tid än 12 månader behöver avskrivningen justeras utifrån räkenskapsårets längd.")."""
  first, last = date.fromisoformat(period_start), date.fromisoformat(period_end)
  last_life_day = life_end_exclusive - _ONE_DAY
  window_start = max(start, first)
  window_end = min(last, last_life_day)
  if asset.get("disposed_at"):
    window_end = min(window_end, date.fromisoformat(asset["disposed_at"]))
  if window_end < window_start:
    return None
  fraction = ((window_end - window_start).days + 1) / ((last - first).days + 1)
  return _LifeWindow(
    fraction=fraction,
    pro_rated=fraction < 0.999,
    year_length=months_between_dates(first, last + _ONE_DAY) / 12,
    reaches_life_end=window_end >= last_life_day,
  )


def _settle_linear(plan: _LinearPlan | None, asset: Mapping[str, Any], fiscal_period: Mapping[str, Any], prior: PriorDepreciation) -> AnnualDepreciation:
  """The period's charge under the plan, settled against what Accounted has already booked:

  1. Never more than is left (cost - salvage - opening - posted), so the asset is never depreciated below its salvage
     value.
  2. When the posted periods are known, cover the plan from its start without a gap, and differ from what the plan
     gives for those periods, an estimate (useful life or salvage value) was changed after posting. The change applies
     "framåt i tiden" (K3 10.9; K2 10.26 and its kommentar): what is left is spread over the remaining life from this
     period's start.
  3. The period that reaches the end of the life takes exactly what is left, so whole-krona rounding neither strands
     nor adds kronor. On the plain path only when the register holds the whole history: otherwise "what is left" would
     include years booked before Accounted that the register does not know about."""
  if plan is None:
    return _NOTHING
  period_start, period_end = fiscal_period["period_start"], fiscal_period["period_end"]
  history = _posted_before(prior, period_start) if isinstance(prior, Sequence) else None
  left = round_ore(plan.depreciable - prior_depreciation_total(prior, period_start))
  complete = history is not None and _covers_plan(history, plan.start, period_start)

  if complete and history and not _follows_plan(plan, history):
    return _replan(plan, asset, fiscal_period, left)

  charge = plan.charge(period_start, period_end)
  if charge is None:
    return _NOTHING
  if left <= 0:
    return AnnualDepreciation(_ZERO, charge.pro_rated)
  true_up = charge.reaches_life_end and (plan.anchored or complete)
  return AnnualDepreciation(round_ore(left if true_up else min(charge.amount, left)), charge.pro_rated)


def _replan(plan: _LinearPlan, asset: Mapping[str, Any], fiscal_period: Mapping[str, Any], left: Decimal) -> AnnualDepreciation:
  """A changed estimate, applied prospectively: what is left is spread linearly over the remaining life from the period
  start, with the same pro-ration and fiscal-year-length scaling as the plan, and the period that reaches the end of
  the life takes exactly what is left. A life that now ends before the period starts leaves its whole remaining amount
  to this period."""
  if left <= 0:
    return _NOTHING
  start = max(plan.start, date.fromisoformat(fiscal_period["period_start"]))
  remaining_months = months_between_dates(start, plan.life_end_exclusive)
  if remaining_months <= 0:
    return AnnualDepreciation(left, False)
  window = _life_window(asset, fiscal_period["period_start"], fiscal_period["period_end"], start, plan.life_end_exclusive)
  if window is None:
    return _NOTHING
  planned = window.charge(to_double(left) * 12 / remaining_months).amount
  return AnnualDepreciation(round_ore(left if window.reaches_life_end else min(planned, left)), window.pro_rated)


def _posted_before(history: Sequence[PostedDepreciationPeriod], period_start: str) -> list[PostedDepreciationPeriod]:
  """Posted periods that end before `period_start`, in date order."""
  return sorted((row for row in history if row.period_end < period_start), key=lambda row: row.period_start)


def _covers_plan(history: Sequence[PostedDepreciationPeriod], plan_start: date, period_start: str) -> bool:
  """True when the posted periods run without a gap from the period holding the plan's first day to the day before the
  period starts: the register then holds the asset's whole depreciation history. With nothing posted, true when the
  plan starts in this period."""
  if not history:
    return plan_start.isoformat() >= period_start
  if not history[0].period_start <= plan_start.isoformat() <= history[0].period_end:
    return False
  next_starts = [*(row.period_start for row in history[1:]), period_start]
  return all((date.fromisoformat(row.period_end) + _ONE_DAY).isoformat() == start for row, start in zip(history, next_starts, strict=True))


def _follows_plan(plan: _LinearPlan, history: Sequence[PostedDepreciationPeriod]) -> bool:
  """True when what was posted equals what the plan, as the asset now stands, gives for the same periods (before any
  cap or true-up). False means the useful life or salvage value changed after depreciation was posted."""
  planned = _ZERO
  posted = _ZERO
  for row in history:
    charge = plan.charge(row.period_start, row.period_end)
    planned += charge.amount if charge else _ZERO
    posted += row.amount
  return abs(round_ore(planned) - round_ore(posted)) < Decimal("0.005")
