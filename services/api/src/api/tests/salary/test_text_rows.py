"""Port of src/lib/salary/__tests__/text-rows.test.ts (16 cases)."""

import math
from typing import Any

import pytest
from api.common.api_schemas.salary import SalaryLineItemTypeSchema
from api.common.zod import safe_parse
from api.salary.text_rows import (
  PAYSLIP_LINE_BAND,
  TEXT_ROW_AMOUNT_MESSAGE,
  TEXT_ROW_BLANK_MESSAGE,
  TEXT_ROW_MAX_LENGTH,
  TEXT_ROW_QUANTITY_MESSAGE,
  TEXT_ROW_TOO_LONG_MESSAGE,
  VACATION_ROW_MESSAGE,
  ZERO_AMOUNT_MESSAGE,
  is_text_row,
  normalize_text_row,
  payslip_line_band,
  payslip_line_order,
  validate_payslip_line_content,
  validate_text_row,
)


def issue(field: str, message: str) -> dict[str, str]:
  return {"field": field, "message": message}


def content(item_type: str, description: str = "Rad", **shape: Any) -> dict[str, str] | None:
  return validate_payslip_line_content({"item_type": item_type, "description": description, **shape})


class TestNormalizeTextRow:
  def test_trims_and_collapses_every_line_break_with_the_spaces_around_it_to_one_space(self) -> None:
    text = "  Grundlön enligt avtal \r\n  Tillägg ingår\n\nI lönen  "
    assert normalize_text_row(text) == "Grundlön enligt avtal Tillägg ingår I lönen"

  def test_leaves_single_line_text_with_inner_spaces_alone(self) -> None:
    assert normalize_text_row("Lön  enligt kollektivavtal") == "Lön  enligt kollektivavtal"


class TestValidateTextRow:
  """Mirrors salary_line_items_text_row."""

  def test_accepts_words_with_no_amount_or_amount_0(self) -> None:
    assert validate_text_row({"description": "Lönen består av grundlön och tillägg"}) is None
    assert validate_text_row({"description": "Text", "amount": 0}) is None
    assert validate_text_row({"description": "Text", "amount": None, "quantity": None, "unit_price": None}) is None

  def test_refuses_blank_text_including_only_line_breaks(self) -> None:
    for line in ({"description": ""}, {"description": "   "}, {"description": "\n\r\n"}, {"description": None}, {}):
      assert validate_text_row(line) == issue("description", TEXT_ROW_BLANK_MESSAGE)

  def test_caps_the_normalised_text(self) -> None:
    assert validate_text_row({"description": "x" * TEXT_ROW_MAX_LENGTH}) is None
    assert validate_text_row({"description": "x" * (TEXT_ROW_MAX_LENGTH + 1)}) == issue("description", TEXT_ROW_TOO_LONG_MESSAGE)

  def test_refuses_an_amount_a_quantity_or_an_a_pris(self) -> None:
    assert validate_text_row({"description": "Text", "amount": 500}) == issue("amount", TEXT_ROW_AMOUNT_MESSAGE)
    assert validate_text_row({"description": "Text", "amount": -1}) == issue("amount", TEXT_ROW_AMOUNT_MESSAGE)
    assert validate_text_row({"description": "Text", "quantity": 1}) == issue("quantity", TEXT_ROW_QUANTITY_MESSAGE)
    assert validate_text_row({"description": "Text", "unit_price": 1}) == issue("unit_price", TEXT_ROW_QUANTITY_MESSAGE)


