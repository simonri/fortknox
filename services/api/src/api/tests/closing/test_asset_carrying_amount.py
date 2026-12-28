"""The carrying amount at a balansdag, K3 29.14 (src/lib/bokslut/assets/__tests__/carrying-amount.test.ts): a plain asset from
its asset-level history, a component asset per component on the books that day, so a replaced component and a K3 transition
split (history in the openings) are never counted twice."""

from decimal import Decimal

from api.closing.asset_carrying_amount import carrying_amount_at
from api.tests.closing.building_assets import building, component, impairment

_ZERO = Decimal(0)


def test_takes_a_plain_asset_as_cost_less_opening_posted_depreciation_and_write_down() -> None:
  plain = building(
    opening_accumulated_depreciation=Decimal(50_000),
    opening_depreciation_date="2021-12-31",
    value_adjustments=[impairment(30_000, "2025-12-31"), impairment(99_000, "2026-12-31")],
  )
  assert carrying_amount_at(plain, "2025-12-31", posted=Decimal(80_000), by_component={}) == 840_000


def test_sums_a_component_asset_per_component_and_ignores_the_asset_level_total() -> None:
  # A K3 transition split: the history before it is in the openings.
  split = building(
    components=[
      component("stomme", 700_000, opening_accumulated_depreciation=Decimal(84_000), opening_depreciation_date="2025-12-31"),
      component("tak", 300_000, opening_accumulated_depreciation=Decimal(36_000), opening_depreciation_date="2025-12-31"),
    ]
  )
  charged = {"stomme": Decimal(7_000), "tak": Decimal(10_000)}
  # The plain years before the split total 120 000; they must not count again.
  assert carrying_amount_at(split, "2026-12-31", posted=Decimal(137_000), by_component=charged) == 863_000


def test_leaves_out_a_component_derecognised_by_the_day_and_one_acquired_after_it() -> None:
  replaced = building(
    components=[
      component("stomme", 700_000),
      component("gammalt tak", 300_000, derecognised_at="2026-06-30"),
      component("nytt tak", 400_000, acquisition_date="2026-07-01"),
    ],
    value_adjustments=[impairment(20_000, "2026-12-31", "stomme")],
  )
  assert carrying_amount_at(replaced, "2026-06-30", posted=_ZERO, by_component={}) == 700_000
  assert carrying_amount_at(replaced, "2026-12-31", posted=_ZERO, by_component={}) == 1_080_000
