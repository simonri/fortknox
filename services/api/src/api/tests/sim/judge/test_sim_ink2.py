"""Port of tests/sim/ink2.sim.test.ts: the INK2 of each closed year against the answer key. The declaration carries whole
kronor with the öre dropped, so a field may sit one krona from the key."""

import re

import pytest
from api.tests.sim.doors import Answer
from api.tests.sim.judge.readings import CLOSED_YEARS, KEY, STATE, assert_kronor, call

pytestmark = [pytest.mark.asyncio, pytest.mark.parametrize("year", CLOSED_YEARS)]


async def declaration(year: int) -> Answer:
  return await call("gnubok_get_ink2_declaration", period_id=STATE.fiscal_periods[year])


async def test_carries_the_statements_in_the_rakenskapsschema(year: int) -> None:
  figures = KEY.years[year]
  ink2r = (await declaration(year))["ink2r"]
  assert_kronor(ink2r["7215"], figures.tangible_assets)
  assert_kronor(ink2r["7243"], figures.stock)
  assert_kronor(ink2r["7251"], figures.receivables)
  assert_kronor(ink2r["7281"], figures.cash)
  assert_kronor(ink2r["7301"], figures.share_capital)
  assert_kronor(ink2r["7302"], figures.retained_earnings + figures.result)
  assert_kronor(ink2r["7365"], figures.supplier_payables)
  assert_kronor(ink2r["7368"], figures.corporate_tax_liability + figures.pension_tax_liability)
  assert_kronor(ink2r["7369"], figures.vat_liability + figures.payroll_liabilities)
  assert_kronor(ink2r["7370"], figures.accrued_vacation)
  assert_kronor(ink2r["7410"], figures.revenue)
  assert_kronor(ink2r["7512"], figures.stock_change)
  assert_kronor(ink2r["7513"], figures.external_costs)
  assert_kronor(ink2r["7514"], figures.personnel_costs)
  assert_kronor(ink2r["7515"], figures.depreciation)
  assert_kronor(ink2r["7528"], figures.corporate_tax)
  assert_kronor(ink2r["7450"], figures.result)


async def test_starts_the_tax_adjustments_from_the_result_and_the_booked_tax(year: int) -> None:
  ink2s = (await declaration(year))["ink2s"]
  assert_kronor(ink2s["7650"], KEY.years[year].result)
  assert_kronor(ink2s["7651"], KEY.years[year].corporate_tax)


async def test_adds_back_the_representation_that_gives_no_deduction(year: int) -> None:
  """4.3c. The meal representation is booked on 6072, which crm#1681 added to the accounts INK2S 4.3c adds back."""
  assert float((await declaration(year))["ink2s"]["7653"]) == float(KEY.years[year].non_deductible_costs)


async def test_declares_the_tjanstepension_premiums_as_the_underlag_for_sarskild_loneskatt(year: int) -> None:
  answer = await declaration(year)
  assert float(answer["ink2"]["7132"]) == float(KEY.years[year].pension_costs)
  assert answer["ink2"]["7133"] == 0
  assert not re.search(r"punkt 1\.4", " ".join(answer["warnings"]))


async def test_declares_the_overskott_the_tax_was_paid_on(year: int) -> None:
  figures = KEY.years[year]
  assert_kronor((await declaration(year))["ink2"]["7104"], figures.result_before_tax + figures.non_deductible_costs)
