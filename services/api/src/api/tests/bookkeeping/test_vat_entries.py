"""Port of src/lib/bookkeeping/__tests__/vat-entries.test.ts (44 cases; an `it.each` is one case, as the manifest
counts it): api.bookkeeping.vat_entries.

bankRowVatLines, reverseChargeKindForBasisAccount and chartVatTreatmentsOf are vat-entries.ts at f55bc8614
(bookkeeping.delta.23): strict xfails until it lands, read off the module by name. What an account of the company's
chart reports (costAccountRcBasisRate and what builds on it) also reads the moms and reports modules' momskod
definitions, PortStubs until they land: those cases are needs_stub.

OLD PIN: generateSalesVatLines, generateReverseChargeBasisLines, costAccountReportsRcBasis, extractNetAmount and
extractVatAmount are gone at f55bc8614; their cases stay until bookkeeping.delta.23 removes the functions.
"""

from decimal import Decimal
from typing import Any

import pytest
from api.bookkeeping import vat_entries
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
from api.reports import vat_filing_gate, vat_revenue_accounts
from api.tests.fixtures.pg import seed_company
from api.tests.port_manifest import behind_pin
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

VAT_HEAD = behind_pin(
  "files", "src/lib/bookkeeping/vat-entries.ts", "bankRowVatLines, the basis account's inverse, the chart's momskoder (bookkeeping.delta.23)"
)
BASIS_RATE = "api.reports.vat_filing_gate.rc_basis_account_rate"
MOMSKOD = "api.vat.service.resolve_vat_treatment_ruta"


def head(name: str) -> Any:
  """A vat-entries.ts function that exists only at f55bc8614."""
  return getattr(vat_entries, name)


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

  # reverseChargeKindForBasisAccount was ported early by bookkeeping.delta.19.
  def test_reads_the_kind_and_rate_back_off_a_basis_account_the_inverse_of_the_account_it_books(self) -> None:
    kind_for = head("reverse_charge_kind_for_basis_account")
    for kind in REVERSE_CHARGE_KINDS:
      for rate in (0.25, 0.12, 0.06):
        assert kind_for(rc(1000, rate, kind)[2]["account_number"]) == {"kind": kind, "rate": rate}
    assert kind_for("4531") == {"kind": "non_eu_services", "rate": 0.25}
    # The offset, a cost account and domestic goods (no kind) are not basis accounts of a kind.
    for account in ("4598", "5420", "4415"):
      assert kind_for(account) is None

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

  def test_books_the_basis_of_each_supplier_type_on_its_own_box(self) -> None:
    def basis_account(supplier_type: Any) -> str:
      return generate_reverse_charge_purchase_lines(base=1000, kind=reverse_charge_kind_for_supplier_type(supplier_type))[2]["account_number"]

    assert basis_account("eu_business") == "4535"
    assert basis_account("non_eu_business") == "4531"
    assert basis_account("swedish_business") == "4425"
    assert reverse_charge_kind_for_supplier_type("non_eu_business") == "non_eu_services"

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


def code(treatment: str | None, rate: float | None = None) -> dict[str, Any]:
  return {"default_vat_treatment": treatment, "default_vat_rate": rate}


def basis_rate(account: str, chart_code: dict[str, Any] | None) -> float | None:
  return head("cost_account_rc_basis_rate")(account, chart_code)


