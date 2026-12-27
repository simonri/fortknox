"""Per-asset depreciation figures for the roll-forward note on anläggningstillgångar (ÅRL 5:8 §), anchored to what was
actually BOOKED (src/lib/bokslut/arsredovisning/asset-note-figures.ts).

The note must reconcile with the balansräkning, which is ledger-driven. Posted `depreciation_schedules` rows are the
source of truth: they carry the exact amounts the engine committed to the journal, and they are also exactly what the
disposal of an asset reverses.

Fallbacks (only when nothing is posted for the relevant span) reuse the booking engine's compute_annual_depreciation,
so the note previews the same amount that WOULD be booked: never a parallel formula. For years before the company's
fiscal periods exist (pre-onboarding assets), synthetic 12-month windows are stepped back from the earliest known
period start; irregular pre-onboarding years are approximated, which the balansräkning tie-out warning surfaces.

An asset split on components at the transition to K3 (K3 35.18, split_asset_at_k3_transition) carries everything
depreciated before the transition in its components' openings: the asset's own opening plus every schedule posted on it
as a whole. Its posted K2 rows stay on the register, so from the transition on they are already in the opening and are
not counted again; a year before the transition sees the plain asset as it was before the split.
"""

from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from api.closing.depreciation_engine import compute_annual_depreciation, opening_depreciation_of
from api.closing.plan_calendar import add_months
from api.money import round_ore

_ZERO = Decimal(0)
_ONE_DAY = timedelta(1)


@dataclass(frozen=True)
class AssetDepreciationFigures:
  # Accumulated depreciation on the books at period start.
  ib_ack: Decimal
  # Depreciation charged during the period (posted schedule, else engine).
  arets_avskrivning: Decimal
  # Accumulated depreciation reversed on in-period disposal.
  avgaende_ack: Decimal


@dataclass(frozen=True)
class PostedScheduleRow:
  asset_id: str
  fiscal_period_id: str
  planned_depreciation: Decimal
  journal_entry_id: str | None


@dataclass(frozen=True)
class PeriodLike:
  id: str
  period_start: str
  period_end: str


@dataclass(frozen=True)
class TransitionSplitOpening:
  """An asset split on components at the transition to K3 (asset_transition_splits)."""

  asset_id: str
  # The transition date: the first day of the first K3 year.
  split_date: str
  # The plain asset before the split.
  original_cost: Decimal
  original_opening: Decimal
  original_opening_date: str | None
  original_salvage: Decimal


def has_component_rows(asset: Mapping[str, Any]) -> bool:
  """Whether the register holds component rows for the asset: only such an asset can have been split."""
  return bool(asset.get("components")) or bool(asset.get("k3_components"))


def note_asset(asset: Mapping[str, Any], split: TransitionSplitOpening | None, period_start: str) -> Mapping[str, Any]:
  """The asset as the note reads it for a period starting `period_start`: before the transition, the plain asset as it
  was before the split (cost, salvage and opening from the split row, no components); from the transition, the split
  asset as registered."""
  if split is None or period_start >= split.split_date:
    return asset
  opening = round_ore(split.original_opening)
  return {
    **asset,
    "k3_components": None,
    "components": [],
    "acquisition_cost": round_ore(split.original_cost),
    "salvage_value": round_ore(split.original_salvage),
    "opening_accumulated_depreciation": opening,
    "opening_depreciation_date": split.original_opening_date if opening > 0 else None,
  }


def _counts_on_top_of_opening(split: TransitionSplitOpening | None, period_start: str, row_period_start: str | None) -> bool:
  """Whether a posted schedule of a period starting `row_period_start` is counted on top of the asset's opening. From
  the transition a split asset's opening already holds every row posted before the transition date, so only rows of
  periods from that date count; a row whose period is unknown cannot be placed and is not counted for a split asset.
  Otherwise every row counts."""
  if split is None or period_start < split.split_date:
    return True
  return row_period_start is not None and row_period_start >= split.split_date


def _fallback_accumulated_before(asset: Mapping[str, Any], current_period_start: str, fiscal_periods: Iterable[PeriodLike]) -> Decimal:
  """Accumulated depreciation at period start for an asset with NO posted prior schedules. Iterates prior years
  chronologically through the engine: real fiscal periods where they exist, synthetic 12-month windows stepped back
  from the earliest known period start for the pre-onboarding years before."""
  prior = sorted((p for p in fiscal_periods if p.period_start < current_period_start), key=lambda p: p.period_start)
  anchor = date.fromisoformat(prior[0].period_start if prior else current_period_start)
  windows: list[dict[str, str]] = []
  window_start, window_end = add_months(anchor, -12), anchor - _ONE_DAY
  while window_end.isoformat() >= asset["acquisition_date"]:
    windows.insert(0, {"period_start": window_start.isoformat(), "period_end": window_end.isoformat()})
    window_start, window_end = add_months(window_start, -12), window_start - _ONE_DAY
  windows.extend({"period_start": p.period_start, "period_end": p.period_end} for p in prior)

  accumulated = _ZERO
  for window in windows:
    if window["period_end"] < asset["acquisition_date"]:
      continue
    accumulated = round_ore(accumulated + compute_annual_depreciation(asset, window, accumulated).amount)
  return accumulated


