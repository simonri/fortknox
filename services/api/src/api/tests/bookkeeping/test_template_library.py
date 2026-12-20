"""lib/bookkeeping/__tests__/template-library.test.ts: applyTemplate, deriveTemplateLinesFromBooking (its inverse),
getTemplateScope, convertLibraryToBookingTemplate, the names and shares a saved mall carries, and the skattekonto
account of a system template.

The cases f55bc8614 added that read template-library.ts's own changes (dimensions on business lines, the basis pair,
the bank line of a tie, templateAccountNames, templateShareLines) wait for bookkeeping.delta.22; the line schema's
dimensions (booking-template-schemas.ts) for bookkeeping.delta.18. They run against the port as it is, as strict
xfails.
"""

import copy
import importlib
import math
from decimal import Decimal
from typing import Any

import pytest
from api.bookkeeping.booking_template_schemas import BookingTemplateLineSchema
from api.bookkeeping.template_library import (
  LIBRARY_TEMPLATE_PREFIX,
  apply_template,
  convert_library_to_booking_template,
  derive_template_lines_from_booking,
  get_template_scope,
  library_lines_for_skattekonto,
  library_lines_touch_skattekonto,
  lines_without_dimensions,
)
from api.common.js_number import js_parse_float
from api.common.zod import safe_parse
from api.money import js_math_round, to_double
from api.tests.port_manifest import behind_pin

LIBRARY_HEAD = behind_pin(
  "files",
  "src/lib/bookkeeping/template-library.ts",
  "a mall carries dimensions, leaves a 45xx/4598 basis pair out of the total and prefers the bank line on a tie",
)
SCHEMA_HEAD = behind_pin("files", "src/lib/bookkeeping/booking-template-schemas.ts", "a template line carries dimensions")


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


def template_share_lines(lines: Any) -> Any:
  return importlib.import_module("api.bookkeeping.template_library").template_share_lines(lines)


def template_account_names(chart: Any, catalog: Any) -> Any:
  return importlib.import_module("api.bookkeeping.template_library").template_account_names(chart, catalog)


def booked(account: str, debit: str = "", credit: str = "", dimensions: dict[str, str] | None = None) -> dict[str, Any]:
  """A booking row as the form hands it over."""
  row: dict[str, Any] = {"account_number": account, "debit_amount": debit, "credit_amount": credit}
  return {**row, "dimensions": dimensions} if dimensions is not None else row


def derived_line(lines: list[dict[str, Any]], account: str) -> dict[str, Any]:
  return next(line for line in lines if line["account"] == account)