@pytest.mark.needs_stub(BASIS_RATE)
class TestCostAccountRcBasisRate:
  def test_reads_an_account_the_chart_holds_no_momskod_for_as_unconfigured_never_as_a_44xx_45xx_range(self) -> None:
    # crm#1096
    assert basis_rate("4535", None) == 0.25
    assert basis_rate("4536", None) == 0.12
    assert basis_rate("4417", None) == 0.06
    for account in ("4538", "4512", "4545", "4598", "6540"):
      assert basis_rate(account, None) is None

  def test_with_a_momskod_follows_the_declaration_a_reverse_charge_purchase_reports_its_own_box_at_its_momssats(self) -> None:
    # Pattern B: a cost account configured to feed ruta 20-24 itself.
    assert basis_rate("6540", code("reverse_charge_eu_services")) == 0.25
    assert basis_rate("4400", code("reverse_charge_domestic")) == 0.25
    assert basis_rate("4057", code("reverse_charge_eu_goods", 0.12)) == 0.12
    assert basis_rate("4043", code("reverse_charge_domestic", 0.06)) == 0.06
    # Configured, but not to a basis box: the pair is still needed.
    assert basis_rate("4535", code("standard_25")) is None
    assert basis_rate("6540", code("standard_25", 0.25)) is None
    assert basis_rate("4056", code("import_goods")) is None
    assert basis_rate("4056", code("triangulation_eu_goods")) is None

  def test_reports_no_basis_at_a_sats_the_declaration_buckets_none_at_0_percent_so_the_pair_books_it(self) -> None:
    assert basis_rate("4538", code("reverse_charge_eu_services", 0)) is None
    assert basis_rate("4518", code("reverse_charge_eu_goods", 0)) is None

  def test_with_an_unconfigured_chart_row_only_the_static_bas_basis_accounts_report(self) -> None:
    assert basis_rate("4535", code(None)) == 0.25
    assert basis_rate("4531", code(None)) == 0.25
    # A company-numbered 45xx without a treatment feeds no box at all.
    assert basis_rate("4538", code(None)) is None
    assert basis_rate("6540", code(None)) is None

  def test_agrees_with_the_declaration_for_every_reverse_charge_purchase_momskod_on_a_cost_account_outside_44xx_45xx(self) -> None:
    for treatment in ("reverse_charge_eu_goods", "reverse_charge_eu_services", "reverse_charge_non_eu_services", "reverse_charge_domestic"):
      assert basis_rate("4056", code(treatment)) == 0.25
      assert basis_rate("5420", code(treatment, 0.12)) == 0.12

  @pytest.mark.asyncio
  @pytest.mark.needs_stub("api.reports.vat_revenue_accounts.fetch_dynamic_vat_accounts")
  async def test_is_the_per_rate_bucketing_of_the_momsdeklaration_account_by_account(self, session: AsyncSession) -> None:
    chart_rows: list[dict[str, Any]] = [
      {"account_number": number, "account_name": name, "account_class": class_, "default_vat_rate": rate, "default_vat_treatment": treatment}
      for number, name, class_, rate, treatment in (
        ("4057", "Inköp varor EU 12%", 4, Decimal("0.12"), "reverse_charge_eu_goods"),
        ("6540", "IT-tjänster", 6, None, "reverse_charge_eu_services"),
        ("4538", "Inköp tjänster EU momsfri", 4, Decimal(0), "reverse_charge_eu_services"),
        ("4535", "Inköp tjänster EU", 4, None, "import_goods"),
        ("4043", "Inköp bygg 6%", 4, Decimal("0.06"), "reverse_charge_domestic"),
        ("5420", "Programvaror", 5, Decimal("0.25"), "standard_25"),
        ("4512", "Trepartshandel", 4, Decimal(0), "triangulation_eu_goods"),
      )
    ]
    s = await seed_company(session)
    for row in chart_rows:
      await session.execute(
        text("""
          INSERT INTO chart_of_accounts (company_id, user_id, account_number, account_name, account_class, account_group, account_type, normal_balance,
                                         default_vat_rate, default_vat_treatment)
          VALUES (:company, :user, :account_number, :account_name, :account_class, left(:account_number, 2), 'expense', 'debit',
                  :default_vat_rate, :default_vat_treatment)
          ON CONFLICT (company_id, account_number)
          DO UPDATE SET default_vat_rate = EXCLUDED.default_vat_rate, default_vat_treatment = EXCLUDED.default_vat_treatment
        """),
        {"company": s.company_id, "user": s.user_id, **row},
      )
    declaration = await vat_revenue_accounts.fetch_dynamic_vat_accounts(session, s.company_id)
    chart = head("chart_vat_treatments_of")(chart_rows)
    for account in [*(row["account_number"] for row in chart_rows), "4531", "4536", "4416", "4598", "6990"]:
      bucketed = (
        declaration["rcBasisRateByAccount"].get(account) if account in declaration["explicitAccounts"] else vat_filing_gate.rc_basis_account_rate(account)
      )
      assert basis_rate(account, chart.get(account)) == bucketed, account


