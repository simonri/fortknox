"""Port of src/lib/bokslut/stock-count/__tests__/valuation.test.ts; parseStockPaste's two cases are in
apps/web/src/lib/bokslut/stock-count/valuation.test.ts, with the parser."""

from decimal import Decimal
from typing import Any

import pytest
from api.closing.stock_count.valuation import CategoryTotal, StockCategory, category_totals, stock_adjustment_lines, stock_adjustments, stock_row_value

D = Decimal


def row(category: StockCategory, quantity: float, unit_cost: float, write_down_percent: float = 0) -> dict[str, Any]:
  value = stock_row_value(quantity, unit_cost, write_down_percent)
  return {"category": category, "quantity": quantity, "unit_cost": unit_cost, "write_down_percent": write_down_percent, "value": value}


class TestStockRowValue:
  @pytest.mark.parametrize(
    ("quantity", "unit_cost", "write_down", "value"), [(120, 42.5, 0, "5100"), (3, 10.01, 0, "30.03"), (7, 13.33, 3, "90.51"), (2.5, 99.99, 100, "0")]
  )
  def test_values_quantity_x_unit_cost_less_the_write_down_in_ore(self, quantity: float, unit_cost: float, write_down: float, value: str) -> None:
    assert stock_row_value(quantity, unit_cost, write_down) == D(value)

  def test_clamps_an_out_of_range_write_down(self) -> None:
    assert stock_row_value(1, 100, 150) == 0
    assert stock_row_value(1, 100, -5) == 100


class TestCategoryTotals:
  def test_adds_rounded_row_values_per_kind_cost_and_write_down_beside_them(self) -> None:
    totals = category_totals([row("goods_for_resale", 10, 100, 10), row("goods_for_resale", 1, 0.335), row("raw_materials", 4, 25)])
    assert totals == [
      {"category": "raw_materials", "cost": 100, "write_down": 0, "value": 100, "rows": 1},
      {"category": "goods_for_resale", "cost": D("1000.34"), "write_down": 100, "value": D("900.34"), "rows": 2},
    ]


class TestStockAdjustments:
  @pytest.fixture
  def totals(self) -> list[CategoryTotal]:
    return category_totals([row("goods_for_resale", 10, 100), row("raw_materials", 1, 500)])

  def test_raises_the_stock_when_the_count_exceeds_the_ledger_lowers_it_otherwise(self, totals: list[CategoryTotal]) -> None:
    adjustments = stock_adjustments(totals, {"1460": 800, "1469": -50, "1410": 700})
    assert adjustments == [
      {"category": "raw_materials", "stock_account": "1410", "change_account": "4910", "counted": 500, "ledger": 700, "adjustment": -200},
      {"category": "goods_for_resale", "stock_account": "1460", "change_account": "4960", "counted": 1000, "ledger": 750, "adjustment": 250},
    ]
    lines = stock_adjustment_lines(adjustments)
    assert [(line["account_number"], line["debit_amount"], line["credit_amount"], line["line_description"]) for line in lines] == [
      ("4910", 200, 0, "Lagerförändring råvaror"),
      ("1410", 0, 200, "Lagerförändring råvaror"),
      ("1460", 250, 0, "Lagerförändring handelsvaror"),
      ("4960", 0, 250, "Lagerförändring handelsvaror"),
    ]
    assert sum(line["debit_amount"] for line in lines) == sum(line["credit_amount"] for line in lines)

  def test_writes_a_kind_the_ledger_holds_but_the_list_lacks_down_to_zero(self, totals: list[CategoryTotal]) -> None:
    [finished] = [a for a in stock_adjustments(totals, {"1460": 1000, "1450": 300}) if a["category"] == "finished_goods"]
    assert (finished["counted"], finished["ledger"], finished["adjustment"]) == (0, 300, -300)

  def test_books_nothing_when_the_ledger_already_holds_the_counted_value(self, totals: list[CategoryTotal]) -> None:
    adjustments = stock_adjustments(totals, {"1460": 1000, "1410": 500})
    assert [adjustment["adjustment"] for adjustment in adjustments] == [0, 0]
    assert stock_adjustment_lines(adjustments) == []