class TestValidatePayslipLineContent:
  """Every door."""

  def test_a_text_row_carries_words_and_no_amount(self) -> None:
    assert content("text", "Lönen enligt avtal") is None
    assert content("text", "Text", amount=100) == issue("amount", TEXT_ROW_AMOUNT_MESSAGE)

  @pytest.mark.parametrize("shape", [{"amount": 0}, {}, {"amount": None}, {"amount": math.nan}])
  def test_refuses_a_0_kr_or_missing_amount_on_a_money_row(self, shape: dict[str, Any]) -> None:
    """crm#1076: it printed "0,00"."""
    assert content("other", "Semesterdagar kvar: 12", **shape) == issue("amount", ZERO_AMOUNT_MESSAGE)

  def test_accepts_a_money_row_with_an_amount(self) -> None:
    assert content("bonus", "Bonus", amount=1) is None
    assert content("net_deduction_other", "Avdrag", amount=-1) is None

  def test_accepts_a_vacation_row_that_carries_days_and_no_amount_but_not_one_with_neither(self) -> None:
    assert content("vacation", amount=0, quantity=3) is None
    assert content("vacation", amount=0) == issue("quantity", VACATION_ROW_MESSAGE)

  def test_accepts_a_vacation_row_whose_amount_is_left_out_as_the_docs_promise(self) -> None:
    """crm#1331: the days alone, the amount omitted or null, not only an explicit 0."""
    for shape in ({}, {"amount": None}, {"amount": 0}):
      assert content("vacation", quantity=5, **shape) is None, shape
    # A semestertillägg or a semesterlöneavdrag next to the days, or alone.
    assert content("vacation", quantity=5, amount=860) is None
    assert content("vacation", "Semesterlöneavdrag", quantity=5, amount=-9000) is None
    assert content("vacation", "Semesterlön", amount=9500) is None

  def test_refuses_a_vacation_row_with_neither_days_nor_an_amount_and_one_with_a_broken_amount(self) -> None:
    for shape in ({}, {"amount": 0}, {"quantity": 0}, {"quantity": -2}, {"quantity": None, "amount": None}):
      assert content("vacation", **shape) == issue("quantity", VACATION_ROW_MESSAGE), shape
    assert content("vacation", quantity=5, amount=math.nan) == issue("amount", VACATION_ROW_MESSAGE)

  def test_the_vacation_rule_is_the_vacation_rows_alone(self) -> None:
    """Another row with days still needs an amount."""
    assert content("traktamente_taxfree", "Traktamente", quantity=3) == issue("amount", ZERO_AMOUNT_MESSAGE)
    assert content("overtime", "Övertid", quantity=4, amount=0) == issue("amount", ZERO_AMOUNT_MESSAGE)


def row(item_type: str, sort_order: int, source: str | None = None) -> dict[str, Any]:
  return {"item_type": item_type, "sort_order": sort_order, "source_recurring_line_id": source, "description": f"{item_type}-{sort_order}"}


class TestPayslipOrder:
  def test_base_salary_recurring_text_manual_text_then_the_rest_by_sort_order(self) -> None:
    lines = [
      row("oresavrundning", 900),
      row("text", 0),
      row("net_deduction_union", 250, "r1"),
      row("bonus", 0),
      row("text", 10, "r2"),
      row("sick_karens", 100),
      row("monthly_salary", 0),
      row("semesterersattning", 50),
    ]
    assert [line["description"] for line in sorted(lines, key=payslip_line_order)] == [
      "monthly_salary-0",
      "text-10",
      "text-0",
      "bonus-0",
      "semesterersattning-50",
      "sick_karens-100",
      "net_deduction_union-250",
      "oresavrundning-900",
    ]

  def test_bands(self) -> None:
    assert payslip_line_band(row("hourly_salary", 0)) == PAYSLIP_LINE_BAND["baseSalary"]
    assert payslip_line_band(row("text", 10, "r")) == PAYSLIP_LINE_BAND["recurringText"]
    assert payslip_line_band(row("text", 0)) == PAYSLIP_LINE_BAND["manualText"]
    assert payslip_line_band(row("other", 0)) == PAYSLIP_LINE_BAND["other"]

  def test_keeps_the_read_order_of_rows_that_tie(self) -> None:
    lines = [row("bonus", 0), {**row("other", 0), "description": "second"}]
    assert [line["description"] for line in sorted(lines, key=payslip_line_order)] == ["bonus-0", "second"]


class TestTheType:
  def test_is_a_line_type_the_schema_accepts(self) -> None:
    assert safe_parse(SalaryLineItemTypeSchema, "text").success is True
    assert is_text_row({"item_type": "text"}) is True
    assert is_text_row({"item_type": "other"}) is False
