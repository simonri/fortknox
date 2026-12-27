"""What a nedskrivning or its reversal books for one asset (ÅRL 4 kap. 5 §, K3 27; the pure part of
src/lib/bokslut/assets/value-adjustment-service.ts). The reads and the posting are api.closing.asset_value_adjustments'.

The caller states the återvinningsvärde (recoverable amount, K3 27.5) on a balansdag and why; the amount follows from the
register:
  - a write-down takes the carrying amount (cost less opening, posted depreciation and the net write-down so far) down to
    the recoverable amount (27.2), only when it is lower;
  - a reversal raises it towards the recoverable amount, at most by the write-down outstanding and never above what the
    asset would have been carried at after depreciation had it never been written down (27.15), and never for goodwill
    (ÅRL 4:5 tredje stycket).
A component asset is tested as a whole and the amount is spread over its active components by carrying amount (27.13 b), a
reversal by each one's write-down left (27.17). Cash-generating units across assets are out of scope: one asset at a time.

The voucher is dated the balansdag, after the year's depreciation is posted (the test is on the carrying amount after it).
Later years plan what is left over the remaining life (K3 27.15 kommentar), which the unit engine does from the write-down
rows (asset_units.py).

An asset, a period and a schedule are their rows as api.closing.repository reads them, `input_` ValueAdjustmentSchema's
parse output."""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, NamedTuple

from api.bookkeeping.service import AssetValueAdjustmentBlockedError
from api.closing.asset_component_history import ComponentSplit, posted_by_component
from api.closing.asset_disposal import voucher_line
from api.closing.asset_impairment_accounts import impairment_accounts_for, is_goodwill
from api.closing.asset_units import depreciation_start_of, is_land, plain_asset_unit, uses_unit_engine
from api.closing.asset_write_downs import effective_adjustments, written_down_by_key
from api.closing.component_depreciation import (
  ComponentHistoryBefore,
  PlanOpening,
  active_components_of,
  compute_component_depreciation,
  compute_unit_charge,
  has_components,
  history_complete_from,
  plan_anchor,
)
from api.closing.depreciation_engine import compute_annual_depreciation, opening_depreciation_of, posted_depreciation_history
from api.closing.plan_calendar import add_days_iso, add_months_iso, months_between
from api.money import Number, round_ore, to_double

_ZERO = Decimal(0)
# At or below this there is nothing to book.
_NOTHING = Decimal("0.005")


class WeightedShare(NamedTuple):
  key: str
  weight: Decimal
  cap: Decimal


def allocate_by_weight(total: Number, units: Iterable[WeightedShare]) -> dict[str, Decimal]:
  """`total` spread over units by weight, each share at most its cap, in öre; the rounding remainder goes to the unit with the
  most room."""
  weighted = [unit for unit in units if unit.weight > 0 and unit.cap > 0]
  weight_sum = sum((unit.weight for unit in weighted), _ZERO)
  out: dict[str, Decimal] = {}
  if weight_sum <= 0:
    return out
  for unit in weighted:
    out[unit.key] = min(unit.cap, round_ore(to_double(total) * to_double(unit.weight) / to_double(weight_sum)))
  remainder = round_ore(round_ore(total) - sum(out.values()))
  for unit in sorted(weighted, key=lambda unit: out[unit.key] - unit.cap):
    if abs(remainder) < _NOTHING:
      break
    current = out[unit.key]
    out[unit.key] = round_ore(min(unit.cap, max(_ZERO, current + remainder)))
    remainder = round_ore(remainder - (out[unit.key] - current))
  return out


@dataclass(frozen=True)
class _Unit:
  """A depreciation unit on the balansdag: a component, or an asset depreciated as a whole."""

  key: str
  name: str
  cost: Decimal
  salvage: Decimal
  opening: PlanOpening | None
  start_date: str
  life_months: int | None
  posted: Decimal
  written_down: Decimal

  @property
  def anchor(self) -> str:
    return plan_anchor(self.start_date, self.opening)

  @property
  def _opening_amount(self) -> Decimal:
    return self.opening.amount if self.opening else _ZERO

  @property
  def carrying(self) -> Decimal:
    return round_ore(self.cost - self._opening_amount - self.posted - self.written_down)

  def room_to_reverse(self, day: str) -> Decimal:
    """The write-down left, at most what the unit would be carried at had it never been written down (27.15)."""
    unimpaired = round_ore(self.cost - self._opening_amount - self._planned_through(day))
    return round_ore(max(_ZERO, min(self.written_down, unimpaired - self.carrying)))

  def _planned_through(self, day: str) -> Decimal:
    """The straight-line depreciation an unimpaired plan has charged through a day."""
    if self.life_months is None or self.life_months <= 0:
      return _ZERO
    base = round_ore(self.cost - self.salvage - self._opening_amount)
    if base <= 0:
      return _ZERO
    total = months_between(self.anchor, add_months_iso(self.start_date, self.life_months))
    if total <= 0:
      return base
    elapsed = months_between(self.anchor, add_days_iso(day, 1))
    return round_ore(to_double(base) * min(1.0, elapsed / total))


