"""src/lib/bokslut/assets/__tests__/component-depreciation.test.ts."""

from dataclasses import replace
from decimal import Decimal
from typing import Any

from api.closing.asset_k3_components import allocate_opening_to_components
from api.closing.component_depreciation import (
  ComponentHistoryBefore,
  DepreciationUnit,
  PlanOpening,
  components_of,
  compute_component_depreciation,
  compute_unit_charge,
  history_complete_from,
)

type Row = dict[str, Any]


def year(y: int) -> Row:
  return {"id": f"fp-{y}", "period_start": f"{y}-01-01", "period_end": f"{y}-12-31"}


UNIT = DepreciationUnit(
  key="c-1",
  name="Tak",
  cost=Decimal(120_000),
  salvage=Decimal(0),
  useful_life_months=120,
  start_date="2020-01-01",
  opening=None,
  posted_before=Decimal(0),
  written_down_before=Decimal(0),
  revalued_before=Decimal(0),
  end_date=None,
  history_complete=True,
)


def row(key: str, **overrides: Any) -> Row:
  return {
    "id": key,
    "asset_id": "a",
    "name": "Tak",
    "cost": Decimal("120000.00"),
    "useful_life_months": 120,
    "salvage_value": Decimal("0.00"),
    "acquisition_date": "2020-01-01",
    "depreciation_start_date": None,
    "opening_accumulated_depreciation": Decimal("0.00"),
    "opening_depreciation_date": None,
    "derecognised_at": None,
    "sort_order": 0,
    "created_at": "2020-01-01T00:00:00Z",
    **overrides,
  }


def asset(*components: Row) -> Row:
  return {"acquisition_date": "2020-01-01", "k3_components": None, "components": list(components), "disposed_at": None}


class TestTheStraightLinePlan:
  def test_charges_cost_less_salvage_over_the_life_a_full_year_at_a_time(self) -> None:
    charge = compute_unit_charge(UNIT, year(2020))
    assert (charge.amount, charge.pro_rated) == (12_000, False)
    assert compute_unit_charge(replace(UNIT, salvage=Decimal(24_000)), year(2020)).amount == 9_600

  def test_a_component_that_is_not_depreciated_is_never_charged(self) -> None:
    charge = compute_unit_charge(replace(UNIT, useful_life_months=None), year(2025))
    assert (charge.amount, charge.pro_rated) == (0, False)

  def test_starts_when_the_component_can_be_used_not_at_acquisition(self) -> None:
    charge = compute_unit_charge(replace(UNIT, start_date="2025-07-01"), year(2025))
    # K3 17.18: 184 of 365 days of a 12 000 kr year.
    assert (charge.amount, charge.pro_rated) == (6_049, True)


class TestProspectiveFromThePostedHistory:
  def test_spreads_what_is_left_over_the_remaining_life_after_a_shortened_life(self) -> None:
    # K3 10.9. Posted 2020-2022 on a 10-year life (36 000), then the life is cut to 5 years in total: 84 000 left over
    # the 24 months to 2024-12-31.
    changed = replace(UNIT, useful_life_months=60, posted_before=Decimal(36_000))
    assert compute_unit_charge(changed, year(2023)).amount == 42_000
    # The last year takes exactly what is left.
    assert compute_unit_charge(replace(changed, posted_before=Decimal(78_000)), year(2024)).amount == 42_000

  def test_reproduces_the_straight_line_when_nothing_changed(self) -> None:
    assert compute_unit_charge(replace(UNIT, posted_before=Decimal(36_000)), year(2023)).amount == 12_000

  def test_trues_up_the_last_year_to_the_ore(self) -> None:
    odd = replace(UNIT, cost=Decimal("10000.5"), useful_life_months=24, start_date="2024-01-01", posted_before=Decimal(5_000))
    assert compute_unit_charge(odd, year(2025)).amount == Decimal("5000.5")

  def test_with_an_incomplete_history_keeps_the_straight_line_charge_instead_of_catching_up(self) -> None:
    # Nothing posted for 2020-2024 (booked elsewhere): 12 000, not 120 000 / 60 months.
    assert compute_unit_charge(replace(UNIT, history_complete=False), year(2025)).amount == 12_000

  def test_continues_an_opening_balance_per_component_over_the_remaining_life(self) -> None:
    opened = replace(UNIT, opening=PlanOpening(Decimal(30_000), "2022-12-31"))
    # 90 000 left over the 84 months from 2023-01-01.
    assert compute_unit_charge(opened, year(2023)).amount == 12_857

  def test_stops_at_the_disposal_date(self) -> None:
    charge = compute_unit_charge(replace(UNIT, end_date="2025-06-30", posted_before=Decimal(60_000)), year(2025))
    assert (charge.amount, charge.pro_rated) == (5_951, True)


