"""Port of src/lib/bokslut/__tests__/tax-depreciation.test.ts (10 cases) and tax-depreciation-service.test.ts (10): the
year's skattemässiga avskrivning on the pooled inventarier, its population and the chain of years."""

from decimal import Decimal
from typing import Any

import pytest
from api.closing.tax_depreciation import ElectedDeductionError, compute_tax_depreciation, fiscal_period_months
from api.closing.tax_depreciation_election import (
  TaxDepreciationPopulation,
  TaxDepreciationSnapshot,
  build_tax_depreciation_population,
  find_immediate_previous_tax_period,
  resolve_tax_depreciation_opening,
  tax_depreciation_snapshot_matches,
)

type Row = dict[str, Any]


def compute(**overrides: Any) -> Any:
  shared: Row = {"method": "rakenskapsenlig", "opening_tax_value": 100_000, "additions": 0, "disposals": 0, "period_months": 12, "cohorts": []}
  return compute_tax_depreciation(**{**shared, **overrides})


def cohort(label: str, months: int) -> Row:
  return {"label": label, "acquisitionCost": Decimal(100_000), "elapsedMonths": months}


class TestComputeTaxDepreciation:
  def test_calculates_the_pooled_30_percent_main_rule_after_additions_and_disposals(self) -> None:
    result = compute(selected_rule="huvudregel_30", additions=50_000, disposals=20_000)
    assert (result["basis"], result["maximumDeduction"], result["deduction"], result["closingTaxValue"]) == (130_000, 39_000, 39_000, 91_000)

  def test_reduces_only_by_net_disposal_proceeds_and_floors_a_negative_basis_at_zero(self) -> None:
    result = compute(method="restvarde", opening_tax_value=10_000, disposals=12_500)
    assert (result["basis"], result["excessDisposals"], result["deduction"]) == (0, 2_500, 0)

  def test_uses_80_60_40_20_and_0_percent_closing_cohorts_for_the_20_percent_rule(self) -> None:
    cohorts = [cohort(str(index), months) for index, months in enumerate((12, 24, 36, 48, 60))]
    result = compute(selected_rule="kompletteringsregel_20", opening_tax_value=400_000, additions=100_000, cohorts=cohorts)
    assert [row["closingValue"] for row in result["cohorts"]] == [80_000, 60_000, 40_000, 20_000, 0]
    assert (result["closingTaxValue"], result["deduction"]) == (200_000, 300_000)

  def test_lets_the_annual_rakenskapsenlig_election_switch_between_30_and_20_alternatives(self) -> None:
    shared: Row = {"opening_tax_value": 70_000, "additions": 100_000, "cohorts": [cohort("2025", 12)]}
    main = compute(**shared, selected_rule="huvudregel_30")
    complement = compute(**shared, selected_rule="kompletteringsregel_20")
    assert (main["closingTaxValue"], complement["closingTaxValue"]) == (119_000, 80_000)
    assert main["alternatives"] == complement["alternatives"]

  def test_stores_an_elected_deduction_below_the_statutory_maximum_without_changing_the_maximum(self) -> None:
    result = compute(selected_rule="huvudregel_30", elected_deduction=20_000)
    assert (result["maximumDeduction"], result["deduction"], result["closingTaxValue"]) == (30_000, 20_000, 80_000)

  def test_rejects_an_elected_deduction_above_the_statutory_maximum(self) -> None:
    with pytest.raises(ValueError, match="must not exceed the statutory maximum"):
      compute(method="restvarde", elected_deduction=25_001)

  def test_adjusts_30_and_25_percent_proportionally_for_short_and_long_fiscal_periods(self) -> None:
    assert compute(selected_rule="huvudregel_30", period_months=6)["deduction"] == 15_000
    assert compute(method="restvarde", period_months=18)["deduction"] == 37_500

  def test_adjusts_the_20_percent_cohort_rate_for_a_short_fiscal_period(self) -> None:
    result = compute(selected_rule="kompletteringsregel_20", opening_tax_value=0, additions=100_000, period_months=6, cohorts=[cohort("short", 6)])
    assert (result["closingTaxValue"], result["deduction"]) == (90_000, 10_000)

  def test_rejects_a_20_percent_rule_selection_for_rest_value_depreciation(self) -> None:
    with pytest.raises(ValueError, match="only valid for rakenskapsenlig"):
      compute(method="restvarde", selected_rule="kompletteringsregel_20")


