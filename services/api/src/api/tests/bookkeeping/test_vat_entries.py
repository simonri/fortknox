"""Port of src/lib/bookkeeping/__tests__/vat-entries.test.ts (43 cases; an `it.each` is one case, as the manifest
counts it): api.bookkeeping.vat_entries.

costAccountReportsRcBasis with a chart row calls vat's isAccountVatTreatment / resolveVatTreatmentRuta, still PortStubs
until the vat module lands: those two cases are needs_stub.
"""

import pytest
from api.bookkeeping.vat_entries import (
  REVERSE_CHARGE_KINDS,
  ReverseChargeKind,
  cost_account_reports_rc_basis,
  extract_net_amount,
  extract_vat_amount,
  generate_input_vat_line,
  generate_reverse_charge_basis_lines,
  generate_reverse_charge_purchase_lines,
  generate_sales_vat_lines,
  get_vat_rate,
  reverse_charge_kind_for_supplier_type,
  reverse_charge_kind_ruta,
)
from api.money import js_math_round


class TestGetVatRate:
  def test_returns_025_for_standard_25(self) -> None:
    assert get_vat_rate("standard_25") == 0.25

  def test_returns_012_for_reduced_12(self) -> None:
    assert get_vat_rate("reduced_12") == 0.12

  def test_returns_006_for_reduced_6(self) -> None:
    assert get_vat_rate("reduced_6") == 0.06

  def test_returns_0_for_reverse_charge(self) -> None:
    assert get_vat_rate("reverse_charge") == 0

  def test_returns_0_for_export(self) -> None:
    assert get_vat_rate("export") == 0

  def test_returns_0_for_exempt(self) -> None:
    assert get_vat_rate("exempt") == 0


def _sales(treatment: str, base: float) -> list[dict]:
  return generate_sales_vat_lines(vat_treatment=treatment, base_amount=base, direction="sales")


class TestGenerateSalesVatLines:
  def test_credits_2611_at_standard_rate(self) -> None:
    lines = _sales("standard_25", 1000)
    assert len(lines) == 1
    assert lines[0]["account_number"] == "2611"
    assert lines[0]["debit_amount"] == 0
    assert lines[0]["credit_amount"] == 250

  def test_credits_2621_at_reduced_rate(self) -> None:
    lines = _sales("reduced_12", 1000)
    assert len(lines) == 1
    assert lines[0]["account_number"] == "2621"
    assert lines[0]["credit_amount"] == 120

  def test_credits_2631_at_reduced_rate(self) -> None:
    lines = _sales("reduced_6", 1000)
    assert len(lines) == 1
    assert lines[0]["account_number"] == "2631"
    assert lines[0]["credit_amount"] == 60

  def test_returns_empty_array_for_reverse_charge(self) -> None:
    assert _sales("reverse_charge", 1000) == []

  def test_returns_empty_array_for_export(self) -> None:
    assert _sales("export", 1000) == []

  def test_returns_empty_array_for_exempt(self) -> None:
    assert _sales("exempt", 1000) == []

  def test_rounds_vat_to_2_decimals(self) -> None:
    assert _sales("standard_25", 333.33)[0]["credit_amount"] == 83.33


def rc(base: float, rate: float, kind: ReverseChargeKind, basis_base: float | None = None) -> list[dict]:
  return generate_reverse_charge_purchase_lines(base=base, rate=rate, kind=kind, basis_base=basis_base)


class TestFiktivPairEuNonEu:
  def test_debits_2645_and_credits_2614_at_25(self) -> None:
    lines = rc(1000, 0.25, "eu_services")
    assert (lines[0]["account_number"], lines[0]["debit_amount"], lines[0]["credit_amount"]) == ("2645", 250, 0)
    assert (lines[1]["account_number"], lines[1]["debit_amount"], lines[1]["credit_amount"]) == ("2614", 0, 250)

  def test_debits_2645_and_credits_2624_at_12(self) -> None:
    lines = rc(1000, 0.12, "non_eu_services")
    assert (lines[0]["account_number"], lines[0]["debit_amount"]) == ("2645", 120)
    assert (lines[1]["account_number"], lines[1]["credit_amount"]) == ("2624", 120)

  def test_debits_2645_and_credits_2634_at_6(self) -> None:
    lines = rc(1000, 0.06, "eu_goods")
    assert (lines[0]["account_number"], lines[0]["debit_amount"]) == ("2645", 60)
    assert (lines[1]["account_number"], lines[1]["credit_amount"]) == ("2634", 60)