class TestComputeComponentDepreciation:
  def test_splits_the_year_per_active_component_summing_exactly(self) -> None:
    components = [
      row("tak"),
      row("stomme", name="Stomme", cost=Decimal(600_000), useful_life_months=600, sort_order=1),
      row("mark", name="Mark", cost=Decimal(200_000), useful_life_months=None, sort_order=2),
    ]
    history = ComponentHistoryBefore(posted={"tak": Decimal(12_000), "stomme": Decimal(12_000)}, is_complete=lambda _anchor: True)
    result = compute_component_depreciation(asset(*components), year(2021), history)
    assert [(c.component_id, c.amount) for c in result.per_component] == [("tak", 12_000), ("stomme", 12_000), ("mark", 0)]
    assert result.amount == 24_000

  def test_leaves_out_a_component_derecognised_in_the_year(self) -> None:
    # Its charge was on the replacement voucher.
    old = row("tak", derecognised_at="2021-06-30", derecognition_journal_entry_id="je")
    new = row("nytt", acquisition_date="2021-06-30", cost=Decimal(150_000), useful_life_months=300, replaces_component_id="tak", sort_order=1)
    result = compute_component_depreciation(asset(old, new), year(2021))
    assert [c.component_id for c in result.per_component] == ["nytt"]

  def test_reads_the_projection_when_the_register_rows_were_not_loaded(self) -> None:
    components = [{"component_id": "x", "name": "Tak", "cost": 60_000, "useful_life_months": 60}]
    projected = {"acquisition_date": "2025-01-01", "disposed_at": None, "k3_components": components}
    assert components_of(projected)[0].id == "x"
    assert compute_component_depreciation(projected, year(2025)).amount == 12_000


class TestHistoryCompleteFrom:
  PERIODS = (year(2023), year(2024), year(2025))

  def test_is_whole_when_every_year_from_the_anchor_is_posted(self) -> None:
    assert history_complete_from("2023-03-01", "2025-01-01", self.PERIODS, {"fp-2023", "fp-2024"})

  def test_is_not_whole_with_a_year_missing_or_the_anchor_before_the_first_fiscal_year(self) -> None:
    assert not history_complete_from("2023-03-01", "2025-01-01", self.PERIODS, {"fp-2024"})
    assert not history_complete_from("2020-01-01", "2025-01-01", self.PERIODS, {"fp-2023", "fp-2024"})

  def test_is_whole_when_the_anchor_falls_in_the_period_itself(self) -> None:
    assert history_complete_from("2025-04-01", "2025-01-01", self.PERIODS, set())


class TestAllocateOpeningToComponents:
  def test_splits_by_how_much_of_each_life_had_passed_sums_exactly_and_gives_mark_nothing(self) -> None:
    components = [
      {"name": "Tak", "cost": 120_000, "useful_life_months": 120},
      {"name": "Stomme", "cost": 600_000, "useful_life_months": 600},
      {"name": "Mark", "cost": 280_000, "useful_life_months": None},
    ]
    split = allocate_opening_to_components(components, Decimal("49999.99"), "2024-12-31", "2020-01-01")
    # Five years in: Tak 60 000 and Stomme 60 000 by their own plans, so half each, the öre of rounding on one of them.
    roof, frame, land = (component["opening_accumulated_depreciation"] for component in split)
    assert abs(roof - 25_000) <= Decimal("0.01")
    assert abs(frame - 25_000) <= Decimal("0.01")
    assert land == 0
    assert roof + frame == Decimal("49999.99")
    assert split[0]["opening_depreciation_date"] == "2024-12-31"
    assert split[2]["opening_depreciation_date"] is None

  def test_caps_a_component_at_its_depreciable_base_and_moves_the_rest_on(self) -> None:
    components = [{"name": "Kort", "cost": 10_000, "useful_life_months": 12}, {"name": "Lång", "cost": 90_000, "useful_life_months": 1200}]
    split = allocate_opening_to_components(components, 20_000, "2024-12-31", "2020-01-01")
    assert [component["opening_accumulated_depreciation"] for component in split] == [10_000, 10_000]
