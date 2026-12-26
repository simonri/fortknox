"""The answer key checked on its own (tests/sim/answer-key.test.ts): a judge that does not balance judges nothing. No
simulated company here, so this runs with every suite."""

from dataclasses import replace
from decimal import Decimal

import pytest
from api.tests.sim.answer_key import AgiEmployee, VatBoxes, compute_answer_key, depreciation_for, month_key, payroll_for, vat_key
from api.tests.sim.generate import (
  Asset,
  Purchase,
  PurchaseLine,
  Sale,
  SaleLine,
  SimEvent,
  SimPlan,
  SimScaleName,
  StockCount,
  VatPaid,
  VatSettlement,
  generate_company,
)

SEED = 20240101


def plan_with(*events: SimEvent) -> SimPlan:
  return replace(generate_company(SEED, "small"), events=list(events))


class TestGenerateCompany:
  def test_gives_the_same_company_for_the_same_seed_and_another_for_another(self) -> None:
    assert generate_company(SEED, "small") == generate_company(SEED, "small")
    assert generate_company(SEED + 1, "small").events != generate_company(SEED, "small").events

  def test_keeps_every_event_in_date_order_inside_the_company_life(self) -> None:
    dates = [event.date for event in generate_company(SEED, "full").events]
    assert dates == sorted(dates)
    assert dates[-1] <= "2026-09-30"

  def test_files_moms_by_the_deadlines_the_12th_of_the_second_month_the_17th_in_august(self) -> None:
    paid = [event.date[:7] for event in generate_company(SEED, "small").events if isinstance(event, VatPaid) and event.year == 2024]
    assert paid == ["2024-05", "2024-08", "2024-11", "2025-02"]


class TestComputeAnswerKey:
  @pytest.mark.parametrize("scale", ["small", "full"])
  def test_balances_every_year_of_the_company(self, scale: SimScaleName) -> None:
    key = compute_answer_key(generate_company(SEED, scale))
    assert list(key.years) == [2024, 2025, 2026]
    for year in key.years.values():
      assert year.total_assets == year.total_equity_and_liabilities

  def test_carries_each_year_result_into_the_equity_of_the_next(self) -> None:
    years = compute_answer_key(generate_company(SEED, "small")).years
    assert years[2025].retained_earnings == years[2024].result
    assert years[2026].retained_earnings == years[2024].result + years[2025].result

  def test_works_moms_out_from_one_sale_and_one_eu_purchase_by_hand(self) -> None:
    key = compute_answer_key(
      plan_with(
        Sale(
          date="2024-02-01",
          id="sale-1",
          customer="customer-1",
          due_date="2024-03-01",
          lines=(SaleLine("a", 2, "tim", 1001, 25), SaleLine("b", 1, "st", 249, 6)),
        ),
        Purchase(
          date="2024-02-02", id="purchase-1", supplier="cloud-ie", number="C-1", due_date="2024-03-02", lines=(PurchaseLine("c", "6540", 2_000, 0),)
        ),
        VatSettlement(date="2024-03-31", year=2024, quarter=1),
      )
    )
    assert key.vat[vat_key(2024, 1)] == VatBoxes(
      ruta05=Decimal(2_251),
      ruta10=Decimal("500.5"),
      ruta12=Decimal("14.94"),
      ruta21=Decimal(2_000),
      ruta30=Decimal(500),
      ruta48=Decimal(500),
      ruta49=Decimal("515.44"),
      filed_net=514,
    )

  def test_pays_the_filed_whole_kronor_of_avgifter_and_keeps_the_ore_as_cost(self) -> None:
    september = payroll_for(generate_company(SEED, "small"), 2024, 9)
    assert september.total_gross == 116_000
    assert september.total_avgifter == Decimal("36447.2")
    assert september.filed_avgifter == 36_447
    assert september.payable == september.total_tax + 36_447

  def test_reads_skatteavdrag_from_the_table_of_the_payment_year(self) -> None:
    plan = generate_company(SEED, "small")
    # 42 000 kr in table 30, column 1: the bracket 41 801-42 000 of each year.
    assert payroll_for(plan, 2024, 1).employees == [AgiEmployee(key="owner", gross=42_000, tax=8_968, avgifter=Decimal("13196.4"))]
    assert compute_answer_key(plan).payroll[month_key(2024, 1)].total_tax == 8_968

  def test_books_what_a_stock_count_changes_and_the_result_before_tax_carries_it(self) -> None:
    years = compute_answer_key(
      plan_with(StockCount(date="2024-12-31", year=2024, value=40_000), StockCount(date="2025-12-31", year=2025, value=25_000))
    ).years
    assert (years[2024].stock, years[2024].stock_change, years[2024].result_before_tax) == (40_000, -40_000, 40_000)
    assert (years[2025].stock, years[2025].stock_change, years[2025].result_before_tax) == (25_000, 15_000, -15_000)

  def test_depreciates_linearly_from_the_purchase_day_whole_kronor_per_year(self) -> None:
    asset = Asset(date="2024-07-01", id="asset-1", purchase_id="purchase-1", name="a", cost=60_000, useful_life_months=60)
    assert depreciation_for(asset, 2024) == 6_033  # 12 000 x 184 / 366
    assert depreciation_for(asset, 2025) == 12_000
    assert depreciation_for(replace(asset, date="2026-01-01"), 2025) == 0