class _Register:
  """The asset's posted history up to the year tested."""

  def __init__(
    self,
    asset: Mapping[str, Any],
    period: Mapping[str, Any],
    periods: Sequence[Mapping[str, Any]],
    schedules: Sequence[Mapping[str, Any]],
    splits: Sequence[ComponentSplit],
  ) -> None:
    self.asset, self.period, self.periods, self.splits = asset, period, periods, splits
    self.start_of = {row["id"]: row["period_start"] for row in periods}
    self.posted = [row for row in schedules if row["journal_entry_id"] is not None]
    self.posted_periods = {row["fiscal_period_id"] for row in self.posted}

  def refuse_what_came_later(self) -> None:
    if any(self.start_of.get(row["fiscal_period_id"], "") > self.period["period_start"] for row in self.posted):
      raise AssetValueAdjustmentBlockedError("later_depreciation_posted")
    if any(row["adjustment_date"] > self.period["period_end"] for row in effective_adjustments(self.asset)):
      raise AssetValueAdjustmentBlockedError("later_adjustment")

  def refuse_an_undepreciated_year(self) -> None:
    """The year's planenlig avskrivning goes first: the test is on the carrying amount after it."""
    if self.period["id"] not in self.posted_periods and self._depreciation_due() > _NOTHING:
      raise AssetValueAdjustmentBlockedError("year_not_depreciated")

  def _depreciation_due(self) -> Decimal:
    asset, period, start = self.asset, self.period, self.period["period_start"]
    before = [row for row in self.posted if self.start_of.get(row["fiscal_period_id"], "") < start]
    total = round_ore(sum((row["planned_depreciation"] for row in before), _ZERO))
    written_down = written_down_by_key(asset, before=start)
    if has_components(asset):
      posted = posted_by_component(self.splits, {row["id"] for row in before})
      history = ComponentHistoryBefore(posted=posted, written_down=written_down, is_complete=lambda anchor: self._complete(anchor, start))
      return compute_component_depreciation(asset, period, history).amount
    if uses_unit_engine(asset):
      unit = plain_asset_unit(
        asset, start, posted=total, written_down=written_down.get(asset["id"], _ZERO), is_complete=lambda anchor: self._complete(anchor, start)
      )
      return compute_unit_charge(unit, period).amount
    # The posted periods, so a changed life or salvage value is applied prospectively exactly as the depreciation proposal
    # applies it.
    history_before = posted_depreciation_history(before, self.periods)
    return compute_annual_depreciation(asset, period, total if history_before is None else history_before).amount

  def _complete(self, anchor: str, before: str) -> bool:
    return history_complete_from(anchor, before, self.periods, self.posted_periods)

  def units(self) -> list[_Unit]:
    """What the test is made on, each with its whole history in the register."""
    units = self._components() if has_components(self.asset) else [self._whole_asset()]
    next_year = add_days_iso(self.period["period_end"], 1)
    if any(unit.life_months is not None and not self._complete(unit.anchor, next_year) for unit in units):
      raise AssetValueAdjustmentBlockedError("history_incomplete")
    return units

  def _components(self) -> list[_Unit]:
    posted = posted_by_component(self.splits, {row["id"] for row in self.posted})
    written_down = written_down_by_key(self.asset, through=self.period["period_end"])
    return [
      _Unit(
        key=component.id,
        name=component.name,
        cost=component.cost,
        salvage=component.salvage,
        opening=component.opening,
        start_date=component.depreciation_start_date,
        life_months=component.useful_life_months,
        posted=posted.get(component.id, _ZERO),
        written_down=written_down.get(component.id, _ZERO),
      )
      for component in active_components_of(self.asset)
    ]

  def _whole_asset(self) -> _Unit:
    asset = self.asset
    return _Unit(
      key=asset["id"],
      name=asset["name"],
      cost=round_ore(asset["acquisition_cost"]),
      salvage=round_ore(asset.get("salvage_value") or 0),
      opening=opening_depreciation_of(asset),
      start_date=depreciation_start_of(asset),
      life_months=None if is_land(asset) else asset["useful_life_months"],
      posted=round_ore(sum((row["planned_depreciation"] for row in self.posted), _ZERO)),
      written_down=written_down_by_key(asset, through=self.period["period_end"]).get(asset["id"], _ZERO),
    )


