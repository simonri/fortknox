"""Port of src/lib/invoices/__tests__/line-quantity.test.ts (4 cases)."""

import math
from decimal import Decimal
from types import SimpleNamespace

import pytest
from api.invoices.line_quantity import line_quantity_issue


class TestLineQuantityIssue:
  def test_accepts_a_positive_zero_or_negative_quantity_on_a_plain_row(self) -> None:
    for quantity in (3, 0, -2, Decimal("-0.5")):
      assert line_quantity_issue({"quantity": quantity}) is None

  def test_refuses_a_quantity_that_is_not_a_number(self) -> None:
    for item in ({"quantity": math.nan}, {"quantity": math.inf}, {"quantity": None}, {}, {"quantity": "3"}, {"quantity": True}):
      assert line_quantity_issue(item) == "not_a_number"

  @pytest.mark.parametrize("deduction_type", ["rot", "rut", "gron_teknik"])
  def test_keeps_a_skattereduktion_row_positive(self, deduction_type: str) -> None:
    """Its claim sums positive rows only."""
    assert line_quantity_issue({"quantity": -2, "deduction_type": deduction_type}) == "deduction_needs_positive"
    assert line_quantity_issue({"quantity": 0, "deduction_type": deduction_type}) == "deduction_needs_positive"
    assert line_quantity_issue({"quantity": 1, "deduction_type": deduction_type}) is None

  def test_refuses_a_negative_quantity_on_a_sales_order_row_not_a_zero_one(self) -> None:
    assert line_quantity_issue({"quantity": -1, "sales_order_item_id": "soi-1"}) == "negative_on_order_line"
    assert line_quantity_issue({"quantity": 0, "sales_order_item_id": "soi-1"}) is None

  def test_reads_a_schema_as_it_reads_a_mapping(self) -> None:
    assert line_quantity_issue(SimpleNamespace(quantity=-1, deduction_type=None, sales_order_item_id="soi-1")) == "negative_on_order_line"
