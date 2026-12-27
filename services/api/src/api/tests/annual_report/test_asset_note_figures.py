"""src/lib/bokslut/arsredovisning/__tests__/asset-note-figures.test.ts."""

from collections.abc import Sequence
from decimal import Decimal
from typing import Any

import pytest
from api.annual_report.asset_note_figures import (
  AssetDepreciationFigures,
  PeriodLike,
  PostedScheduleRow,
  TransitionSplitOpening,
  compute_asset_note_figures,
  note_asset,
)

type Row = dict[str, Any]

ALL_PERIODS = [PeriodLike(f"fp{year}", f"{year}-01-01", f"{year}-12-31") for year in (2023, 2024, 2025)]
FP2025 = ALL_PERIODS[2:]


def make_asset(**overrides: Any) -> Row:
  return {
    "id": "asset-1",
    "name": "Testinventarie",
    "category": "equipment",
    "acquisition_date": "2024-01-01",
    "acquisition_cost": Decimal(146_000),
    "salvage_value": Decimal(0),
    "useful_life_months": 60,
    "depreciation_method": "linear",
    "disposed_at": None,
    "k3_components": None,
    **overrides,
  }


def posted(period_id: str, amount: int | str) -> PostedScheduleRow:
  return PostedScheduleRow("asset-1", period_id, Decimal(amount), f"je-{period_id}")


def figures(ib_ack: int, arets_avskrivning: int, avgaende_ack: int = 0) -> AssetDepreciationFigures:
  return AssetDepreciationFigures(Decimal(ib_ack), Decimal(arets_avskrivning), Decimal(avgaende_ack))


def figures_for(
  asset: Row,
  schedules: Sequence[PostedScheduleRow],
  periods: Sequence[PeriodLike] = ALL_PERIODS,
  current: str = "fp2025",
  splits: Sequence[TransitionSplitOpening] = (),
) -> AssetDepreciationFigures | None:
  return compute_asset_note_figures(
    assets=[asset], posted_schedules=schedules, fiscal_periods=periods, current_period_id=current, transition_splits=splits
  ).get("asset-1")


class TestComputeAssetNoteFigures:
  def test_uses_posted_schedule_amounts_verbatim(self) -> None:
    # 146 000 kr over 60 months books 29 200 a year; a day-count formula gave 29 180, the 20 kr drift of the note.
    schedules = [posted("fp2024", 29_200), posted("fp2025", 29_200)]
    assert figures_for(make_asset(), schedules) == figures(29_200, 29_200)

  def test_falls_back_to_the_booking_engine_for_the_current_year_when_nothing_is_posted(self) -> None:
    assert figures_for(make_asset(), [posted("fp2024", 29_200)]) == figures(29_200, 29_200)

  def test_iterates_synthetic_prior_years_through_the_engine_for_pre_onboarding_assets(self) -> None:
    assert figures_for(make_asset(acquisition_date="2023-01-01"), [], FP2025) == figures(58_400, 29_200)

  def test_caps_the_engine_iterated_fallback_at_the_depreciable_base_after_useful_life(self) -> None:
    assert figures_for(make_asset(acquisition_date="2010-01-01"), [], FP2025) == figures(146_000, 0)

  def test_sums_k3_component_depreciation_via_the_engine_fallback(self) -> None:
    components = [{"name": "Stomme", "cost": 80_000, "useful_life_months": 120}, {"name": "Tak", "cost": 20_000, "useful_life_months": 60, "salvage_value": 0}]
    asset = make_asset(acquisition_date="2025-01-01", acquisition_cost=Decimal(100_000), k3_components=components)
    # round(80000 * 12/120) + round(20000 * 12/60) = 8 000 + 4 000
    assert figures_for(asset, []) == figures(0, 12_000)

  def test_ignores_draft_schedules_everywhere(self) -> None:
    drafts = [PostedScheduleRow("asset-1", period, Decimal(999), None) for period in ("fp2024", "fp2025")]
    assert figures_for(make_asset(), drafts) == figures(29_200, 29_200)

  def test_mirrors_dispose_asset_for_in_period_disposals(self) -> None:
    asset = make_asset(acquisition_date="2023-01-01", disposed_at="2025-06-30", disposed_proceeds=Decimal(10_000))
    # The disposal reversed 58 400; no current-year charge was booked, so the note must not invent one.
    assert figures_for(asset, [posted("fp2023", 29_200), posted("fp2024", 29_200)]) == figures(58_400, 0, 58_400)

  def test_includes_a_posted_current_year_row_in_the_disposal_reversal_so_the_asset_nets_to_zero(self) -> None:
    asset = make_asset(acquisition_date="2023-01-01", disposed_at="2025-06-30", disposed_proceeds=Decimal(10_000))
    found = figures_for(asset, [posted(period, 29_200) for period in ("fp2023", "fp2024", "fp2025")])
    assert found == figures(58_400, 29_200, 87_600)
    assert found.ib_ack + found.arets_avskrivning - found.avgaende_ack == 0

  def test_previews_engine_amounts_for_disposals_with_no_posted_schedules_at_all(self) -> None:
    asset = make_asset(acquisition_date="2023-01-01", disposed_at="2025-06-30", disposed_proceeds=Decimal(10_000))
    # Two full engine years, then clamped at the disposal date: round(29200 * 181/365).
    assert figures_for(asset, []) == figures(58_400, 14_480, 72_880)

  def test_reads_numeric_amounts_with_their_scale(self) -> None:
    assert figures_for(make_asset(), [posted("fp2024", "29200.00"), posted("fp2025", "29200.00")]) == figures(29_200, 29_200)

  def test_omits_assets_disposed_before_the_period(self) -> None:
    asset = make_asset(acquisition_date="2023-01-01", disposed_at="2024-12-31", disposed_proceeds=Decimal(0))
    assert figures_for(asset, []) is None

  def test_refuses_a_current_period_missing_from_the_period_list(self) -> None:
    with pytest.raises(ValueError, match="Current fiscal period not found"):
      figures_for(make_asset(), [], ALL_PERIODS[1:2])


