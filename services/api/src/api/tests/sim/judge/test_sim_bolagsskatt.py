"""Port of tests/sim/bolagsskatt.sim.test.ts: the tax proposal of each closed year against the answer key, the declaration
and the årsredovisning: three readings of one result. The stock count and the depreciation are booked as year_end vouchers
and stand in the key's result like any other line, so a proposal that left one out cannot agree with it.

The non-deductible representation is added back before the cap and the tax (IL 30 kap. 5 §: the cap is 25 % of the
överskott before the avsättning)."""

import math
from decimal import Decimal
from typing import Any

import pytest
from api.money import js_math_round
from api.tests.sim.doors import Answer
from api.tests.sim.judge.readings import CLOSED_YEARS, KEY, STATE, assert_kronor, assert_ore, call, report_of

pytestmark = [pytest.mark.asyncio, pytest.mark.parametrize("year", CLOSED_YEARS)]


async def proposal(year: int) -> Answer:
  return await call("gnubok_propose_dispositioner", fiscal_period_id=STATE.fiscal_periods[year])


async def test_starts_from_the_result_the_key_gives(year: int) -> None:
  assert float((await proposal(year))["netResultBefore"]) == float(KEY.years[year].result_before_tax)


async def test_agrees_with_the_declaration_and_the_arsredovisning(year: int) -> None:
  net_result_before = (await proposal(year))["netResultBefore"]
  ink2s = (await call("gnubok_get_ink2_declaration", period_id=STATE.fiscal_periods[year]))["ink2s"]
  [before_tax] = [row for row in (await report_of(year))["resultatrakning"] if row["label"] == "Resultat före skatt"]
  assert_kronor(ink2s["7650"] + ink2s["7651"] - ink2s["7750"], net_result_before)
  assert_kronor(before_tax["current"], net_result_before)


async def test_caps_the_periodiseringsfond_at_25_percent_of_it_and_taxes_what_is_left(year: int) -> None:
  figures = KEY.years[year]
  proposals: dict[str, dict[str, Any]] = {item["kind"]: item for item in (await proposal(year))["proposals"]}
  # The överavskrivning the same proposal offers comes off the result first.
  excess = proposals.get("overavskrivningar")
  after_depreciation = figures.result_before_tax - (Decimal(str(excess["signedAmount"])) if excess else 0)
  surplus = after_depreciation + figures.non_deductible_costs
  avsattning = math.floor(math.floor(surplus) * Decimal("0.25"))
  tax = proposals["bolagsskatt"]
  assert proposals["periodiseringsfond_avsattning"]["amount"] == avsattning
  assert_ore(tax["computation"]["resultBeforeTax"], after_depreciation - avsattning)
  assert float(tax["computation"]["nonDeductibleExpenses"]) == float(figures.non_deductible_costs)
  assert tax["amount"] == js_math_round(math.floor((surplus - avsattning) / 10) * 10 * 0.206)