def compute_asset_note_figures(
  *,
  assets: Iterable[Mapping[str, Any]],
  posted_schedules: Iterable[PostedScheduleRow],
  fiscal_periods: Sequence[PeriodLike],
  current_period_id: str,
  transition_splits: Iterable[TransitionSplitOpening] = (),
) -> dict[str, AssetDepreciationFigures]:
  """Booked-anchored figures by asset id for every asset alive in the period. Assets disposed before the period are
  omitted (the note skips them). `transition_splits` are the assets split on components at the transition to K3."""
  current = next((p for p in fiscal_periods if p.id == current_period_id), None)
  if current is None:
    raise ValueError("Current fiscal period not found in fiscal period list")
  current_window = {"period_start": current.period_start, "period_end": current.period_end}

  period_start_by_id = {p.id: p.period_start for p in fiscal_periods}
  by_asset: defaultdict[str, list[PostedScheduleRow]] = defaultdict(list)
  for row in posted_schedules:
    if row.journal_entry_id is not None:
      by_asset[row.asset_id].append(row)
  split_by_asset = {split.asset_id: split for split in transition_splits}

  figures: dict[str, AssetDepreciationFigures] = {}
  for registered in assets:
    disposed_at = registered.get("disposed_at")
    if disposed_at and disposed_at < current.period_start:
      continue

    split = split_by_asset.get(registered["id"])
    asset = note_asset(registered, split, current.period_start)
    # Rows already in the opening (posted before a K3 transition split) are not counted again.
    rows = [
      row for row in by_asset.get(registered["id"], []) if _counts_on_top_of_opening(split, current.period_start, period_start_by_id.get(row.fiscal_period_id))
    ]
    current_posted = next((row for row in rows if row.fiscal_period_id == current_period_id), None)
    prior_posted = [row for row in rows if (start := period_start_by_id.get(row.fiscal_period_id)) is not None and start < current.period_start]

    # Depreciation booked in a previous system before the asset entered Accounted. It is on the ledger's 12x9 balance
    # but on no schedule row, so it is added to the booked figures here. An opening amount dated inside the current
    # period is treated as on the books at its start (the usual case is a fiscal-year-end date, which lands before the
    # period).
    opening = opening_depreciation_of(asset)
    opening_ack = opening.amount if opening and opening.date <= current.period_end else _ZERO

    # Depreciation booked or planned in Accounted before the period. The engine is fed this alone (its opening-balance
    # path reads the opening amount from the asset itself).
    if prior_posted:
      accounted_ack = round_ore(sum((row.planned_depreciation for row in prior_posted), _ZERO))
    elif asset["acquisition_date"] >= current.period_start:
      accounted_ack = _ZERO
    else:
      accounted_ack = _fallback_accumulated_before(asset, current.period_start, fiscal_periods)
    ib_ack = round_ore(opening_ack + accounted_ack)

    disposed_during_period = disposed_at is not None and current.period_start <= disposed_at <= current.period_end
    avgaende_ack = _ZERO
    if disposed_during_period and rows:
      # Mirror the disposal: the ledger reversed exactly the sum of all posted rows, and the current year's charge is
      # whatever was posted for this period (often nothing).
      arets_avskrivning = current_posted.planned_depreciation if current_posted else _ZERO
      avgaende_ack = round_ore(opening_ack + sum((row.planned_depreciation for row in rows), _ZERO))
    elif disposed_during_period:
      # Nothing ever posted: preview what the engine would have booked so the disposed asset still nets out of the
      # roll-forward.
      arets_avskrivning = compute_annual_depreciation(asset, current_window, accounted_ack).amount
      avgaende_ack = round_ore(ib_ack + arets_avskrivning)
    elif current_posted:
      arets_avskrivning = current_posted.planned_depreciation
    else:
      arets_avskrivning = compute_annual_depreciation(asset, current_window, accounted_ack).amount

    figures[registered["id"]] = AssetDepreciationFigures(ib_ack, round_ore(arets_avskrivning), avgaende_ack)
  return figures
