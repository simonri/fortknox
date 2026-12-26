"""Tax depreciation on buildings and markanläggningar (IL 19 kap. 5-5 a §§, 20 kap. 5 §) and INK2S 4.9
(src/lib/bokslut/assets/__tests__/building-tax.test.ts): straight-line on the acquisition value from completion or
acquisition, pro rata the first year, the primäravdrag for a new hyreshus, never past the basis, mark never; the book charge
added back and the tax plan deducted."""

from decimal import Decimal
from typing import Any

from api.closing.asset_tax_plan import TaxPlan, building_tax_adjustment, tax_depreciation_for_year, tax_plan_for_year, tax_plan_of, tax_value_at
from api.tests.closing.building_assets import building, component


def year(number: int) -> dict[str, str]:
  return {"period_start": f"{number}-01-01", "period_end": f"{number}-12-31"}


def plan_of(**overrides: Any) -> TaxPlan:
  plan = tax_plan_of(building(**overrides))
  assert plan is not None
  return plan


class TestTheTaxPlan:
  def test_needs_a_rate_never_applies_to_mark_and_leaves_a_mark_component_out_of_the_basis(self) -> None:
    assert tax_plan_of(building(tax_depreciation_rate=None)) is None
    assert tax_plan_of(building(category="land")) is None
    assert plan_of(components=[component("stomme", 700_000, 1200), component("mark", 300_000, None)]).basis == 700_000

  def test_deducts_the_rate_a_year_pro_rata_in_the_first_year_never_past_the_basis(self) -> None:
    assert tax_depreciation_for_year(plan_of(), year(2026)) == 20_000
    assert tax_depreciation_for_year(plan_of(acquisition_date="2026-07-01"), year(2026)) == 10_000
    # 49 years at 2 % leave 20 000; the 50th year takes it, the 51st nothing.
    nearly_done = plan_of(acquisition_date="1977-01-01")
    assert tax_depreciation_for_year(nearly_done, year(2026)) == 20_000
    assert tax_depreciation_for_year(nearly_done, year(2027)) == 0
    # At 3 % the 34th year has 10 000 left.
    assert tax_depreciation_for_year(plan_of(acquisition_date="1993-01-01", tax_depreciation_rate=Decimal(3)), year(2026)) == 10_000

  def test_adds_the_primaravdrag_for_six_years_from_completion(self) -> None:
    hyreshus = plan_of(acquisition_date="2022-01-01", tax_primary_allowance=True)
    # Year five of six: 2 % plan and 2 % primäravdrag. Year seven: the plan alone.
    assert tax_depreciation_for_year(hyreshus, year(2026)) == 40_000
    assert tax_depreciation_for_year(hyreshus, year(2028)) == 20_000

  def test_gives_the_tax_value_at_a_balansdag(self) -> None:
    # 2020-2026: seven years at 2 %.
    assert tax_value_at(plan_of(), "2026-12-31") == 860_000


class TestInk2s49:
  def test_adds_the_book_charge_back_and_deducts_the_tax_plan_filed_net(self) -> None:
    assert building_tax_adjustment([(building(), Decimal(30_000))], year(2026)) == {
      "net": 10_000,
      "lines": [{"asset_id": "b-1", "name": "Kontorshus", "book": 30_000, "tax": 20_000}],
      "warnings": [],
    }

  def test_adds_a_write_down_of_mark_back_and_warns_instead_of_adjusting_without_a_tax_plan(self) -> None:
    land = building(id="m-1", name="Tomt", category="land", tax_depreciation_rate=None)
    unplanned = building(id="b-2", name="Lager", tax_depreciation_rate=None)
    adjustment = building_tax_adjustment([(land, Decimal(50_000)), (unplanned, Decimal(25_000))], year(2026))
    assert adjustment["net"] == 50_000
    (warning,) = adjustment["warnings"]
    assert "Lager" in warning

  def test_applies_a_plan_only_to_the_years_it_reaches(self) -> None:
    """A plan stated after 2025 was closed reaches 2026 on, never 2025: 2025's INK2 was declared without it and may not
    move."""
    planned = building(tax_plan_applies_from="2026-01-01")
    declared = building_tax_adjustment([(planned, Decimal(30_000))], year(2025))
    assert declared["net"] == 0
    assert declared["lines"] == [{"asset_id": "b-1", "name": "Kontorshus", "book": 30_000, "tax": None}]
    assert building_tax_adjustment([(planned, Decimal(30_000))], year(2026))["net"] == 10_000
    assert tax_plan_for_year(planned, "2025-01-01") is None
    assert tax_plan_for_year(planned, "2026-01-01") is not None

  def test_leaves_machinery_out(self) -> None:
    machine = building(category="machinery", tax_depreciation_rate=None)
    assert building_tax_adjustment([(machine, Decimal(10_000))], year(2026)) == {"net": 0, "lines": [], "warnings": []}
