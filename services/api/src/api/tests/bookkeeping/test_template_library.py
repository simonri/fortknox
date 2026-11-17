"""lib/bookkeeping/__tests__/template-library.test.ts: applyTemplate, deriveTemplateLinesFromBooking (its inverse),
getTemplateScope and convertLibraryToBookingTemplate."""

import math
from decimal import Decimal
from typing import Any

import pytest
from api.bookkeeping.template_library import (
  LIBRARY_TEMPLATE_PREFIX,
  apply_template,
  convert_library_to_booking_template,
  derive_template_lines_from_booking,
  get_template_scope,
)
from api.integrations.validation import js_parse_float


def make_library_template(lines: Any, **overrides: Any) -> dict[str, Any]:
  return {
    "id": "tpl-1",
    "company_id": "co-1",
    "team_id": None,
    "created_by": "user-1",
    "name": "Test template",
    "description": "",
    "category": "other",
    "entity_type": "all",
    "lines": lines,
    "is_system": False,
    "is_active": True,
    "created_at": "2026-01-01T00:00:00Z",
    "updated_at": "2026-01-01T00:00:00Z",
    **overrides,
  }


def biz(account: str, label: str, side: str, ratio: float = 1.0) -> dict[str, Any]:
  return {"account": account, "label": label, "side": side, "type": "business", "ratio": ratio}


def settle(account: str, label: str, side: str, ratio: float = 1.0) -> dict[str, Any]:
  return {"account": account, "label": label, "side": side, "type": "settlement", "ratio": ratio}


def vat(account: str, label: str, side: str, rate: float) -> dict[str, Any]:
  return {"account": account, "label": label, "side": side, "type": "vat", "vat_rate": rate}