@pytest.mark.needs_stub(MOMSKOD)
def test_reverse_charge_kind_on_own_account_names_the_box_bas_gives_a_domestic_reverse_charge_account() -> None:
  # crm#1754: 4420 is tjänster without a stated sats, ruta 24 like 4425-4427; 4410 is its varor twin, ruta 23.
  kind_on = head("reverse_charge_kind_on_own_account")
  domestic = code("reverse_charge_domestic")
  assert kind_on("4420", domestic) == {"kind": "domestic_services", "ruta": "ruta24"}
  assert kind_on("4425", domestic) == {"kind": "domestic_services", "ruta": "ruta24"}
  assert kind_on("4410", domestic) == {"kind": "domestic_services", "ruta": "ruta23"}
  assert kind_on("4415", domestic) == {"kind": "domestic_services", "ruta": "ruta23"}


@VAT_HEAD
def test_chart_vat_treatments_of_keys_each_account_to_its_momskod_and_momssats_null_when_it_has_none() -> None:
  chart = head("chart_vat_treatments_of")(
    [
      {"account_number": "4056", "default_vat_treatment": "reverse_charge_eu_goods", "default_vat_rate": "0.12"},
      {"account_number": "6540", "default_vat_treatment": None, "default_vat_rate": None},
      {"account_number": "5420"},
    ]
  )
  assert chart["4056"] == code("reverse_charge_eu_goods", 0.12)
  assert chart["6540"] == code(None)
  assert chart["5420"] == code(None)
  assert chart.get("6991") is None


PURCHASE: dict[str, Any] = {"base": 1000, "rate": 0.25, "kind": "eu_services"}


def _company_chart() -> dict[str, dict[str, Any]]:
  return head("chart_vat_treatments_of")(
    [
      {"account_number": "4056", **code("reverse_charge_eu_goods", 0.25)},
      {"account_number": "4057", **code("reverse_charge_eu_goods", 0.12)},
      {"account_number": "4538", **code("reverse_charge_eu_services", 0)},
    ]
  )


def purchases_on(cost_lines: list[tuple[str, float]], **over: Any) -> list[dict[str, Any]]:
  lines = [{"account": account, "amount": amount} for account, amount in cost_lines]
  return head("reverse_charge_purchases_on")({**PURCHASE, **over}, lines, _company_chart())


@pytest.mark.needs_stub(MOMSKOD)
class TestReverseChargeOnAccountAndPurchasesOn:
  def test_self_assesses_on_an_account_that_reports_ruta_20_to_24_itself_at_its_momssats_without_the_pair(self) -> None:
    on_account, chart = head("reverse_charge_on_account"), _company_chart()
    assert on_account("6540", 0.25, chart) == {"rate": 0.25, "basisPair": True}
    assert on_account("4056", 0.25, chart) == {"rate": 0.25, "basisPair": False}
    assert on_account("4057", 0.25, chart) == {"rate": 0.12, "basisPair": False}
    assert on_account("4535", 0.12, chart) == {"rate": 0.25, "basisPair": False}
    assert on_account("4538", 0.25, chart) == {"rate": 0.25, "basisPair": True}

  def test_gives_back_the_purchase_with_its_whole_pair_when_no_cost_line_reports_the_basis(self) -> None:
    assert purchases_on([("6540", 1000)]) == [{**PURCHASE, "basisBase": 1000}]
    assert purchases_on([("4538", 1000)]) == [{**PURCHASE, "basisBase": 1000}]

  def test_drops_the_pair_for_a_cost_line_that_reports_at_the_purchase_rate_and_re_rates_one_at_another(self) -> None:
    assert purchases_on([("4056", 1000)]) == [{**PURCHASE, "basisBase": 0}]
    assert purchases_on([("4057", 1000)]) == [{"base": 1000, "rate": 0.12, "kind": "eu_services", "basisBase": 0}]

  def test_splits_a_purchase_over_cost_lines_by_what_each_one_reports(self) -> None:
    assert purchases_on([("6540", 500.4), ("4056", 99.6), ("4057", 400)]) == [
      {**PURCHASE, "base": 600, "basisBase": 500.4},
      {"base": 400, "rate": 0.12, "kind": "eu_services", "basisBase": 0},
    ]

  def test_never_goes_below_zero(self) -> None:
    assert purchases_on([("4056", 150)], base=100) == [{**PURCHASE, "base": 100, "basisBase": 0}]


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


