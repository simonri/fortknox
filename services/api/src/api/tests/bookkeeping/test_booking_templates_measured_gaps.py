"""Port of src/lib/bookkeeping/__tests__/booking-templates-measured-gaps.test.ts (20 cases).

The templates added 2026-09-10 for the accounts that twelve months of bank bookings landed on without any template
behind them. Each case pins the one thing that made the template worth adding: the account it books to, the VAT it
emits (or deliberately does not), and that the matcher finds it from the merchant text a bank actually sends."""

from typing import Any

import pytest
from api.bookkeeping.booking_templates import BOOKING_TEMPLATES, build_mapping_result_from_template, find_matching_templates, get_template_by_id
from api.tests.bookkeeping.booking_template_fakes import fake_currency_owner_stubs
from api.tests.fixtures.accounted_rows import make_transaction

GAP_IDS = (
  "goods_purchase_domestic",
  "goods_purchase_eu",
  "consumables",
  "goods_freight",
  "customs_duties",
  "it_services",
  "it_services_foreign",
  "newspapers_literature",
  "non_deductible_fees",
  "personnel_refreshments",
  "personnel_wellness",
  "vehicle_tax",
  "vehicle_rental",
  "share_capital_deposit",
  "shareholder_contribution",
  "dividend_paid",
  "capital_insurance_deposit",
  "securities_purchase",
  "grant_received",
  "royalty_income",
  "company_card_settlement",
  "expense_reimbursement",
)


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_currency_owner_stubs(monkeypatch)


def _top(description: str, amount: int, entity_type: Any = None) -> str | None:
  tx = make_transaction(description=description, original_description=description, merchant_name=None, amount=amount)
  matches = find_matching_templates(tx, entity_type)
  return matches[0]["template"]["id"] if matches else None


def _t(template_id: str) -> Any:
  template = get_template_by_id(template_id)
  assert template is not None, template_id
  return template


def _accounts(lines: list[Any]) -> list[str]:
  return [line["account_number"] for line in lines]


class TestMeasuredGapTemplates:
  def test_are_all_present_each_on_the_account_the_gap_was_measured_on(self) -> None:
    expected = {
      "goods_purchase_domestic": "4010",
      "goods_purchase_eu": "4515",
      "consumables": "5460",
      "goods_freight": "5710",
      "customs_duties": "5720",
      "it_services": "6540",
      "it_services_foreign": "6540",
      "newspapers_literature": "6970",
      "non_deductible_fees": "6992",
      "personnel_refreshments": "7690",
      "personnel_wellness": "7699",
      "vehicle_tax": "5612",
      "vehicle_rental": "5820",
      "share_capital_deposit": "2081",
      "shareholder_contribution": "2093",
      "dividend_paid": "2898",
      "capital_insurance_deposit": "1385",
      "securities_purchase": "1810",
      "grant_received": "3985",
      "royalty_income": "3922",
      "company_card_settlement": "2890",
      "expense_reimbursement": "2820",
    }
    for template_id in GAP_IDS:
      t = _t(template_id)
      bank_is_debit = t["debit_account"] == "1930"
      business = t["credit_account"] if bank_is_debit else t["debit_account"]
      assert business == expected[template_id], template_id

  def test_the_catalog_now_covers_goods(self) -> None:
    assert any(t["debit_account"].startswith("4") for t in BOOKING_TEMPLATES)

  def test_the_owner_templates_are_ab_only_placements_belong_to_every_juridisk_person(self) -> None:
    for template_id in ("share_capital_deposit", "shareholder_contribution", "dividend_paid"):
      assert _t(template_id)["entity_applicability"] == "aktiebolag", template_id
    # Kapitalförsäkring and securities are placements of the company's own money: an ekonomisk förening makes them
    # like an AB; an enskild firma books them privately.
    for template_id in ("capital_insurance_deposit", "securities_purchase"):
      assert list(_t(template_id)["entity_applicability"]) == ["aktiebolag", "ekonomisk_forening"], template_id