class TestFiktivPairDomestic:
  def test_debits_2647_not_2645_and_credits_2614_at_25(self) -> None:
    lines = rc(1000, 0.25, "domestic_services")
    assert (lines[0]["account_number"], lines[0]["debit_amount"]) == ("2647", 250)
    assert (lines[1]["account_number"], lines[1]["credit_amount"]) == ("2614", 250)

  def test_debits_2647_and_credits_2624_at_12(self) -> None:
    lines = rc(1000, 0.12, "domestic_services")
    assert (lines[0]["account_number"], lines[0]["debit_amount"]) == ("2647", 120)
    assert (lines[1]["account_number"], lines[1]["credit_amount"]) == ("2624", 120)

  def test_debits_2647_and_credits_2634_at_6(self) -> None:
    lines = rc(1000, 0.06, "domestic_services")
    assert (lines[0]["account_number"], lines[0]["debit_amount"]) == ("2647", 60)
    assert (lines[1]["account_number"], lines[1]["credit_amount"]) == ("2634", 60)


class TestBasisPairAndInvariants:
  def test_defaults_to_25_and_emits_the_basis_pair_on_the_whole_base(self) -> None:
    lines = generate_reverse_charge_purchase_lines(base=1000, kind="eu_services")
    assert [[line["account_number"], line["debit_amount"], line["credit_amount"]] for line in lines] == [
      ["2645", 250, 0],
      ["2614", 0, 250],
      ["4535", 1000, 0],
      ["4598", 0, 1000],
    ]

  @pytest.mark.parametrize(
    ("kind", "accounts"),
    [
      ("eu_goods", ["4515", "4516", "4517"]),
      ("eu_services", ["4535", "4536", "4537"]),
      ("non_eu_services", ["4531", "4532", "4533"]),
      ("domestic_services", ["4425", "4426", "4427"]),
    ],
  )
  def test_puts_the_basis_on_the_per_rate_account(self, kind: ReverseChargeKind, accounts: list[str]) -> None:
    for i, rate in enumerate((0.25, 0.12, 0.06)):
      assert rc(1000, rate, kind)[2]["account_number"] == accounts[i]
      assert rc(1000, rate, kind)[3]["account_number"] == "4598"

  def test_maps_each_kind_to_its_momsdeklaration_box(self) -> None:
    assert reverse_charge_kind_ruta("eu_goods") == "ruta20"
    assert reverse_charge_kind_ruta("eu_services") == "ruta21"
    assert reverse_charge_kind_ruta("non_eu_services") == "ruta22"
    assert reverse_charge_kind_ruta("domestic_services") == "ruta24"

  def test_emits_the_basis_only_for_basis_base(self) -> None:
    assert [line["account_number"] for line in rc(1000, 0.25, "eu_services", 0)] == ["2645", "2614"]
    partial = rc(1000, 0.25, "eu_services", 400)
    assert partial[0]["debit_amount"] == 250  # fiktiv moms stays on the whole base
    assert (partial[2]["account_number"], partial[2]["debit_amount"]) == ("4535", 400)
    assert (partial[3]["account_number"], partial[3]["credit_amount"]) == ("4598", 400)

  def test_returns_nothing_for_a_zero_or_negative_base(self) -> None:
    assert rc(0, 0.25, "eu_services") == []
    assert rc(-10, 0.25, "eu_services") == []

  def test_balances_for_every_rate_and_kind(self) -> None:
    for rate in (0.25, 0.12, 0.06):
      for kind in REVERSE_CHARGE_KINDS:
        lines = rc(1234.56, rate, kind)
        assert len(lines) == 4
        debit: float = 0
        credit: float = 0
        for line in lines:
          debit += line["debit_amount"]
          credit += line["credit_amount"]
        assert js_math_round(debit * 100) / 100 == js_math_round(credit * 100) / 100

  def test_keeps_generate_reverse_charge_basis_lines_on_the_supplier_type_mapping(self) -> None:
    assert generate_reverse_charge_basis_lines(1000, 0.25, "eu_business")[0]["account_number"] == "4535"
    assert generate_reverse_charge_basis_lines(1000, 0.25, "non_eu_business")[0]["account_number"] == "4531"
    assert generate_reverse_charge_basis_lines(1000, 0.25, "swedish_business")[0]["account_number"] == "4425"
    assert reverse_charge_kind_for_supplier_type("non_eu_business") == "non_eu_services"

  def test_generate_reverse_charge_basis_lines_defaults_an_omitted_rate_to_25_percent(self) -> None:
    # generateReverseChargeBasisLines(1000, undefined, 'eu_business'): the `vatRate = 0.25` default.
    lines = generate_reverse_charge_basis_lines(1000, None, "eu_business")
    assert [(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in lines] == [("4535", 1000, 0), ("4598", 0, 1000)]
    assert lines == generate_reverse_charge_basis_lines(1000, 0.25, "eu_business")


class TestCostAccountReportsRcBasis:
  def test_without_a_chart_row_treats_the_44xx_45xx_range_as_reporting_the_basis(self) -> None:
    assert cost_account_reports_rc_basis("4535") is True
    assert cost_account_reports_rc_basis("4538") is True
    assert cost_account_reports_rc_basis("6540") is False
    assert cost_account_reports_rc_basis("5420") is False

  @pytest.mark.needs_stub("api.vat.service.resolve_vat_treatment_ruta")
  def test_with_a_chart_row_follows_the_declaration(self) -> None:
    assert cost_account_reports_rc_basis("6540", "reverse_charge_eu_services") is True
    assert cost_account_reports_rc_basis("4056", "reverse_charge_eu_goods") is True
    assert cost_account_reports_rc_basis("4400", "reverse_charge_domestic") is True
    assert cost_account_reports_rc_basis("4535", "standard_25") is False
    assert cost_account_reports_rc_basis("6540", "standard_25") is False

  @pytest.mark.needs_stub("api.vat.service.is_account_vat_treatment")
  def test_with_an_unconfigured_chart_row_only_the_static_bas_basis_accounts_report(self) -> None:
    assert cost_account_reports_rc_basis("4535", None) is True
    assert cost_account_reports_rc_basis("4531", None) is True
    assert cost_account_reports_rc_basis("4538", None) is False
    assert cost_account_reports_rc_basis("6540", None) is False


class TestGenerateInputVatLine:
  def test_debits_2641_with_vat_extracted_from_gross_at_25(self) -> None:
    line = generate_input_vat_line(1250, 0.25)
    assert line is not None
    assert (line["account_number"], line["debit_amount"], line["credit_amount"]) == ("2641", 250, 0)

  def test_debits_2641_at_12(self) -> None:
    line = generate_input_vat_line(1120, 0.12)
    assert line is not None and (line["account_number"], line["debit_amount"]) == ("2641", 120)

  def test_debits_2641_at_6(self) -> None:
    line = generate_input_vat_line(1060, 0.06)
    assert line is not None and (line["account_number"], line["debit_amount"]) == ("2641", 60)

  def test_returns_null_at_zero_rate(self) -> None:
    assert generate_input_vat_line(1000, 0) is None

  def test_defaults_to_vat_rate_025_when_omitted(self) -> None:
    line = generate_input_vat_line(1250)
    assert line is not None and line["debit_amount"] == 250


class TestExtractNetAmount:
  def test_extracts_1000_net_from_1250_gross_at_25(self) -> None:
    assert extract_net_amount(1250, 0.25) == 1000

  def test_extracts_1000_net_from_1120_gross_at_12(self) -> None:
    assert extract_net_amount(1120, 0.12) == 1000

  def test_extracts_1000_net_from_1060_gross_at_6(self) -> None:
    assert extract_net_amount(1060, 0.06) == 1000

  def test_returns_total_unchanged_at_zero_rate(self) -> None:
    assert extract_net_amount(1000, 0) == 1000


class TestExtractVatAmount:
  def test_extracts_250_vat_from_1250_gross_at_25(self) -> None:
    assert extract_vat_amount(1250, 0.25) == 250

  def test_extracts_120_vat_from_1120_gross_at_12(self) -> None:
    assert extract_vat_amount(1120, 0.12) == 120

  def test_extracts_60_vat_from_1060_gross_at_6(self) -> None:
    assert extract_vat_amount(1060, 0.06) == 60

  def test_returns_0_at_zero_rate(self) -> None:
    assert extract_vat_amount(1000, 0) == 0


@pytest.mark.parametrize(("total", "rate"), [(1250, 0.25), (1120, 0.12), (1060, 0.06)])
def test_extract_net_and_vat_round_trip_reconstructs_the_total(total: float, rate: float) -> None:
  assert extract_net_amount(total, rate) + extract_vat_amount(total, rate) == total