def by_account(lines: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
  return {line["account_number"]: line for line in lines}


def side_total(lines: list[dict[str, Any]], side: str) -> float:
  """`reduce((s, l) => s + (parseFloat(l[side] || '0') || 0), 0)`."""
  total = 0.0
  for line in lines:
    parsed = js_parse_float(line[side] or "0")
    total += 0.0 if math.isnan(parsed) else parsed
  return total


# applyTemplate


def test_creates_simple_two_line_debit_credit_entries() -> None:
  result = apply_template([biz("1630", "Skattekonto", "debit"), settle("1930", "Företagskonto", "credit")], 10000)
  assert len(result) == 2
  assert result[0] == {"account_number": "1630", "debit_amount": "10000.00", "credit_amount": "", "line_description": "Skattekonto"}
  assert result[1] == {"account_number": "1930", "debit_amount": "", "credit_amount": "10000.00", "line_description": "Företagskonto"}


def test_calculates_vat_correctly_for_reverse_charge_eu_purchase() -> None:
  lines = [
    biz("4010", "Varuinköp", "debit"),
    vat("2614", "Utgående moms", "credit", 0.25),
    vat("2645", "Ingående moms", "debit", 0.25),
    settle("1930", "Företagskonto", "credit"),
  ]
  result = apply_template(lines, 10000)
  assert len(result) == 4
  assert result[0]["debit_amount"] == "10000.00"
  assert result[1]["credit_amount"] == "2500.00"
  assert result[2]["debit_amount"] == "2500.00"
  assert result[3]["credit_amount"] == "10000.00"


def test_reverse_charge_regression_807_99_gives_202_00_not_161_60() -> None:
  lines = [
    biz("6540", "IT-tjänster", "debit"),
    vat("2614", "Utgående moms omvänd skattskyldighet 25%", "credit", 0.25),
    vat("2645", "Beräknad ingående moms 25%", "debit", 0.25),
    settle("1930", "Företagskonto", "credit"),
  ]
  result = apply_template(lines, 807.99)
  rows = by_account(result)
  assert rows["6540"]["debit_amount"] == "807.99"
  assert rows["2614"]["credit_amount"] == "202.00"
  assert rows["2645"]["debit_amount"] == "202.00"
  assert rows["1930"]["credit_amount"] == "807.99"
  assert side_total(result, "debit_amount") == pytest.approx(side_total(result, "credit_amount"), abs=0.005)


def test_applies_reduced_rate_reverse_charge_on_top_of_the_base() -> None:
  lines = [
    biz("4010", "Varuinköp", "debit"),
    vat("2624", "Utgående moms omvänd 12%", "credit", 0.12),
    vat("2645", "Beräknad ingående moms 12%", "debit", 0.12),
    settle("1930", "Företagskonto", "credit"),
  ]
  result = apply_template(lines, 1000)
  assert result[1]["credit_amount"] == "120.00"
  assert result[2]["debit_amount"] == "120.00"


def test_save_as_mall_then_apply_round_trips_a_correct_reverse_charge_booking() -> None:
  source = [
    {"account_number": "6540", "debit_amount": "807.99", "credit_amount": ""},
    {"account_number": "2645", "debit_amount": "202.00", "credit_amount": ""},
    {"account_number": "2614", "debit_amount": "", "credit_amount": "202.00"},
    {"account_number": "1930", "debit_amount": "", "credit_amount": "807.99"},
  ]
  derived = derive_template_lines_from_booking(source)
  assert next(line for line in derived if line["account"] == "2614")["vat_rate"] == Decimal("0.25")
  rows = by_account(apply_template(derived, 807.99))
  assert rows["2614"]["credit_amount"] == "202.00"
  assert rows["2645"]["debit_amount"] == "202.00"
  assert rows["6540"]["debit_amount"] == "807.99"


def test_handles_representation_with_25_percent_input_vat() -> None:
  lines = [biz("6072", "Representation", "debit"), vat("2641", "Ingående moms", "debit", 0.25), settle("1930", "Företagskonto", "credit")]
  result = apply_template(lines, 1250)
  assert len(result) == 3
  assert result[0]["debit_amount"] == "1250.00"
  assert result[1]["debit_amount"] == "250.00"
  assert result[2]["credit_amount"] == "1250.00"


def test_rounds_monetary_values_to_2_decimal_places() -> None:
  lines = [biz("4010", "Varuinköp", "debit"), vat("2641", "Ingående moms", "debit", 0.25), settle("1930", "Bank", "credit")]
  result = apply_template(lines, 333.33)
  assert result[0]["debit_amount"] == "333.33"
  assert result[1]["debit_amount"] == "66.67"
  assert result[2]["credit_amount"] == "333.33"


# deriveTemplateLinesFromBooking


def test_classifies_cost_input_vat_and_settlement() -> None:
  lines = derive_template_lines_from_booking(
    [
      {"account_number": "2641", "debit_amount": "96.40", "credit_amount": ""},
      {"account_number": "5420", "debit_amount": "385.40", "credit_amount": ""},
      {"account_number": "2893", "debit_amount": "", "credit_amount": "481.80"},
    ],
    {"2641": "Debiterad ingående moms", "5420": "Programvaror", "2893": "Avräkning ägare"},
  )
  vat_line = next(line for line in lines if line["account"] == "2641")
  assert vat_line["type"] == "vat"
  assert vat_line["vat_rate"] == Decimal("0.25")
  assert vat_line["side"] == "debit"
  cost = next(line for line in lines if line["account"] == "5420")
  assert cost["type"] == "business"
  assert cost["label"] == "Programvaror"
  settlement = next(line for line in lines if line["account"] == "2893")
  assert settlement["type"] == "settlement"
  assert settlement["ratio"] == 1
  assert settlement["side"] == "credit"
  library = {
    "id": "x",
    "company_id": None,
    "team_id": None,
    "created_by": None,
    "name": "n",
    "description": "",
    "category": "other",
    "entity_type": "all",
    "lines": lines,
    "is_system": False,
    "is_active": True,
    "created_at": "",
    "updated_at": "",
  }
  assert convert_library_to_booking_template(library) is not None


def test_re_applying_the_derived_template_reproduces_the_original_split() -> None:
  source = [
    {"account_number": "5420", "debit_amount": "385.40", "credit_amount": ""},
    {"account_number": "2641", "debit_amount": "96.40", "credit_amount": ""},
    {"account_number": "2893", "debit_amount": "", "credit_amount": "481.80"},
  ]
  rows = by_account(apply_template(derive_template_lines_from_booking(source), 481.8))
  # toBeCloseTo(x, n): |actual - x| < 10^-n / 2
  assert abs(float(rows["5420"]["debit_amount"]) - 385.4) < 0.05
  assert abs(float(rows["2641"]["debit_amount"]) - 96.36) < 0.05
  assert abs(float(rows["2893"]["credit_amount"]) - 481.8) < 0.005


def test_derives_a_simple_two_line_transfer() -> None:
  lines = derive_template_lines_from_booking(
    [{"account_number": "1630", "debit_amount": "10000", "credit_amount": ""}, {"account_number": "1930", "debit_amount": "", "credit_amount": "10000"}]
  )
  assert len(lines) == 2
  assert len([line for line in lines if line["type"] == "settlement"]) == 1
  assert len([line for line in lines if line["type"] == "business"]) == 1
  assert next(line for line in lines if line["account"] == "1930")["type"] == "settlement"


def test_falls_back_to_the_account_number_when_no_name_is_supplied() -> None:
  lines = derive_template_lines_from_booking(
    [{"account_number": "1630", "debit_amount": "500", "credit_amount": ""}, {"account_number": "1930", "debit_amount": "", "credit_amount": "500"}]
  )
  assert all(len(line["label"]) > 0 for line in lines)
  assert next(line for line in lines if line["account"] == "1630")["label"] == "1630"


def test_drops_rows_without_a_4_digit_account_or_amount_and_returns_empty_below_two_lines() -> None:
  rows = [
    {"account_number": "", "debit_amount": "100", "credit_amount": ""},
    {"account_number": "19", "debit_amount": "", "credit_amount": "100"},
    {"account_number": "1930", "debit_amount": "0", "credit_amount": ""},
  ]
  assert derive_template_lines_from_booking(rows) == []


def test_snaps_a_12_percent_vat_line_to_the_reduced_rate() -> None:
  lines = derive_template_lines_from_booking(
    [
      {"account_number": "5830", "debit_amount": "1000", "credit_amount": ""},
      {"account_number": "2641", "debit_amount": "120", "credit_amount": ""},
      {"account_number": "1930", "debit_amount": "", "credit_amount": "1120"},
    ]
  )
  assert next(line for line in lines if line["account"] == "2641")["vat_rate"] == Decimal("0.12")
  assert next(line for line in lines if line["account"] == "1930")["type"] == "settlement"


# getTemplateScope


def test_identifies_system_templates() -> None:
  assert get_template_scope({"is_system": True, "team_id": None, "company_id": None}) == "system"


def test_identifies_team_templates() -> None:
  assert get_template_scope({"is_system": False, "team_id": "team-1", "company_id": None}) == "team"


def test_identifies_company_templates() -> None:
  assert get_template_scope({"is_system": False, "team_id": None, "company_id": "comp-1"}) == "company"


# convertLibraryToBookingTemplate


def test_converts_a_simple_2_line_business_and_settlement_template() -> None:
  result = convert_library_to_booking_template(make_library_template([biz("6072", "Representation", "debit"), settle("1930", "Företagskonto", "credit")]))
  assert result is not None
  assert result["id"] == f"{LIBRARY_TEMPLATE_PREFIX}tpl-1"
  assert result["direction"] == "expense"
  assert result["debit_account"] == "6072"
  assert result["credit_account"] == "1930"
  assert result["vat_treatment"] is None


def test_identifies_direction_income_when_business_line_is_on_credit() -> None:
  result = convert_library_to_booking_template(make_library_template([biz("3001", "Försäljning", "credit"), settle("1930", "Företagskonto", "debit")]))
  assert result is not None
  assert result["direction"] == "income"
  assert result["debit_account"] == "1930"
  assert result["credit_account"] == "3001"


@pytest.mark.parametrize(("rate", "treatment"), [(0.25, "standard_25"), (0.12, "reduced_12"), (0.06, "reduced_6")])
def test_extracts_vat_treatment_for_rate(rate: float, treatment: str) -> None:
  result = convert_library_to_booking_template(
    make_library_template([biz("4010", "Varor", "debit"), vat("2641", "Ingående moms", "debit", rate), settle("1930", "Bank", "credit")])
  )
  assert result is not None
  assert result["vat_treatment"] == treatment
  assert result["vat_rate"] == Decimal(repr(rate))


def test_detects_reverse_charge_via_2614_fictitious_output_vat() -> None:
  lines = [
    biz("4056", "EU-varor", "debit"),
    vat("2614", "Utg. moms omv.", "credit", 0.25),
    vat("2645", "Ing. moms omv.", "debit", 0.25),
    settle("1930", "Bank", "credit"),
  ]
  result = convert_library_to_booking_template(make_library_template(lines))
  assert result is not None
  assert result["vat_treatment"] == "reverse_charge"


def test_returns_null_when_there_are_2_business_lines() -> None:
  lines = [biz("6072", "A", "debit", 0.5), biz("6073", "B", "debit", 0.5), settle("1930", "Bank", "credit")]
  assert convert_library_to_booking_template(make_library_template(lines)) is None


def test_returns_null_when_there_is_no_settlement_line() -> None:
  assert convert_library_to_booking_template(make_library_template([biz("6072", "A", "debit"), vat("2641", "Moms", "debit", 0.25)])) is None


def test_returns_null_when_business_and_settlement_are_on_the_same_side() -> None:
  assert convert_library_to_booking_template(make_library_template([biz("6072", "A", "debit"), settle("1930", "Bank", "debit")])) is None


def test_returns_null_when_lines_is_not_an_array() -> None:
  assert convert_library_to_booking_template(make_library_template(None)) is None


def test_returns_null_when_every_line_is_typed_business() -> None:
  lines = [biz("5420", "Programvara", "debit"), biz("2640", "Ingående moms", "debit", 0.25), biz("1930", "Företagskonto", "credit")]
  assert convert_library_to_booking_template(make_library_template(lines)) is None


# applyTemplate on shapes the converter rejects


def test_still_produces_lines_for_a_split_expense_template() -> None:
  lines = [biz("5420", "Programvara", "debit", 0.7), biz("6991", "Övrigt", "debit", 0.3), settle("1930", "Företagskonto", "credit")]
  result = apply_template(lines, 1000)
  assert len(result) == 3
  assert result[0]["debit_amount"] == "700.00"
  assert result[1]["debit_amount"] == "300.00"
  assert result[2]["credit_amount"] == "1000.00"


def test_still_produces_lines_when_every_leg_is_typed_business() -> None:
  result = apply_template([biz("5420", "Programvara", "debit"), biz("1930", "Företagskonto", "credit")], 250)
  assert len(result) == 2
  assert result[0]["debit_amount"] == "250.00"
  assert result[1]["credit_amount"] == "250.00"


# library mall books its literal accounts (regression)

AMOUNT = 5000
CUSTOMER_PAYMENT_LINES = [settle("1930", "Inbetalning", "debit"), biz("1510", "Kundfordran", "credit")]


def test_books_exactly_d_1930_k_1510_with_no_re_derived_accounts() -> None:
  result = apply_template(CUSTOMER_PAYMENT_LINES, AMOUNT)
  assert result == [
    {"account_number": "1930", "debit_amount": "5000.00", "credit_amount": "", "line_description": "Inbetalning"},
    {"account_number": "1510", "debit_amount": "", "credit_amount": "5000.00", "line_description": "Kundfordran"},
  ]
  accounts = [line["account_number"] for line in result]
  for injected in ("6991", "3001", "2611"):
    assert injected not in accounts


def test_is_blind_to_business_settlement_tagging() -> None:
  swapped_tags = [biz("1930", "Inbetalning", "debit"), settle("1510", "Kundfordran", "credit")]
  assert apply_template(swapped_tags, AMOUNT) == apply_template(CUSTOMER_PAYMENT_LINES, AMOUNT)


def test_stays_balanced() -> None:
  result = apply_template(CUSTOMER_PAYMENT_LINES, 4999.99)
  debit = side_total(result, "debit_amount")
  assert abs(debit - side_total(result, "credit_amount")) < 0.005
  assert abs(debit - 4999.99) < 0.005