def _component(key: str, cost: int, opening: int, life: int) -> Row:
  return {
    "id": key,
    "asset_id": "asset-1",
    "name": key,
    "cost": Decimal(cost),
    "salvage_value": Decimal(0),
    "useful_life_months": life,
    "acquisition_date": "2023-01-01",
    "depreciation_start_date": "2023-01-01",
    "opening_accumulated_depreciation": Decimal(opening),
    "opening_depreciation_date": "2024-12-31",
    "derecognised_at": None,
    "sort_order": 0 if key == "stomme" else 1,
    "created_at": "2025-01-01T00:00:00Z",
  }


class TestAnAssetSplitOnComponentsAtTheTransitionToK3:
  """K3 35.18. Bought 2023-01-01 for 146 000, 29 200 a year booked under K2 in 2023 and 2024. Split at the transition
  2025-01-01: the 58 400 carried is in the components' openings (and the asset's projection of them), dated the day
  before; the 2023 and 2024 rows stay on the register."""

  SPLIT = TransitionSplitOpening("asset-1", "2025-01-01", Decimal(146_000), Decimal(0), None, Decimal(0))
  K2_ROWS = (posted("fp2023", 29_200), posted("fp2024", 29_200))
  FIRST_K3_YEAR = posted("fp2025", 15_407)

  @staticmethod
  def _asset(**overrides: Any) -> Row:
    opening = {"opening_accumulated_depreciation": Decimal(58_400), "opening_depreciation_date": "2024-12-31"}
    projected = [("stomme", 116_800, 120), ("motor", 29_200, 36)]
    components = [_component("stomme", 116_800, 46_720, 120), _component("motor", 29_200, 11_680, 36)]
    k3 = [{"component_id": key, "name": key, "cost": cost, "useful_life_months": life, "salvage_value": 0} for key, cost, life in projected]
    return make_asset(acquisition_date="2023-01-01", **opening, components=components, k3_components=k3) | overrides

  def _figures(self, schedules: Sequence[PostedScheduleRow], current: str = "fp2025", **overrides: Any) -> AssetDepreciationFigures | None:
    return figures_for(self._asset(**overrides), schedules, current=current, splits=[self.SPLIT])

  def test_counts_the_k2_depreciation_carried_into_the_components_once_in_the_first_k3_year(self) -> None:
    assert self._figures([*self.K2_ROWS, self.FIRST_K3_YEAR]) == figures(58_400, 15_407)

  def test_without_the_split_rows_the_old_double_count_would_have_read_116_800(self) -> None:
    found = figures_for(self._asset(), [*self.K2_ROWS, self.FIRST_K3_YEAR])
    assert found is not None
    assert found.ib_ack == 116_800

  def test_previews_the_first_k3_year_from_the_components_when_nothing_is_posted_yet(self) -> None:
    # round(70 080 * 12/96) + round(17 520 * 12/12) = 8 760 + 17 520
    assert self._figures(self.K2_ROWS) == figures(58_400, 26_280)

  def test_reads_a_year_before_the_transition_as_the_plain_asset_it_was_then(self) -> None:
    assert self._figures([*self.K2_ROWS, self.FIRST_K3_YEAR], "fp2024") == figures(29_200, 29_200)

  def test_keeps_an_imported_opening_from_before_the_split_for_the_years_before_it(self) -> None:
    split = TransitionSplitOpening("asset-1", "2025-01-01", Decimal(146_000), Decimal(10_000), "2022-12-31", Decimal(0))
    asset = self._asset(opening_accumulated_depreciation=Decimal(68_400))
    assert figures_for(asset, self.K2_ROWS, current="fp2024", splits=[split]) == figures(39_200, 29_200)

  def test_does_not_count_a_row_whose_period_it_cannot_place_on_top_of_the_carried_opening(self) -> None:
    assert self._figures([*self.K2_ROWS, posted("fp-unknown", 29_200), self.FIRST_K3_YEAR]) == figures(58_400, 15_407)

  def test_reads_the_plain_asset_of_a_year_before_the_transition_with_its_cost_from_before_the_split(self) -> None:
    # A component added after the split raised the registered cost.
    asset = self._asset(acquisition_cost=Decimal(176_000))
    split = TransitionSplitOpening("asset-1", "2025-01-01", Decimal(146_000), Decimal(0), None, Decimal(1_000))
    before = note_asset(asset, split, "2024-01-01")
    assert (before["acquisition_cost"], before["salvage_value"]) == (146_000, 1_000)
    assert (before["k3_components"], list(before["components"])) == (None, [])
    assert (before["opening_accumulated_depreciation"], before["opening_depreciation_date"]) == (0, None)
    assert note_asset(asset, self.SPLIT, "2025-01-01") is asset
    assert note_asset(asset, None, "2024-01-01") is asset

  def test_reverses_the_opening_and_the_k3_rows_on_a_disposal_after_the_transition_the_k2_rows_once(self) -> None:
    found = self._figures([*self.K2_ROWS, posted("fp2025", 7_700)], disposed_at="2025-06-30", disposed_proceeds=Decimal(0))
    assert found == figures(58_400, 7_700, 66_100)
    assert found.ib_ack + found.arets_avskrivning - found.avgaende_ack == 0