def by_account(lines: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
  return {line["account_number"]: line for line in lines}


def side_total(lines: list[dict[str, Any]], side: str) -> float:
  """`reduce((s, l) => s + (parseFloat(l[side] || '0') || 0), 0)`."""
  total = 0.0
  for line in lines:
    parsed = js_parse_float(line[side] or "0")
    total += 0.0 if math.isnan(parsed) else parsed
  return total


REVERSE_CHARGE_WITH_BASIS_PAIR = [
  booked("6540", "1000"),
  booked("2645", "250"),
  booked("2614", "", "250"),
  booked("4531", "1000"),
  booked("4598", "", "1000"),
  booked("1930", "", "1000"),
]


# applyTemplate


@LIBRARY_HEAD
def test_copies_dimensions_onto_business_lines_only() -> None:
  lines = [
    {**biz("5410", "Förbrukning", "debit"), "dimensions": {"1": "KS01", "6": "P001"}},
    # A bag on a settlement line is not a template's to set: it is dropped.
    {**settle("1930", "Bank", "credit"), "dimensions": {"6": "P001"}},
  ]
  result = apply_template(lines, 1000)
  assert result[0].get("dimensions") == {"1": "KS01", "6": "P001"}
  assert result[1].get("dimensions") is None


def test_adds_no_dimensions_key_to_a_line_without_a_bag_or_with_an_empty_one() -> None:
  lines = [{**biz("5410", "Förbrukning", "debit"), "dimensions": {"1": " "}}, settle("1930", "Bank", "credit")]
  for row in apply_template(lines, 1000):
    assert "dimensions" not in row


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


def test_applies_a_four_decimal_share_to_ore_and_still_balances() -> None:
  # särskild löneskatt, crm#1657
  lines = [
    biz("7412", "Pensionsförsäkring", "debit"),
    biz("7533", "Särskild löneskatt", "debit", 0.2426),
    biz("2514", "Beräknad särskild löneskatt", "credit", 0.2426),
    settle("1930", "Företagskonto", "credit"),
  ]
  result = apply_template(lines, 12345.67)
  rows = by_account(result)
  # 12 345.67 * 0.2426 = 2 995.0595... rounded to öre
  assert rows["7533"]["debit_amount"] == "2995.06"
  assert rows["2514"]["credit_amount"] == "2995.06"
  assert js_math_round(side_total(result, "debit_amount") * 100) == js_math_round(side_total(result, "credit_amount") * 100)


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


@LIBRARY_HEAD
def test_save_as_mall_then_apply_round_trips_a_reverse_charge_booking_with_its_basis_pair() -> None:
  # What the momskod "tjänster utanför EU, 25 %" books on 6540 (crm#1096): the 4531 / 4598 basis pair nets to zero like
  # the fiktiv pair. Counted toward the total it doubled it, and the re-applied mall booked half of everything.
  derived = derive_template_lines_from_booking(REVERSE_CHARGE_WITH_BASIS_PAIR)
  assert derived_line(derived, "1930")["type"] == "settlement"
  assert to_double(derived_line(derived, "2614")["vat_rate"]) == 0.25
  applied = apply_template(derived, 1000)
  assert [[row["account_number"], row["debit_amount"], row["credit_amount"]] for row in applied] == [
    ["6540", "1000.00", ""],
    ["2645", "250.00", ""],
    ["2614", "", "250.00"],
    ["4531", "1000.00", ""],
    ["4598", "", "1000.00"],
    ["1930", "", "1000.00"],
  ]


def test_keeps_a_45xx_cost_line_in_the_total_when_no_4598_offset_sits_beside_it() -> None:
  derived = derive_template_lines_from_booking([booked("4535", "1000"), booked("2645", "250"), booked("2614", "", "250"), booked("2440", "", "1000")])
  cost, settlement = derived_line(derived, "4535"), derived_line(derived, "2440")
  assert (cost["type"], cost["ratio"]) == ("business", 1)
  assert (settlement["type"], settlement["ratio"]) == ("settlement", 1)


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


@LIBRARY_HEAD
def test_preserves_dimensions_on_derived_business_lines_only() -> None:
  lines = derive_template_lines_from_booking(
    [
      booked("5420", "385.40", "", {"1": "KS01", "6": "P001"}),
      booked("2641", "96.40", "", {"1": "KS01"}),
      booked("2893", "", "481.80", {"1": "KS01"}),
    ]
  )
  assert derived_line(lines, "5420").get("dimensions") == {"1": "KS01", "6": "P001"}
  assert "dimensions" not in derived_line(lines, "2641")
  assert "dimensions" not in derived_line(lines, "2893")


@LIBRARY_HEAD
def test_a_derived_template_gives_the_booking_its_tags_back_when_applied() -> None:
  derived = derive_template_lines_from_booking([booked("5420", "400.00", "", {"6": "P001"}), booked("1930", "", "400.00")])
  rows = by_account(apply_template(derived, 250))
  assert rows["5420"].get("dimensions") == {"6": "P001"}
  assert "dimensions" not in rows["1930"]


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


@LIBRARY_HEAD
def test_tags_the_bank_line_settlement_when_both_legs_carry_the_total() -> None:
  # crm#1321: a card or Swish payout, 1930 D / 1580 K at the same amount. The equal-amount tie went to the credit leg and
  # tagged the receivable "Betalning", which the bank dialog then rewrote to 1930.
  lines = derive_template_lines_from_booking([booked("1930", "495"), booked("1580", "", "495")])
  assert [[row["account"], row["side"], row["type"]] for row in lines] == [["1930", "debit", "settlement"], ["1580", "credit", "business"]]
  assert derived_line(lines, "1580")["ratio"] == 1


@LIBRARY_HEAD
def test_tags_the_bank_line_settlement_on_a_debit_side_revenue_booking_as_well() -> None:
  lines = derive_template_lines_from_booking([booked("3004", "", "1200"), booked("1930", "1200")])
  assert derived_line(lines, "1930")["type"] == "settlement"
  assert derived_line(lines, "3004")["type"] == "business"


def test_keeps_the_amount_rule_between_two_bank_lines_the_credit_leg() -> None:
  lines = derive_template_lines_from_booking([booked("1940", "5000"), booked("1930", "", "5000")])
  assert derived_line(lines, "1930")["type"] == "settlement"
  assert derived_line(lines, "1940")["type"] == "business"


def test_never_tags_a_bank_line_that_carries_only_part_of_the_total() -> None:
  # Paid partly from the bank and partly by the owner. The settlement leg takes the whole total, so it has to be the line
  # that carries it: the mall must stay balanced.
  lines = derive_template_lines_from_booking([booked("5410", "1000"), booked("1930", "", "600"), booked("2893", "", "400")])
  assert derived_line(lines, "5410")["type"] == "settlement"
  applied = apply_template(lines, 1000)
  assert abs(side_total(applied, "debit_amount") - side_total(applied, "credit_amount")) < 0.005
  assert by_account(applied)["1930"]["credit_amount"] == "600.00"


def test_keeps_the_amount_rule_when_no_bank_line_is_booked() -> None:
  # owner paid
  lines = derive_template_lines_from_booking([booked("2893", "", "481.80"), booked("5420", "481.80")])
  assert derived_line(lines, "2893")["type"] == "settlement"


# templateAccountNames (crm#1821)

CATALOG = [{"account_number": "1930", "account_name": "Företagskonto"}, {"account_number": "6540", "account_name": "IT-tjänster"}]


@LIBRARY_HEAD
def test_labels_a_companys_own_account_which_bas_does_not_know_with_its_name() -> None:
  chart = [{"account_number": "1930", "account_name": "Företagskonto"}, {"account_number": "1589", "account_name": "Kortfordran egen"}]
  derived = derive_template_lines_from_booking([booked("1930", "1000"), booked("1589", "", "1000")], template_account_names(chart, CATALOG))
  assert [[row["account"], row["label"]] for row in derived] == [["1930", "Företagskonto"], ["1589", "Kortfordran egen"]]


@LIBRARY_HEAD
def test_reads_the_catalogue_for_a_standard_account_the_company_has_not_activated() -> None:
  assert template_account_names([], CATALOG)["6540"] == "IT-tjänster"


@LIBRARY_HEAD
def test_lets_the_companys_own_name_for_an_account_win_and_ignores_a_blank_one() -> None:
  names = template_account_names([{"account_number": "1930", "account_name": "Bank, vardag"}, {"account_number": "6540", "account_name": "  "}], CATALOG)
  assert names["1930"] == "Bank, vardag"
  assert names["6540"] == "IT-tjänster"


# templateShareLines: what the mall editor (TemplateForm) shows share inputs for and checks sums to 1.0


def shares(lines: list[dict[str, Any]]) -> list[list[Any]]:
  return [[row["account"], to_double(row["ratio"])] for row in template_share_lines(lines)]


def vat_rates(lines: list[dict[str, Any]]) -> list[list[Any]]:
  return [[row["account"], to_double(row["vat_rate"])] for row in lines if row["type"] == "vat"]


@LIBRARY_HEAD
def test_leaves_the_basis_pair_of_a_reverse_charge_mall_out_of_the_shares() -> None:
  # crm#1096: a basis pair there read as three shares summing to 3.
  assert shares(derive_template_lines_from_booking(REVERSE_CHARGE_WITH_BASIS_PAIR)) == [["6540", 1]]


@LIBRARY_HEAD
def test_keeps_every_cost_line_of_a_split_mall_beside_the_basis_pair() -> None:
  # A momskod on 6540 (600) and none on 6550 (400): the fiktiv moms is 25 % of the 600 basis. Read against the whole total
  # it was 15 %, snapped to 12 %.
  derived = derive_template_lines_from_booking(
    [
      booked("6540", "600"),
      booked("2645", "150"),
      booked("2614", "", "150"),
      booked("4531", "600"),
      booked("4598", "", "600"),
      booked("6550", "400"),
      booked("1930", "", "1000"),
    ]
  )
  assert shares(derived) == [["6540", 0.6], ["6550", 0.4]]
  assert sum(share for _, share in shares(derived)) == 1
  assert vat_rates(derived) == [["2645", 0.25], ["2614", 0.25]]


@LIBRARY_HEAD
def test_reads_a_fiktiv_legs_rate_from_a_cost_line_on_a_basis_account_in_a_split_booking() -> None:
  # 4531 carries its own basis (600), so there is no 4598 pair to read.
  derived = derive_template_lines_from_booking(
    [booked("4531", "600"), booked("2645", "150"), booked("2614", "", "150"), booked("6550", "400"), booked("1930", "", "1000")]
  )
  assert vat_rates(derived) == [["2645", 0.25], ["2614", 0.25]]


@LIBRARY_HEAD
def test_counts_a_45xx_line_without_a_4598_offset_as_the_cost_line_it_is() -> None:
  lines = [
    biz("4535", "Tjänster EU", "debit"),
    vat("2645", "Moms", "debit", 0.25),
    vat("2614", "Moms", "credit", 0.25),
    settle("2440", "Leverantörsskulder", "credit"),
  ]
  assert [row["account"] for row in template_share_lines(lines)] == ["4535"]


# linesWithoutDimensions


def test_drops_the_dimensions_of_every_line_and_keeps_the_rest_of_the_line() -> None:
  bare = [biz("5410", "Förbrukning", "debit"), vat("2641", "Ingående moms", "debit", 0.25), settle("1930", "Bank", "credit")]
  lines = [{**bare[0], "dimensions": {"1": "KS01", "6": "P001"}}, bare[1], {**bare[2], "dimensions": {}}]
  before = copy.deepcopy(lines)
  assert lines_without_dimensions(lines) == bare
  # The lines handed in are left as they were.
  assert lines == before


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


# system templates on the company skattekonto account (PH 175)

DEPOSIT = [biz("1630", "Skattekonto", "debit"), settle("1930", "Företagskonto", "credit")]


def test_moves_only_the_skattekonto_line_to_2012() -> None:
  assert library_lines_touch_skattekonto(DEPOSIT) is True
  moved = library_lines_for_skattekonto(DEPOSIT, "2012")
  assert [row["account"] for row in moved] == ["2012", "1930"]
  assert (moved[0]["label"], moved[0]["side"]) == ("Skattekonto", "debit")


def test_leaves_the_lines_alone_on_1630_without_an_account_or_without_a_skattekonto_line() -> None:
  assert library_lines_for_skattekonto(DEPOSIT, "1630") == DEPOSIT
  assert library_lines_for_skattekonto(DEPOSIT, None) is DEPOSIT
  sale = [settle("1930", "Bank", "debit"), biz("3001", "Försäljning", "credit")]
  assert library_lines_touch_skattekonto(sale) is False
  assert library_lines_for_skattekonto(sale, "2012") is sale


# BookingTemplateLineSchema

SCHEMA_LINE = {"account": "5410", "label": "Förbrukning", "side": "debit", "type": "business"}


@SCHEMA_HEAD
def test_accepts_optional_dimensions_on_template_lines_and_keeps_them() -> None:
  parsed = safe_parse(BookingTemplateLineSchema, {**SCHEMA_LINE, "dimensions": {"1": "KS01", "6": "P001"}})
  assert parsed.success is True
  assert getattr(parsed.data, "dimensions", None) == {"1": "KS01", "6": "P001"}


def test_still_accepts_a_line_without_dimensions() -> None:
  assert safe_parse(BookingTemplateLineSchema, SCHEMA_LINE).success is True


@SCHEMA_HEAD
def test_refuses_a_bag_the_journal_lines_would_refuse() -> None:
  assert safe_parse(BookingTemplateLineSchema, {**SCHEMA_LINE, "dimensions": {"projekt": "P001"}}).success is False
  assert safe_parse(BookingTemplateLineSchema, {**SCHEMA_LINE, "dimensions": {"6": "P{1}"}}).success is False
