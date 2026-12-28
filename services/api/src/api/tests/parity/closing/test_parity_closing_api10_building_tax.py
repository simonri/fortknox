"""Golden parity of a building's tax plan, INK2S 4.9 and the register's carrying amount at a day (recorded by
docs/port/tools/parity/record_closing_api10_building_tax.py)."""

from decimal import Decimal
from typing import Any

from api.closing.asset_carrying_amount import carrying_amount_at
from api.closing.asset_tax_plan import building_tax_adjustment, tax_depreciation_before, tax_depreciation_for_year, tax_plan_for_year, tax_value_at
from api.tests.parity.closing.test_parity_closing_api03_assets import _check

type Row = dict[str, Any]


def test_the_tax_plan() -> None:
  def plan(asset: Row, period: Row) -> Row | None:
    held = tax_plan_for_year(asset, period["period_start"])
    return held and {
      "basis": held.basis,
      "rate": held.rate,
      "from": held.start,
      "primary_allowance": held.primary_allowance,
      "until": held.until,
      "before": tax_depreciation_before(held, period["period_start"]),
      "year": tax_depreciation_for_year(held, period),
      "value": tax_value_at(held, period["period_end"]),
    }

  results = _check("building_tax_plan", plan)
  assert sum(result is not None for result in results) > 1500


def test_ink2s_4_9() -> None:
  results = _check("building_tax_adjustment", lambda inputs, period: building_tax_adjustment([(row["asset"], Decimal(row["book"])) for row in inputs], period))
  assert sum(bool(result["warnings"]) for result in results) > 100


def test_the_carrying_amount() -> None:
  results = _check("carrying_amount", lambda asset, day, total, charged: carrying_amount_at(asset, day, posted=Decimal(total), by_component=charged))
  assert len({*results}) > 1000