def build_value_adjustment_plan(
  *,
  asset: Mapping[str, Any],
  input_: Mapping[str, Any],
  periods: Sequence[Mapping[str, Any]],
  schedules: Sequence[Mapping[str, Any]],
  splits: Sequence[ComponentSplit],
) -> dict[str, Any]:
  """{asset, fiscal_period, kind, adjustment_date, recoverable_amount, carrying_amount_before, amount, carrying_amount_after,
  expense_account, accumulated_account, components (a component asset only), lines} (ValueAdjustmentPreview). Refuses with
  AssetValueAdjustmentBlockedError exactly where the posting would. `periods` are the company's fiscal years, oldest first,
  `schedules` the asset's, `splits` the posted ones' per component."""
  kind: str = input_["kind"]
  period = next((row for row in periods if row["id"] == input_["fiscal_period_id"]), None)
  if period is None:
    raise RuntimeError("Fiscal period not found")
  if period["is_closed"] or period["locked_at"]:
    raise AssetValueAdjustmentBlockedError("period_locked")
  day = period["period_end"]
  if day < asset["acquisition_date"]:
    raise AssetValueAdjustmentBlockedError("before_acquisition")
  if kind == "impairment_reversal" and is_goodwill(asset):
    raise AssetValueAdjustmentBlockedError("goodwill_reversal")

  register = _Register(asset, period, periods, schedules, splits)
  register.refuse_what_came_later()
  register.refuse_an_undepreciated_year()
  units = register.units()

  recoverable = round_ore(input_["recoverable_amount"])
  carrying = round_ore(sum((unit.carrying for unit in units), _ZERO))
  if kind == "impairment":
    amount = round_ore(carrying - recoverable)
    room = {unit.key: max(_ZERO, unit.carrying) for unit in units}
  else:
    room = {unit.key: unit.room_to_reverse(day) for unit in units}
    amount = round_ore(min(sum(room.values(), _ZERO), recoverable - carrying))
  if amount <= _NOTHING:
    raise AssetValueAdjustmentBlockedError("no_write_down" if kind == "impairment" else "nothing_to_reverse")
  allocation = allocate_by_weight(amount, [WeightedShare(key, left, left) for key, left in room.items()])

  expense, accumulated = _accounts(asset, kind)
  plan: dict[str, Any] = {
    "asset": asset,
    "fiscal_period": {key: period[key] for key in ("id", "period_start", "period_end")},
    "kind": kind,
    "adjustment_date": day,
    "recoverable_amount": recoverable,
    "carrying_amount_before": carrying,
    "amount": amount,
    "carrying_amount_after": round_ore(carrying - amount if kind == "impairment" else carrying + amount),
    "expense_account": expense,
    "accumulated_account": accumulated,
    "lines": _voucher_lines(asset["name"], kind, amount, expense, accumulated),
  }
  if has_components(asset):
    shares = [(unit, allocation.get(unit.key, _ZERO)) for unit in units]
    plan["components"] = [{"component_id": unit.key, "name": unit.name, "amount": share} for unit, share in shares if share > _NOTHING]
  return plan


def _accounts(asset: Mapping[str, Any], kind: str) -> tuple[str, str]:
  """(expense, accumulated). A reversal goes back through the 12x8 the latest write-down was booked on."""
  accounts = impairment_accounts_for(asset)
  if kind == "impairment":
    return accounts.expense, accounts.accumulated
  impairments = [row for row in effective_adjustments(asset) if row["kind"] == "impairment"]
  latest = max(impairments, key=lambda row: (row["adjustment_date"], row["created_at"]), default=None)
  return accounts.reversal, latest["accumulated_account"] if latest else accounts.accumulated


def _voucher_lines(name: str, kind: str, amount: Decimal, expense: str, accumulated: str) -> list[dict[str, Any]]:
  if kind == "impairment":
    return [
      voucher_line(expense, f"Nedskrivning: {name}", debit=amount),
      voucher_line(accumulated, f"Ackumulerad nedskrivning: {name}", credit=amount),
    ]
  return [
    voucher_line(accumulated, f"Återförd ackumulerad nedskrivning: {name}", debit=amount),
    voucher_line(expense, f"Återföring av nedskrivning: {name}", credit=amount),
  ]