class TestMatcherFindsTheGapTemplatesFromBankText:
  def test_routes_a_builders_merchant_to_goods_not_to_small_equipment(self) -> None:
    assert _top("BYGGMAX LJUSDAL", -1240) == "goods_purchase_domestic"

  def test_routes_customs_to_tull_och_spedition(self) -> None:
    assert _top("TULLVERKET IMPORTAVGIFT", -890) == "customs_duties"

  def test_routes_vehicle_tax_to_5612(self) -> None:
    assert _top("FORDONSSKATT TRANSPORTSTYRELSEN", -1520) == "vehicle_tax"

  def test_routes_a_rental_car_to_hyrbil_5820_no_longer_to_travel_tickets_5810(self) -> None:
    assert _top("HERTZ BILUTHYRNING ARLANDA", -2400) == "vehicle_rental"
    tx = make_transaction(description="HERTZ", original_description="HERTZ", merchant_name=None, amount=-2400, mcc_code=7512)
    ids = [m["template"]["id"] for m in find_matching_templates(tx)]
    assert ids[0] == "vehicle_rental"
    assert "vehicle_leasing" not in ids

  def test_routes_a_freelance_platform_to_foreign_it_services(self) -> None:
    assert _top("UPWORK ESCROW", -3200) == "it_services_foreign"

  def test_routes_share_capital_to_the_ab_template_and_hides_it_from_an_enskild_firma(self) -> None:
    assert _top("Insättning aktiekapital", 25000, "aktiebolag") == "share_capital_deposit"
    assert _top("Insättning aktiekapital", 25000, "enskild_firma") != "share_capital_deposit"

  def test_routes_a_state_grant_to_bidrag(self) -> None:
    assert _top("TILLVÄXTVERKET PROJEKTBIDRAG", 50000) == "grant_received"

  def test_routes_a_gym_to_friskvard_but_not_a_massage(self) -> None:
    # A massage's own rule puts it at 25 % against the 6 % Friskvård books (PostHog PH 118).
    assert _top("NORDIC WELLNESS GBG", -499) == "personnel_wellness"
    massage = make_transaction(description="IDROTTSMASSAGE STHLM", original_description="IDROTTSMASSAGE STHLM", merchant_name=None, amount=-1000)
    assert "personnel_wellness" not in [m["template"]["id"] for m in find_matching_templates(massage)]

  def test_leaves_the_default_fixture_a_grocery_store_without_a_refreshments_match(self) -> None:
    # Grocery names are deliberately not keywords: for an enskild firma an ICA row is more often private than
    # personalfika.
    assert "personnel_refreshments" not in [m["template"]["id"] for m in find_matching_templates(make_transaction())]


class TestGapTemplatesBookTheVatTheyPromise:
  @pytest.mark.needs_stub("api.bookkeeping.rc_basis_reconcile.reconcile_rc_basis_with_cost_lines (bookkeeping.api.15)")
  def test_eu_goods_cost_on_4515_with_fiktiv_moms_and_no_extra_basis_pair(self) -> None:
    from api.bookkeeping.rc_basis_reconcile import reconcile_rc_basis_with_cost_lines  # type: ignore[import-not-found]

    # As the booking door settles it: 4515 reports ruta 20 itself.
    r = reconcile_rc_basis_with_cost_lines(build_mapping_result_from_template(_t("goods_purchase_eu"), make_transaction(amount=-1000), "aktiebolag"), {})
    assert r["debit_account"] == "4515"
    acc = _accounts(r["vat_lines"])
    assert "2614" in acc
    assert "2645" in acc
    assert "4535" not in acc
    assert "4598" not in acc
    out = next(line for line in r["vat_lines"] if line["account_number"] == "2614")
    assert out["credit_amount"] == 250

  def test_non_eu_it_services_fiktiv_moms_plus_the_ruta_22_basis_pair(self) -> None:
    r = build_mapping_result_from_template(_t("it_services_foreign"), make_transaction(amount=-2000), "aktiebolag")
    assert r["debit_account"] == "6540"
    assert {"2614", "2645", "4531", "4598"} <= set(_accounts(r["vat_lines"]))

  def test_fines_carry_no_vat_at_all(self) -> None:
    r = build_mapping_result_from_template(_t("non_deductible_fees"), make_transaction(amount=-600), "aktiebolag")
    assert r["vat_lines"] == []
    assert r["debit_account"] == "6992"

  def test_customs_and_vehicle_tax_carry_no_vat(self) -> None:
    for template_id in ("customs_duties", "vehicle_tax"):
      r = build_mapping_result_from_template(_t(template_id), make_transaction(amount=-500), "aktiebolag")
      assert r["vat_lines"] == [], template_id

  def test_a_grant_is_income_without_output_vat(self) -> None:
    r = build_mapping_result_from_template(_t("grant_received"), make_transaction(amount=10000), "aktiebolag")
    assert r["credit_account"] == "3985"
    assert r["vat_lines"] == []

  def test_royalty_income_carries_6_output_vat_on_2631(self) -> None:
    r = build_mapping_result_from_template(_t("royalty_income"), make_transaction(amount=1060), "aktiebolag")
    assert r["credit_account"] == "3922"
    assert len(r["vat_lines"]) == 1
    assert r["vat_lines"][0]["account_number"] == "2631"
    assert r["vat_lines"][0]["credit_amount"] == 60

  def test_newspapers_deduct_6_input_vat(self) -> None:
    r = build_mapping_result_from_template(_t("newspapers_literature"), make_transaction(amount=-212), "aktiebolag")
    assert len(r["vat_lines"]) == 1
    assert r["vat_lines"][0]["account_number"] == "2641"
    assert r["vat_lines"][0]["debit_amount"] == 12

  def test_transfers_between_bank_and_equity_or_placements_emit_no_vat_lines(self) -> None:
    for template_id in (
      "share_capital_deposit",
      "shareholder_contribution",
      "dividend_paid",
      "capital_insurance_deposit",
      "securities_purchase",
      "company_card_settlement",
      "expense_reimbursement",
    ):
      t = _t(template_id)
      r = build_mapping_result_from_template(t, make_transaction(amount=5000 if t["debit_account"] == "1930" else -5000), "aktiebolag")
      assert r["vat_lines"] == [], template_id