def row_lines(**over: Any) -> list[tuple[str, Decimal, Decimal, str]]:
  """bankRowVatLines of a 1 250 kr purchase at 25 %, as (account, debit, credit, description)."""
  lines = head("bank_row_vat_lines")(**{"treatment": "standard_25", "abs_sek": 1250, "nature": "expense", "reversal": False, **over})
  return [(line["account_number"], Decimal(str(line["debit_amount"])), Decimal(str(line["credit_amount"])), line["description"]) for line in lines]


class TestBankRowVatLines:
  @pytest.mark.parametrize(
    ("treatment", "abs_sek", "vat", "output", "rate"),
    [("standard_25", 1250, 250, "2611", "25%"), ("reduced_12", 1120, 120, "2621", "12%"), ("reduced_6", 1060, 60, "2631", "6%")],
  )
  def test_the_moms_inside_the_gross_on_its_side(self, treatment: str, abs_sek: int, vat: int, output: str, rate: str) -> None:
    base = {"treatment": treatment, "abs_sek": abs_sek}
    assert row_lines(**base, nature="expense") == [("2641", vat, 0, f"Ingående moms {rate}")]
    assert row_lines(**base, nature="expense", reversal=True) == [("2641", 0, vat, f"Återföring ingående moms {rate}")]
    assert row_lines(**base, nature="income") == [(output, 0, vat, f"Utgående moms {rate}")]
    assert row_lines(**base, nature="income", reversal=True) == [(output, vat, 0, f"Återföring utgående moms {rate}")]

  def test_reverse_charge_the_whole_set_on_a_purchase_reversed_on_its_refund_none_on_a_sale(self) -> None:
    purchase = row_lines(treatment="reverse_charge", abs_sek=1000)
    assert [line[:3] for line in purchase] == [("2645", 250, 0), ("2614", 0, 250), ("4535", 1000, 0), ("4598", 0, 1000)]
    refund = row_lines(treatment="reverse_charge", abs_sek=1000, reversal=True)
    assert [line[:3] for line in refund] == [("2645", 0, 250), ("2614", 250, 0), ("4535", 0, 1000), ("4598", 1000, 0)]
    assert row_lines(treatment="reverse_charge", nature="income") == []
    assert row_lines(treatment="reverse_charge", nature="income", reversal=True) == []

  def test_reverse_charge_reports_the_box_of_the_kind_it_is_told(self) -> None:
    accounts = [line[0] for line in row_lines(treatment="reverse_charge", abs_sek=1000, reverse_charge_kind="non_eu_services")]
    assert "4531" in accounts
    assert "2645" in accounts

  def test_books_no_moms_on_a_treatment_without_one_or_none_and_never_reads_an_unknown_one_as_25_percent(self) -> None:
    for treatment in ("exempt", "export", "reverse_charge_domestic", "import_outside_eu", None):
      for nature in ("expense", "income"):
        assert row_lines(treatment=treatment, nature=nature) == []

  def test_a_gross_too_small_to_carry_moms_books_none(self) -> None:
    assert row_lines(abs_sek=0) == []

  def test_takes_the_underlags_moms_over_the_rates_and_says_so(self) -> None:
    assert row_lines(vat_amount=200) == [("2641", 200, 0, "Ingående moms (enligt underlag)")]
    assert row_lines(vat_amount=200, nature="income", reversal=True) == [("2611", 200, 0, "Återföring utgående moms (enligt underlag)")]