def test_fiscal_period_months_counts_calendar_months_inclusively_for_normal_short_and_long_years() -> None:
  assert fiscal_period_months("2025-01-01", "2025-12-31") == 12
  assert fiscal_period_months("2025-07-01", "2025-12-31") == 6
  assert fiscal_period_months("2024-07-01", "2025-12-31") == 18


def asset(**overrides: Any) -> Row:
  cost = Decimal(overrides.pop("acquisition_cost", 100_000))
  return {
    "id": "asset-1",
    "category": "equipment",
    "acquisition_date": "2024-01-01",
    "acquisition_cost": cost,
    "disposed_at": None,
    "disposed_proceeds": None,
    "disposed_proceeds_vat": Decimal(0),
    **overrides,
  }


def period(year: int, *, previous: Row | None = None) -> Row:
  return {
    "id": f"period-{year}",
    "name": str(year),
    "period_start": f"{year}-01-01",
    "period_end": f"{year}-12-31",
    "previous_period_id": previous["id"] if previous else None,
  }


Y2024, Y2025, Y2026 = period(2024), period(2025), period(2026)


def population(assets: list[Row], periods: list[Row]) -> TaxDepreciationPopulation:
  """The pool at the end of the last of the periods."""
  return build_tax_depreciation_population(assets, periods[-1], periods)


def test_builds_a_company_pool_with_net_prior_year_disposals_and_fiscal_year_cohorts() -> None:
  pool = population(
    [
      asset(id="prior-held"),
      asset(id="current-held", category="computer", acquisition_date="2025-11-01", acquisition_cost=50_000),
      asset(id="prior-sold", category="vehicle", disposed_at="2025-06-30", disposed_proceeds=Decimal(125_000), disposed_proceeds_vat=Decimal(25_000)),
      asset(id="current-sold", acquisition_date="2025-02-01", acquisition_cost=30_000, disposed_at="2025-10-01", disposed_proceeds=Decimal(40_000)),
      asset(id="building", category="building", acquisition_cost=200_000),
    ],
    [Y2024, Y2025],
  )
  assert (pool.additions, pool.disposals, pool.period_months) == (50_000, 100_000, 12)
  assert (pool.eligible_asset_count, pool.excluded_asset_count, pool.excluded_categories) == (2, 1, ["building"])
  assert (pool.cohort_history_complete, pool.incomplete_cohort_count) == (True, 0)
  assert pool.cohorts == [
    {"label": "2025", "acquisitionCost": 50_000, "elapsedMonths": 12},
    {"label": "2024", "acquisitionCost": 100_000, "elapsedMonths": 24},
  ]


class TestAssetsTakenOverDuringTheYear:
  def test_reports_the_part_of_the_additions_that_came_in_by_fusion_or_omklassificering_at_registered_cost(self) -> None:
    pool = population(
      [
        asset(id="bought", acquisition_date="2025-03-01", acquisition_cost=40_000),
        asset(id="merged", acquisition_date="2025-07-01", acquisition_type="merger"),
        asset(id="moved-in", acquisition_date="2025-09-01", acquisition_cost=25_000, acquisition_type="reclassification"),
        asset(id="business", acquisition_date="2025-10-01", acquisition_cost=10_000, acquisition_type="business_acquisition"),
      ],
      [Y2024, Y2025],
    )
    # The plan itself is unchanged: every asset acquired in the year is an addition at cost.
    assert (pool.additions, pool.taken_over_additions) == (175_000, 125_000)

  def test_reports_nothing_for_an_asset_taken_over_in_an_earlier_year_outside_the_pool_or_already_sold(self) -> None:
    pool = population(
      [
        asset(id="merged-before", acquisition_date="2024-07-01", acquisition_type="merger"),
        asset(id="merged-building", category="building", acquisition_date="2025-07-01", acquisition_type="merger"),
        asset(id="merged-sold", acquisition_date="2025-02-01", disposed_at="2025-11-01", acquisition_type="merger"),
      ],
      [Y2024, Y2025],
    )
    assert pool.taken_over_additions == 0


class TestFindImmediatePreviousTaxPeriod:
  def test_does_not_skip_an_unsaved_immediate_period_to_reuse_an_older_saved_snapshot(self) -> None:
    saved = {**Y2024, "tax_depreciation_method": "rakenskapsenlig", "tax_depreciation_closing_value": Decimal(70_000)}
    current = period(2026, previous=Y2025)
    assert find_immediate_previous_tax_period(current, [saved, Y2025, current]) == Y2025

  def test_uses_only_a_date_adjacent_fallback_when_the_explicit_chain_is_missing(self) -> None:
    assert find_immediate_previous_tax_period(Y2026, [Y2024, Y2025, Y2026]) == Y2025
    assert find_immediate_previous_tax_period(Y2026, [Y2024, Y2026]) is None

  def test_rejects_a_non_adjacent_explicit_predecessor_link(self) -> None:
    current = period(2026, previous=Y2024)
    assert find_immediate_previous_tax_period(current, [Y2024, current]) is None


def test_does_not_invent_elapsed_months_when_an_acquisition_period_is_missing() -> None:
  pool = population([asset(acquisition_date="2024-06-01")], [Y2026])
  assert (pool.cohorts, pool.cohort_history_complete, pool.incomplete_cohort_count) == ([], False, 1)


SNAPSHOT: TaxDepreciationSnapshot = {
  "method": "rakenskapsenlig",
  "selectedRule": "huvudregel_30",
  "openingTaxValue": Decimal(70_000),
  "basis": Decimal(70_000),
  "deduction": Decimal(20_000),
  "closingTaxValue": Decimal(50_000),
  "calculation": None,
}


class TestOpeningContinuity:
  def test_keeps_the_immediate_previous_closing_authoritative_after_the_current_year_is_saved(self) -> None:
    previous: Any = {**SNAPSHOT, "openingTaxValue": Decimal(100_000), "deduction": Decimal(30_000), "closingTaxValue": Decimal(70_000)}
    assert resolve_tax_depreciation_opening(SNAPSHOT, previous, True) == (70_000, "previous_period")

  def test_marks_a_saved_successor_stale_when_the_previous_closing_value_changes(self) -> None:
    changed: Any = {**SNAPSHOT, "closingTaxValue": Decimal(65_000)}
    opening, _ = resolve_tax_depreciation_opening(SNAPSHOT, changed, True)
    assert opening == 65_000
    # The saved 20 000 kr election exceeds the new statutory maximum (30% of 65 000 = 19 500), so recomputing with it is
    # refused, and the statutory recomputation no longer matches the snapshot: that is what flags it as stale.
    with pytest.raises(ElectedDeductionError, match="electedDeduction"):
      compute(selected_rule="huvudregel_30", opening_tax_value=opening, elected_deduction=SNAPSHOT["deduction"])
    assert not tax_depreciation_snapshot_matches(SNAPSHOT, compute(selected_rule="huvudregel_30", opening_tax_value=opening))

  def test_blocks_a_saved_current_year_when_its_immediate_predecessor_has_no_snapshot(self) -> None:
    assert resolve_tax_depreciation_opening(SNAPSHOT, None, True) == (None, "previous_period_required")
