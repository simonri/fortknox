"""Port of src/lib/bookkeeping/__tests__/booking-templates.test.ts (115 cases).

Pure: the templates, the matcher and the mapper run as they are. ledger's resolveSekAmount is faked with its TS body
while it is a stub (booking_template_fakes)."""

import importlib
import re
from decimal import Decimal
from typing import Any

import pytest
from api.bookkeeping.booking_templates import (
  BOOKING_TEMPLATES,
  BookingTemplate,
  build_mapping_result_from_template,
  find_matching_templates,
  get_advanced_templates,
  get_common_templates,
  get_template_by_id,
  search_templates,
  strip_bank_noise,
  template_applies_to_form,
  validate_template_for_entity,
)
from api.bookkeeping.category_mapping import get_category_account_mapping
from api.bookkeeping.mapping_engine import apply_settlement_account
from api.bookkeeping.vat_entries import chart_vat_treatments_of
from api.parties.directory import match_seed_text
from api.parties.directory_seed import DIRECTORY_SEED
from api.reports.service import ACCOUNT_RUTA
from api.tests.bookkeeping.booking_template_fakes import fake_currency_owner_stubs
from api.tests.fixtures.accounted_rows import make_transaction
from api.tests.ledger.owner_fakes import fake_if_stubbed, resolve_vat_treatment_ruta
from api.tests.parties.owner_fakes import EU_COUNTRIES
from api.tests.port_manifest import behind_pin
from api.vat import service as vat_service


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_currency_owner_stubs(monkeypatch)


def _template(template_id: str) -> BookingTemplate:
  t = get_template_by_id(template_id)
  if t is None:
    raise AssertionError(f"Template not found: {template_id}")
  return t


def _ids(templates: list[Any]) -> list[str]:
  return [t["id"] for t in templates]


def _match_ids(matches: list[Any]) -> list[str]:
  return [m["template"]["id"] for m in matches]


_FOUR_DIGITS = re.compile(r"[0-9]{4}")

# The catalogue at f55bc8614 is bookkeeping.delta.18 (booking-templates.ts); applySettlementAccount's amount argument
# is bookkeeping.delta.21 (mapping-engine.ts); reconcileRcBasisWithCostLines is rc-basis-reconcile.ts, bookkeeping.api.15.
BOOKING_TEMPLATES_HEAD = behind_pin("files", "src/lib/bookkeeping/booking-templates.ts", "the f55bc8614 template catalogue")
MAPPING_ENGINE_HEAD = behind_pin("files", "src/lib/bookkeeping/mapping-engine.ts", "applySettlementAccount takes the bank amount")
RC_BASIS_RECONCILE = "api.bookkeeping.rc_basis_reconcile.reconcile_rc_basis_with_cost_lines (bookkeeping.api.15)"


def _reconcile_rc_basis_with_cost_lines(result: Any, chart: Any) -> Any:
  return importlib.import_module("api.bookkeeping.rc_basis_reconcile").reconcile_rc_basis_with_cost_lines(result, chart)


# ============================================================
# Template Data Integrity
# ============================================================


class TestBookingTemplatesDataIntegrity:
  @BOOKING_TEMPLATES_HEAD
  def test_has_exactly_87_templates(self) -> None:
    assert len(BOOKING_TEMPLATES) == 87

  def test_scopes_templates_to_legal_forms_through_template_applies_to_form(self) -> None:
    def for_form(entity_type: Any) -> list[str]:
      return [t["id"] for t in BOOKING_TEMPLATES if template_applies_to_form(t, entity_type)]

    # Payroll postings do not depend on the form: an ekonomisk förening's workers are employees, exactly as in an AB.
    for template_id in ["personnel_salary", "personnel_employer_tax", "personnel_preliminary_tax", "insurance_pension_ab"]:
      assert template_id in for_form("aktiebolag"), template_id
      assert template_id in for_form("ekonomisk_forening"), template_id
      assert template_id not in for_form("enskild_firma"), template_id
    # Share capital, aktieägartillskott and utdelning stay with the aktiebolag.
    for template_id in ["share_capital_deposit", "shareholder_contribution", "dividend_paid", "shareholder_loan_received"]:
      assert template_id not in for_form("ekonomisk_forening"), template_id
    # Member capital (EFL 10-11 kap.) exists only for the ekonomisk förening.
    for template_id in ["member_contribution_received", "debenture_contribution_received", "membership_fee_received"]:
      assert template_id in for_form("ekonomisk_forening"), template_id
      assert template_id not in for_form("aktiebolag"), template_id
      assert template_id not in for_form("ideell_forening"), template_id

  def test_books_member_capital_to_bundet_eget_kapital_never_to_revenue(self) -> None:
    member = _template("member_contribution_received")
    assert (member["debit_account"], member["credit_account"], member["vat_treatment"], member["requires_review"]) == ("1930", "2083", None, True)
    debenture = _template("debenture_contribution_received")
    assert (debenture["credit_account"], debenture["vat_treatment"]) == ("2084", None)
    fee = _template("membership_fee_received")
    assert (fee["credit_account"], fee["vat_treatment"], fee["requires_review"]) == ("3901", "exempt", True)
    assert "4.5c" in fee.get("special_rules_sv", "")

  def test_validate_template_for_entity_names_every_form_a_multi_form_template_accepts(self) -> None:
    template = _template("personnel_salary")
    assert validate_template_for_entity(template, "ekonomisk_forening") == {"valid": True}
    rejected = validate_template_for_entity(template, "enskild_firma")
    assert rejected["valid"] is False
    assert "aktiebolag, ekonomisk_forening" in rejected["error"]

  def test_all_template_ids_are_unique(self) -> None:
    ids = _ids(list(BOOKING_TEMPLATES))
    assert len(set(ids)) == len(ids)

  def test_all_templates_have_valid_required_fields(self) -> None:
    for t in BOOKING_TEMPLATES:
      assert t["id"]
      assert t["name_sv"]
      assert t["name_en"]
      assert t["group"]
      assert t["direction"] in ("expense", "income", "transfer")
      scope = t["entity_applicability"]
      forms = list(scope) if isinstance(scope, tuple | list) else [scope]
      assert len(forms) > 0
      for form in forms:
        assert form in ("all", "enskild_firma", "aktiebolag", "ideell_forening", "ekonomisk_forening")
      assert _FOUR_DIGITS.fullmatch(t["debit_account"])
      assert _FOUR_DIGITS.fullmatch(t["credit_account"])
      assert t["deductibility"] in ("full", "non_deductible", "conditional")
      assert t["risk_level"] in ("NONE", "LOW", "MEDIUM", "HIGH", "VERY_HIGH")
      assert isinstance(t["requires_review"], bool)
      assert 1 <= t["impact_score"] <= 10
      assert Decimal("0.5") <= t["auto_match_confidence"] <= Decimal("1.0")
      assert isinstance(t["default_private"], bool)
      assert t["fallback_category"]
      assert t["description_sv"]
      assert isinstance(t["common"], bool)
      assert isinstance(t["mcc_codes"], list)
      assert isinstance(t["keywords"], list)
      assert len(t["keywords"]) > 0

  def test_all_ab_specific_override_accounts_are_valid_4_digit_strings(self) -> None:
    for t in BOOKING_TEMPLATES:
      if t.get("debit_account_ab"):
        assert _FOUR_DIGITS.fullmatch(t["debit_account_ab"])
      if t.get("credit_account_ab"):
        assert _FOUR_DIGITS.fullmatch(t["credit_account_ab"])

  def test_vat_rate_is_consistent_with_vat_treatment(self) -> None:
    for t in BOOKING_TEMPLATES:
      if t["vat_treatment"] == "standard_25":
        assert t["vat_rate"] == Decimal("0.25")
      elif t["vat_treatment"] == "reduced_12":
        assert t["vat_rate"] == Decimal("0.12")
      elif t["vat_treatment"] == "reduced_6":
        assert t["vat_rate"] == Decimal("0.06")
      elif t["vat_treatment"] in ("reverse_charge", "export", "exempt", None):
        assert t["vat_rate"] == 0


# ============================================================
# Lookup Functions
# ============================================================


class TestGetTemplateById:
  def test_returns_correct_template_for_known_id(self) -> None:
    t = get_template_by_id("it_saas_subscription")
    assert t is not None
    assert t["name_sv"] == "Programvara / SaaS"
    assert t["debit_account"] == "5420"

  def test_returns_undefined_for_unknown_id(self) -> None:
    assert get_template_by_id("nonexistent") is None


# ============================================================
# Search
# ============================================================


class TestSearchTemplates:
  def test_finds_templates_by_swedish_name(self) -> None:
    results = search_templates("lokalhyra")
    assert len(results) > 0
    assert "premises_rent" in _ids(results)

  def test_finds_templates_by_english_name(self) -> None:
    results = search_templates("software")
    assert len(results) > 0
    assert "it_saas_subscription" in _ids(results)

  def test_finds_templates_by_keywords(self) -> None:
    assert len(search_templates("spotify")) > 0

  def test_returns_empty_for_empty_query(self) -> None:
    assert search_templates("") == []

  def test_filters_by_entity_type(self) -> None:
    # Should include EF-specific and 'all', but not AB-only
    for t in search_templates("pension", "enskild_firma"):
      assert t["entity_applicability"] != "aktiebolag"

  def test_supports_multi_token_search(self) -> None:
    assert "marketing_online_ads_eu" in _ids(search_templates("annonsering EU"))

  # Account-number matching (issue #1877): an all-digit token prefix-matches the template's business account, so
  # typing a konto in the booking dialog's search field surfaces the templates that book to it.
  def test_finds_an_expense_template_by_its_debit_business_account_number(self) -> None:
    assert "premises_rent" in _ids(search_templates("5010"))

  def test_finds_an_income_template_by_its_credit_business_account_number(self) -> None:
    assert "revenue_standard_25" in _ids(search_templates("3001"))

  def test_matches_both_legs_of_a_transfer_template(self) -> None:
    assert "financial_tax_account" in _ids(search_templates("1630"))

  def test_does_not_match_the_settlement_leg(self) -> None:
    results = search_templates("1930")
    assert "premises_rent" not in _ids(results)
    assert "revenue_standard_25" not in _ids(results)
    # Transfers legitimately involve the bank account on a business leg.
    assert all(t["direction"] == "transfer" for t in results)

  def test_prefix_matches_account_numbers(self) -> None:
    assert "premises_rent" in _ids(search_templates("501"))
    # A non-digit token never matches via accounts.
    assert "premises_rent" not in _ids(search_templates("501x"))


# ============================================================
# findMatchingTemplates
# ============================================================


class TestFindMatchingTemplates:
  def test_matches_by_mcc_code_with_high_confidence(self) -> None:
    matches = find_matching_templates(make_transaction(amount=-500, mcc_code=5541, description="Gas station", merchant_name="OKQ8"))
    assert len(matches) > 0
    assert matches[0]["template"]["id"] == "vehicle_fuel"
    assert matches[0]["confidence"] > Decimal("0.3")

  def test_matches_by_keywords_in_description(self) -> None:
    matches = find_matching_templates(make_transaction(amount=-299, description="Google Ads campaign", merchant_name="Google"))
    assert "marketing_online_ads_eu" in _match_ids(matches)

  def test_returns_empty_for_a_transaction_with_no_signals(self) -> None:
    assert find_matching_templates(make_transaction(amount=-100, description="XYZ123ABC", mcc_code=None, merchant_name=None)) == []

  def test_filters_by_entity_type(self) -> None:
    matches = find_matching_templates(make_transaction(amount=-5000, description="Löneutbetalning"), "enskild_firma")
    # Personnel salary is AB-only, should not appear
    for m in matches:
      assert m["template"]["entity_applicability"] != "aktiebolag"

  def test_does_not_match_expense_templates_for_positive_amounts(self) -> None:
    matches = find_matching_templates(make_transaction(amount=1000, description="Bensin okq8", mcc_code=5541))
    assert all(m["template"]["direction"] != "expense" for m in matches)

  def test_returns_max_10_results(self) -> None:
    matches = find_matching_templates(make_transaction(amount=-100, description="software subscription cloud hosting domain", mcc_code=5817))
    assert len(matches) <= 10

  def test_results_are_sorted_by_confidence_descending(self) -> None:
    matches = find_matching_templates(make_transaction(amount=-999, description="Google cloud hosting", mcc_code=4816))
    for i in range(1, len(matches)):
      assert matches[i - 1]["confidence"] >= matches[i]["confidence"]


# ============================================================
# stripBankNoise: protects the matcher from bank-prefix noise
# ============================================================


class TestStripBankNoise:
  def test_strips_overforing_via_internet_before_keyword_matching(self) -> None:
    assert strip_bank_noise("milersättning april överföring via internet") == "milersättning april"

  def test_strips_autogiro_suffix(self) -> None:
    assert strip_bank_noise("elräkning autogiro") == "elräkning"

  def test_strips_bg_betalning_and_bgmax(self) -> None:
    assert strip_bank_noise("vattenfall bg-betalning") == "vattenfall"
    assert strip_bank_noise("kund x bgmax") == "kund x"

  def test_strips_multiple_noise_phrases_at_once(self) -> None:
    assert strip_bank_noise("swish till anna överföring") == "anna"

  def test_preserves_real_merchant_text_after_stripping(self) -> None:
    assert strip_bank_noise("kortköp ica supermarket") == "ica supermarket"

  def test_is_a_no_op_when_no_noise_phrases_are_present(self) -> None:
    assert strip_bank_noise("lokalhyra mars 2026") == "lokalhyra mars 2026"

  def test_strips_handelsbankens_truncated_internet_bet(self) -> None:
    assert strip_bank_noise("internet bet 1") == "1"
    assert strip_bank_noise("internet bet 1 if skadeförsäkring") == "1 if skadeförsäkring"


# ============================================================
# Milersättning / traktamente routing: regression guards for the "Överföring via internet" -> 6230 Internet
# miscategorization
# ============================================================


class TestMilersattningRouting:
  def test_matches_personnel_mileage_taxfree_7331_for_milersattning(self) -> None:
    matches = find_matching_templates(make_transaction(amount=-1496, description="milersättning april"))
    assert matches[0]["template"]["id"] == "personnel_mileage_taxfree"
    assert matches[0]["template"]["debit_account"] == "7331"

  def test_does_not_match_telecom_internet_when_description_contains_overforing_via_internet(self) -> None:
    matches = find_matching_templates(make_transaction(amount=-1496, description="milersättning april Överföring via internet"))
    # After stripping bank noise, only milersättning should match.
    assert "telecom_internet" not in _match_ids(matches)
    assert matches[0]["template"]["id"] == "personnel_mileage_taxfree"

  def test_emits_no_vat_lines_for_milersattning(self) -> None:
    result = build_mapping_result_from_template(_template("personnel_mileage_taxfree"), make_transaction(amount=-1496), "aktiebolag")
    assert result["debit_account"] == "7331"
    assert result["vat_lines"] == []

  def test_korersattning_also_matches_personnel_mileage_taxfree(self) -> None:
    matches = find_matching_templates(make_transaction(amount=-1850, description="körersättning Q1"))
    assert matches[0]["template"]["id"] == "personnel_mileage_taxfree"

  def test_still_resolves_real_internet_bills_via_the_telecom_internet_template(self) -> None:
    matches = find_matching_templates(make_transaction(amount=-399, description="Bahnhof bredband mars", merchant_name="Bahnhof"))
    assert matches[0]["template"]["id"] == "telecom_internet"


class TestTraktamenteRouting:
  def test_matches_personnel_per_diem_sweden_taxfree_7321_for_traktamente(self) -> None:
    matches = find_matching_templates(make_transaction(amount=-290, description="traktamente Stockholm april"))
    assert matches[0]["template"]["id"] == "personnel_per_diem_sweden_taxfree"
    assert matches[0]["template"]["debit_account"] == "7321"

  def test_matches_utlandstraktamente_to_7323(self) -> None:
    matches = find_matching_templates(make_transaction(amount=-800, description="utlandstraktamente Tyskland"))
    assert matches[0]["template"]["id"] == "personnel_per_diem_abroad_taxfree"
    assert matches[0]["template"]["debit_account"] == "7323"

  def test_emits_no_vat_lines_for_traktamente(self) -> None:
    result = build_mapping_result_from_template(_template("personnel_per_diem_sweden_taxfree"), make_transaction(amount=-290), "aktiebolag")
    assert result["debit_account"] == "7321"
    assert result["vat_lines"] == []

  @BOOKING_TEMPLATES_HEAD
  def test_books_insattning_skattekonto_on_the_company_skattekonto_account(self) -> None:
    # PH 175
    template = _template("financial_tax_account")
    payment = make_transaction(amount=-5000, description="Skatteverket")
    on_2012 = build_mapping_result_from_template(template, payment, "enskild_firma", True, "2012")  # type: ignore[call-arg]
    assert [on_2012["debit_account"], on_2012["credit_account"]] == ["2012", "1930"]
    on_1630 = build_mapping_result_from_template(template, payment, "enskild_firma", True, "1630")  # type: ignore[call-arg]
    assert [on_1630["debit_account"], on_1630["credit_account"]] == ["1630", "1930"]
    # Without an account (no caller resolved one) the catalog's own 1630.
    assert build_mapping_result_from_template(template, payment, "aktiebolag")["debit_account"] == "1630"


# ============================================================
# buildMappingResultFromTemplate
# ============================================================


def _account(result: Any, index: int) -> str:
  return result["vat_lines"][index]["account_number"]


class TestBuildMappingResultFromTemplate:
  def test_produces_valid_mapping_result_for_expense_with_25_vat(self) -> None:
    result = build_mapping_result_from_template(_template("it_saas_subscription"), make_transaction(amount=-1250), "enskild_firma")
    assert result["debit_account"] == "5420"
    assert result["credit_account"] == "1930"
    assert result["template_id"] == "it_saas_subscription"
    assert result["rule"] is None
    assert result["confidence"] == 1
    assert len(result["vat_lines"]) == 1
    assert _account(result, 0) == "2641"
    assert result["vat_lines"][0]["debit_amount"] == 250  # 1250 * 0.25 / 1.25 = 250

  def test_produces_valid_mapping_result_for_expense_with_12_vat(self) -> None:
    result = build_mapping_result_from_template(_template("travel_hotel"), make_transaction(amount=-1120), "enskild_firma")
    # 5830 Kost och logi, not 5820 Hyrbilskostnader (the Hotell template used to post hotel nights into car hire).
    assert result["debit_account"] == "5830"
    assert len(result["vat_lines"]) == 1
    assert _account(result, 0) == "2641"
    assert result["vat_lines"][0]["debit_amount"] == 120  # 1120 * 0.12 / 1.12 = 120

  def test_produces_valid_mapping_result_for_expense_with_6_vat(self) -> None:
    result = build_mapping_result_from_template(_template("travel_transport"), make_transaction(amount=-530), "enskild_firma")
    assert len(result["vat_lines"]) == 1
    assert _account(result, 0) == "2641"
    assert result["vat_lines"][0]["debit_amount"] == 30  # 530 * 0.06 / 1.06 = 30

  def test_produces_reverse_charge_lines_for_eu_purchases(self) -> None:
    result = build_mapping_result_from_template(_template("it_saas_eu"), make_transaction(amount=-1000), "enskild_firma")
    # Four lines: fiktiv-moms pair + basbelopp pair (without it the deklaration is rejected with FK004).
    lines = result["vat_lines"]
    assert len(lines) == 4
    assert (lines[0]["account_number"], lines[0]["debit_amount"]) == ("2645", 250)  # Fiktiv ingående moms (EU)
    assert (lines[1]["account_number"], lines[1]["credit_amount"]) == ("2614", 250)  # Fiktiv utgående moms 25%
    assert (lines[2]["account_number"], lines[2]["debit_amount"]) == ("4535", 1000)  # Basbelopp EU services 25%
    assert (lines[3]["account_number"], lines[3]["credit_amount"]) == ("4598", 1000)  # Motkonto basbelopp

  def test_defaults_to_eu_business_supplier_type_when_not_set_on_template(self) -> None:
    # it_cloud_hosting has no explicit reverse_charge_supplier_type
    result = build_mapping_result_from_template(_template("it_cloud_hosting"), make_transaction(amount=-800), "enskild_firma")
    assert len(result["vat_lines"]) == 4
    assert _account(result, 2) == "4535"
    assert result["vat_lines"][2]["debit_amount"] == 800

  def test_uses_4531_basbelopp_for_non_eu_supplier_type(self) -> None:
    template = {**_template("it_cloud_hosting"), "reverse_charge_supplier_type": "non_eu_business"}
    result = build_mapping_result_from_template(template, make_transaction(amount=-1000), "enskild_firma")
    assert len(result["vat_lines"]) == 4
    assert _account(result, 0) == "2645"  # non-EU still uses 2645
    assert _account(result, 2) == "4531"  # non-EU services -> ruta 22

  def test_uses_4425_basbelopp_and_2647_for_domestic_swedish_reverse_charge(self) -> None:
    template = {**_template("it_cloud_hosting"), "reverse_charge_supplier_type": "swedish_business"}
    result = build_mapping_result_from_template(template, make_transaction(amount=-1000), "enskild_firma")
    assert len(result["vat_lines"]) == 4
    assert _account(result, 0) == "2647"  # Domestic RC uses 2647 (ML 16 kap)
    assert _account(result, 2) == "4425"  # Domestic services (byggtjänster) -> 4425, ruta 24

  @pytest.mark.needs_stub(RC_BASIS_RECONCILE)
  def test_books_no_basbelopp_when_the_template_already_debits_a_basis_account_once_the_door_settles_it(self) -> None:
    template = {**_template("it_cloud_hosting"), "debit_account": "4535"}  # user-customized, books directly to basis
    # The builder books the complete set; the booking door settles the pair on the debit account with the chart
    # (rc-basis-reconcile.ts).
    result = _reconcile_rc_basis_with_cost_lines(build_mapping_result_from_template(template, make_transaction(amount=-1000), "enskild_firma"), {})
    # Only the fiktiv-moms pair: basbelopp would double-count.
    assert len(result["vat_lines"]) == 2
    assert _account(result, 0) == "2645"
    assert _account(result, 1) == "2614"

  @pytest.mark.needs_stub(RC_BASIS_RECONCILE)
  def test_books_no_basbelopp_when_the_debit_account_has_a_reverse_charge_momskod_once_the_door_settles_it(self) -> None:
    # crm#1096
    template = _template("it_saas_eu")  # 5420 Programvaror
    built = build_mapping_result_from_template(template, make_transaction(amount=-1000), "enskild_firma")
    assert [line["account_number"] for line in built["vat_lines"]] == ["2645", "2614", "4535", "4598"]

    configured = _reconcile_rc_basis_with_cost_lines(
      built, chart_vat_treatments_of([{"account_number": "5420", "default_vat_treatment": "reverse_charge_eu_services"}])
    )
    assert [line["account_number"] for line in configured["vat_lines"]] == ["2645", "2614"]
    # An ordinary 5420 keeps the pair.
    assert _reconcile_rc_basis_with_cost_lines(built, chart_vat_treatments_of([{"account_number": "5420"}])) is built

  def test_produces_no_vat_lines_for_exempt_expenses(self) -> None:
    result = build_mapping_result_from_template(_template("premises_rent"), make_transaction(amount=-10000), "enskild_firma")
    assert result["vat_lines"] == []

  def test_produces_no_vat_lines_for_non_deductible_templates(self) -> None:
    result = build_mapping_result_from_template(_template("private_withdrawal_ef"), make_transaction(amount=-5000), "enskild_firma")
    assert result["vat_lines"] == []
    assert result["default_private"] is True

  def test_produces_output_vat_lines_for_income_with_25_vat(self) -> None:
    result = build_mapping_result_from_template(_template("revenue_standard_25"), make_transaction(amount=12500), "enskild_firma")
    assert result["debit_account"] == "1930"
    assert result["credit_account"] == "3001"
    assert len(result["vat_lines"]) == 1
    assert _account(result, 0) == "2611"
    assert result["vat_lines"][0]["credit_amount"] == 2500  # 12500 * 0.25 / 1.25 = 2500

  def test_produces_output_vat_lines_for_income_with_12_vat(self) -> None:
    result = build_mapping_result_from_template(_template("revenue_reduced_12"), make_transaction(amount=1120), "enskild_firma")
    assert len(result["vat_lines"]) == 1
    assert _account(result, 0) == "2621"
    assert result["vat_lines"][0]["credit_amount"] == 120

  def test_resolves_ab_specific_accounts_for_aktiebolag(self) -> None:
    template, tx = _template("education_course"), make_transaction(amount=-5000)
    assert build_mapping_result_from_template(template, tx, "enskild_firma")["debit_account"] == "6991"
    assert build_mapping_result_from_template(template, tx, "aktiebolag")["debit_account"] == "7610"

  def test_books_an_ekonomisk_forening_course_to_the_same_account_through_the_template_and_the_category_mapping(self) -> None:
    # Both resolvers put the form's education cost on 7610, so the account does not depend on the user's path.
    tx = make_transaction(amount=-5000)
    via_template = build_mapping_result_from_template(_template("education_course"), tx, "ekonomisk_forening")
    via_category = get_category_account_mapping("expense_education", -5000, True, "ekonomisk_forening")
    assert via_template["debit_account"] == "7610"
    assert via_category["debitAccount"] == "7610"

  def test_resolves_ab_specific_private_account(self) -> None:
    template, tx = _template("private_expense"), make_transaction(amount=-300)
    assert build_mapping_result_from_template(template, tx, "enskild_firma")["debit_account"] == "2013"
    assert build_mapping_result_from_template(template, tx, "aktiebolag")["debit_account"] == "2893"

  def test_books_an_ideell_forening_private_expense_to_the_member_account_2890(self) -> None:
    tx = make_transaction(amount=-300)
    privat = build_mapping_result_from_template(_template("private_expense"), tx, "ideell_forening")
    assert privat["debit_account"] == "2890"
    assert privat["credit_account"] == "1930"
    # Non-owner templates keep their base (EF) account for a förening.
    course = build_mapping_result_from_template(_template("education_course"), tx, "ideell_forening")
    assert course["debit_account"] == "6991"

  def test_includes_template_id_in_the_mapping_result(self) -> None:
    result = build_mapping_result_from_template(_template("bank_fees"), make_transaction(amount=-49), "enskild_firma")
    assert result["template_id"] == "bank_fees"
    assert result["rule"] is None

  def test_sets_description_with_template_name_and_transaction_description(self) -> None:
    result = build_mapping_result_from_template(_template("vehicle_fuel"), make_transaction(amount=-800, description="OKQ8 tankstation"), "enskild_firma")
    assert result["description"] == "Drivmedel & Laddning: OKQ8 tankstation"

  # Foreign-currency transactions: the mall must always emit SEK amounts (issue #442).
  def test_emits_sek_amounts_when_transaction_currency_is_usd(self) -> None:
    tx = make_transaction(amount=-125, currency="USD", amount_sek=-1250, exchange_rate=10)
    result = build_mapping_result_from_template(_template("it_saas_subscription"), tx, "enskild_firma")
    # VAT line debit must be 250 SEK (1250 * 0.25 / 1.25), not 25 USD
    assert len(result["vat_lines"]) == 1
    assert _account(result, 0) == "2641"
    assert result["vat_lines"][0]["debit_amount"] == 250

  def test_falls_back_to_amount_times_exchange_rate_when_amount_sek_is_missing(self) -> None:
    tx = make_transaction(amount=-100, currency="EUR", amount_sek=None, exchange_rate=11.5)
    result = build_mapping_result_from_template(_template("it_saas_subscription"), tx, "enskild_firma")
    # 100 * 11.5 = 1150 SEK; 1150 * 0.25 / 1.25 = 230 SEK
    assert result["vat_lines"][0]["debit_amount"] == 230

  def test_emits_sek_amounts_for_eu_reverse_charge_on_a_non_sek_transaction(self) -> None:
    tx = make_transaction(amount=-100, currency="USD", amount_sek=-1000, exchange_rate=10)
    lines = build_mapping_result_from_template(_template("it_saas_eu"), tx, "enskild_firma")["vat_lines"]
    # Fiktiv-moms pair sized at 25% of 1000 SEK = 250, not 25 USD
    assert len(lines) == 4
    assert lines[0]["debit_amount"] == 250  # 2645
    assert lines[1]["credit_amount"] == 250  # 2614
    assert lines[2]["debit_amount"] == 1000  # 4535 basbelopp
    assert lines[3]["credit_amount"] == 1000  # 4598

  def test_emits_sek_amounts_for_output_vat_on_non_sek_income(self) -> None:
    tx = make_transaction(amount=100, currency="USD", amount_sek=1000, exchange_rate=10)
    result = build_mapping_result_from_template(_template("revenue_standard_25"), tx, "enskild_firma")
    # Output VAT at 25% on 1000 SEK = 200, not 20 USD
    assert len(result["vat_lines"]) == 1
    assert _account(result, 0) == "2611"
    assert result["vat_lines"][0]["credit_amount"] == 200


# ============================================================
# Template Curation Helpers
# ============================================================


class TestGetCommonTemplates:
  def test_returns_only_templates_with_common_true(self) -> None:
    common = get_common_templates()
    assert len(common) > 0
    assert all(t["common"] is True for t in common)

  def test_filters_by_entity_type(self) -> None:
    for t in get_common_templates("enskild_firma"):
      assert t["entity_applicability"] != "aktiebolag"

  def test_filters_by_direction(self) -> None:
    for t in get_common_templates(None, "expense"):
      assert t["direction"] == "expense"


class TestGetAdvancedTemplates:
  def test_returns_only_templates_with_common_false(self) -> None:
    advanced = get_advanced_templates()
    assert len(advanced) > 0
    assert all(t["common"] is False for t in advanced)

  def test_common_plus_advanced_is_all_templates(self) -> None:
    assert len(get_common_templates()) + len(get_advanced_templates()) == len(BOOKING_TEMPLATES)


class TestValidateTemplateForEntity:
  def test_accepts_template_with_entity_applicability_all(self) -> None:
    assert validate_template_for_entity(_template("premises_rent"), "aktiebolag")["valid"] is True

  def test_accepts_ef_template_for_ef_entity(self) -> None:
    assert validate_template_for_entity(_template("private_withdrawal_ef"), "enskild_firma")["valid"] is True

  def test_rejects_ef_template_for_ab_entity(self) -> None:
    result = validate_template_for_entity(_template("private_withdrawal_ef"), "aktiebolag")
    assert result["valid"] is False
    assert "enskild_firma" in result["error"]

  def test_rejects_ab_template_for_ef_entity(self) -> None:
    result = validate_template_for_entity(_template("personnel_salary"), "enskild_firma")
    assert result["valid"] is False
    assert "aktiebolag" in result["error"]


# ============================================================
# New/Split Templates
# ============================================================


class TestNewAndSplitTemplates:
  def test_has_marketing_online_ads_eu_with_reverse_charge(self) -> None:
    t = _template("marketing_online_ads_eu")
    assert t["vat_treatment"] == "reverse_charge"
    assert t["common"] is True
    assert t.get("requires_vat_registration_data") is True

  def test_has_marketing_online_ads_domestic_with_standard_25(self) -> None:
    t = _template("marketing_online_ads_domestic")
    assert t["vat_treatment"] == "standard_25"
    assert t["common"] is False

  @BOOKING_TEMPLATES_HEAD
  def test_has_representation_internal_on_7632_with_deductible_vat(self) -> None:
    # 7622 is Sjuk- och hälsovård, ej avdragsgill. A staff meal is not income-tax deductible since 2017 (IL 16 kap. 2 §),
    # so it books on 7632 Personalrepresentation, ej avdragsgill (accounted#86); its VAT stays deductible on a base of
    # at most 300 kr excl. moms per person.
    t = _template("representation_internal")
    assert t["debit_account"] == "7632"
    assert t["vat_treatment"] == "reduced_12"
    assert t["common"] is True
    assert "underlag om högst 300 kr exkl. moms per person och tillfälle" in t.get("special_rules_sv", "")
    assert not re.search(r"Momsavdrag på högst 300", t.get("special_rules_sv", ""))
    assert "7631" in t.get("deductibility_note_sv", "")

  @BOOKING_TEMPLATES_HEAD
  def test_books_stripes_processing_fees_as_an_exempt_payment_service_6570_no_reverse_charge(self) -> None:
    # issue #131
    t = _template("payment_fees_eu")
    assert t["debit_account"] == "6570"
    assert t["vat_treatment"] == "exempt"
    assert "requires_vat_registration_data" not in t
    assert "ML 10 kap. 33 §" in t.get("special_rules_sv", "")
    assert "stripe" in t["keywords"]

  def test_has_shareholder_loan_received(self) -> None:
    t = _template("shareholder_loan_received")
    assert (t["debit_account"], t["credit_account"], t["entity_applicability"], t["common"]) == ("1930", "2393", "aktiebolag", True)

  def test_has_shareholder_loan_disbursed(self) -> None:
    t = _template("shareholder_loan_disbursed")
    assert (t["debit_account"], t["credit_account"], t["entity_applicability"], t["common"]) == ("1680", "1930", "aktiebolag", False)

  def test_personnel_employer_tax_uses_debit_account_2731(self) -> None:
    assert _template("personnel_employer_tax")["debit_account"] == "2731"

  def test_personnel_salary_has_special_rules_sv_warning(self) -> None:
    t = _template("personnel_salary")
    assert "nettolön" in t.get("special_rules_sv", "")
    assert t["requires_review"] is True

  # accounted#86: a meal at representation is not income-tax deductible since 2017 (IL 16 kap. 2 §), so the meal
  # template books 6072, not 6071.
  @BOOKING_TEMPLATES_HEAD
  def test_representation_external_books_a_meal_on_6072_representation_ej_avdragsgill(self) -> None:
    t = _template("representation_external")
    assert t["debit_account"] == "6072"
    assert "debit_account_ab" not in t
    for form in ("enskild_firma", "aktiebolag", "ekonomisk_forening", "ideell_forening"):
      result = build_mapping_result_from_template(t, make_transaction(amount=-268.8), form)  # type: ignore[arg-type]
      assert result["debit_account"] == "6072"

  # ML 13 kap. 24-25 §§: 300 kr is the VAT BASE per person and occasion. The old note said "Momsavdrag på högst 300
  # kr/person", the deduction itself.
  @BOOKING_TEMPLATES_HEAD
  def test_representation_external_says_300_kr_is_the_vat_base_not_the_deduction(self) -> None:
    note = _template("representation_external").get("deductibility_note_sv", "")
    assert "underlag om högst 300 kr exkl. moms per person och tillfälle" in note
    assert not re.search(r"Momsavdrag på högst 300", note)
    assert "36 kr" in note
    assert "schablon 46 kr" in note
    # Where the deductible kind still goes.
    assert "Enklare förtäring" in note
    assert "6071" in note

  def test_representation_external_vat_the_whole_12_moms_under_the_cap_as_the_note_says(self) -> None:
    # Two people, 240 kr excl. moms (120 kr each, under 300): 28.80 kr moms, all of it deductible. The template has no
    # participant count, so above the cap the reviewer adjusts the moms line, which the note asks for.
    t = _template("representation_external")
    result = build_mapping_result_from_template(t, make_transaction(amount=-268.8), "enskild_firma")
    assert [(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in result["vat_lines"]] == [("2641", Decimal("28.8"), 0)]
    assert t["requires_review"] is True

  # accounted#86: a gift is not a meal (6071 within 300 kr, usually 25 % moms), so gift words no longer propose a meal
  # template: no suggestion beats a wrong one.
  @pytest.mark.parametrize("word", ["Gåva", "Present", "Presentkort"])
  @BOOKING_TEMPLATES_HEAD
  def test_no_meal_template_matches_a_gift(self, word: str) -> None:
    meals = ["representation_external", "representation_internal"]
    tx = make_transaction(amount=-450, description=word, merchant_name="Blomsterhandeln", mcc_code=None)
    assert [i for i in _match_ids(find_matching_templates(tx)) if i in meals] == []
    for template_id in meals:
      assert [k for k in _template(template_id)["keywords"] if re.search(r"gåva|^present", k, re.IGNORECASE)] == []

  def test_still_matches_a_customer_lunch_to_the_meal_template(self) -> None:
    tx = make_transaction(amount=-268.8, description="Kundlunch", merchant_name="Restaurang Exempel", mcc_code=None)
    assert "representation_external" in _match_ids(find_matching_templates(tx))

  @BOOKING_TEMPLATES_HEAD
  def test_representation_external_says_syfte_and_deltagare_can_be_written_not_only_uploaded(self) -> None:
    # crm#1342
    rule = _template("representation_external").get("special_rules_sv", "")
    assert "syfte och deltagare" in rule
    assert "anteckning" in rule
    assert "bifoga" in rule


# ============================================================
# applySettlementAccount: bank-leg routing for non-1930 accounts
# ============================================================


class TestApplySettlementAccount:
  @MAPPING_ENGINE_HEAD
  def test_routes_the_bank_interest_income_debit_leg_to_the_transaction_settlement_account(self) -> None:
    tx = make_transaction(amount=50, currency="SEK")
    base = build_mapping_result_from_template(_template("bank_interest_income"), tx, "enskild_firma")
    assert (base["debit_account"], base["credit_account"]) == ("1930", "8310")
    # Interest that landed on a savings account mapped to 1931 must debit 1931, not 1930.
    routed = apply_settlement_account(base, "1931", tx["amount"])  # type: ignore[call-arg]
    assert (routed["debit_account"], routed["credit_account"]) == ("1931", "8310")

  @MAPPING_ENGINE_HEAD
  def test_routes_the_bank_fees_credit_leg_to_the_transaction_settlement_account(self) -> None:
    tx = make_transaction(amount=-29, currency="SEK")
    base = build_mapping_result_from_template(_template("bank_fees"), tx, "enskild_firma")
    assert (base["debit_account"], base["credit_account"]) == ("6570", "1930")
    routed = apply_settlement_account(base, "1931", tx["amount"])  # type: ignore[call-arg]
    assert (routed["debit_account"], routed["credit_account"]) == ("6570", "1931")

  @MAPPING_ENGINE_HEAD
  def test_is_a_no_op_when_the_settlement_account_is_1930(self) -> None:
    tx = make_transaction(amount=50, currency="SEK")
    base = build_mapping_result_from_template(_template("bank_interest_income"), tx, "enskild_firma")
    routed = apply_settlement_account(base, "1930", tx["amount"])  # type: ignore[call-arg]
    assert (routed["debit_account"], routed["credit_account"]) == ("1930", "8310")


# ============================================================
# VAT registration: a non-registered company books no moms line
# ============================================================


class TestBuildMappingResultFromTemplateVatRegistration:
  def test_a_registered_company_true_null_or_undefined_books_the_25_template_exactly_as_before(self) -> None:
    template, tx = _template("it_saas_subscription"), make_transaction(amount=-1250)
    baseline = build_mapping_result_from_template(template, tx, "enskild_firma")
    for flag in (True, None):
      assert build_mapping_result_from_template(template, tx, "enskild_firma", flag) == baseline
    assert [(line["account_number"], line["debit_amount"]) for line in baseline["vat_lines"]] == [("2641", 250)]

  def test_a_non_registered_company_books_the_25_template_gross_with_no_ingaende_moms(self) -> None:
    result = build_mapping_result_from_template(_template("it_saas_subscription"), make_transaction(amount=-1250), "ideell_forening", False)
    assert result["template_id"] == "it_saas_subscription"
    assert result["debit_account"] == "5420"
    assert result["credit_account"] == "1930"
    assert result["vat_lines"] == []

  def test_keeps_every_reverse_charge_leg_for_a_non_registered_company(self) -> None:
    template = next(
      t for t in BOOKING_TEMPLATES if t["vat_treatment"] == "reverse_charge" and t["deductibility"] != "non_deductible" and not t["default_private"]
    )
    tx = make_transaction(amount=-1000)
    registered = build_mapping_result_from_template(template, tx, "aktiebolag")
    not_registered = build_mapping_result_from_template(template, tx, "aktiebolag", False)
    assert not_registered["vat_lines"] == registered["vat_lines"]
    assert len(not_registered["vat_lines"]) > 0


# ============================================================
# Reverse charge follows the supplier's location (crm#1028):
# a service from another EU country is ruta 21, from outside the EU ruta 22
# ============================================================


def _is_eu_member_country(code: str) -> bool:
  """isEuMemberCountry (lib/vat/eu-countries.ts, vat.api.01 not ported yet): its TS body over the parties fakes' copy
  of EU_COUNTRIES."""
  return code.upper() in {c for c, *_ in EU_COUNTRIES}


def _top_for(description: str, mcc_code: int | None = None) -> BookingTemplate | None:
  matches = find_matching_templates(
    make_transaction(description=description, original_description=description, merchant_name=None, amount=-1000, mcc_code=mcc_code), "aktiebolag"
  )
  return matches[0]["template"] if matches else None


def _top_id(description: str, mcc_code: int | None = None) -> str | None:
  t = _top_for(description, mcc_code)
  return t["id"] if t else None


def _lines_for(template: BookingTemplate) -> list[dict[str, Any]]:
  """The VAT lines of a 1 000 kr purchase, each with the declaration box its account feeds."""
  result = build_mapping_result_from_template(template, make_transaction(amount=-1000), "aktiebolag")
  return [
    {
      "account": line["account_number"],
      "debit": line["debit_amount"],
      "credit": line["credit_amount"],
      "box": ACCOUNT_RUTA.get(line["account_number"], {}).get("box"),
    }
    for line in result["vat_lines"]
  ]


def _rc_set(basis: str, basis_box: str) -> list[dict[str, Any]]:
  return [
    {"account": "2645", "debit": 250, "credit": 0, "box": "ruta48"},
    {"account": "2614", "debit": 0, "credit": 250, "box": "ruta30"},
    {"account": basis, "debit": 1000, "credit": 0, "box": basis_box},
    {"account": "4598", "debit": 0, "credit": 1000, "box": None},
  ]


class TestReverseChargeSoftwareLandsInTheBoxOfTheSupplierLocation:
  @pytest.mark.parametrize("text", ["Google Workspace", "GOOGLE*WORKSPACE", "GOOGLE *WORKSPACE", "GOOGLE GSUITE", "GOOGLE*GSUITE"])
  @BOOKING_TEMPLATES_HEAD
  def test_proposes_the_eu_template_for_google_workspace_billed_from_ireland(self, text: str) -> None:
    assert _top_id(text) == "it_saas_eu"

  @BOOKING_TEMPLATES_HEAD
  def test_keeps_google_workspace_on_the_eu_template_when_the_card_mcc_is_one_the_25_saas_template_shares(self) -> None:
    assert _top_id("Google Workspace", 5817) == "it_saas_eu"

  @pytest.mark.parametrize("text", ["SUPABASE", "SUPABASE,SINGAPORE,SG"])
  @BOOKING_TEMPLATES_HEAD
  def test_proposes_the_non_eu_template_for_supabase(self, text: str) -> None:
    assert _top_id(text) == "it_saas_non_eu"

  @BOOKING_TEMPLATES_HEAD
  def test_keeps_supabase_off_the_25_saas_template_on_a_software_store_mcc_card_row(self) -> None:
    assert _top_id("SUPABASE", 5734) == "it_saas_non_eu"

  @BOOKING_TEMPLATES_HEAD
  def test_books_google_workspace_with_the_basis_in_ruta_21(self) -> None:
    # Output VAT on 2614 (ruta 30) and input VAT on 2645 (ruta 48).
    assert _lines_for(_top_for("Google Workspace")) == _rc_set("4535", "ruta21")  # type: ignore[arg-type]

  @BOOKING_TEMPLATES_HEAD
  def test_books_supabase_with_the_basis_in_ruta_22_never_ruta_21_and_the_same_2614_2645_pair(self) -> None:
    assert _lines_for(_top_for("SUPABASE")) == _rc_set("4531", "ruta22")  # type: ignore[arg-type]

  @BOOKING_TEMPLATES_HEAD
  def test_puts_the_basis_in_the_box_resolve_vat_treatment_ruta_gives_the_supplier_location(self, monkeypatch: pytest.MonkeyPatch) -> None:
    # resolveVatTreatmentRuta is its TS body while vat.api.01's port is a stub.
    fake_if_stubbed(monkeypatch, vat_service, "resolve_vat_treatment_ruta", resolve_vat_treatment_ruta)
    treatment = {"eu_business": "reverse_charge_eu_services", "non_eu_business": "reverse_charge_non_eu_services"}
    for template_id in ("it_saas_eu", "it_cloud_hosting", "it_saas_non_eu", "it_services_foreign"):
      t = _template(template_id)
      supplier = t.get("reverse_charge_supplier_type") or "eu_business"
      if supplier == "swedish_business":
        raise AssertionError(f"{template_id} is not a foreign-supplier template")
      basis = next((line for line in _lines_for(t) if re.fullmatch(r"45\d{2}", line["account"]) and line["debit"] > 0), None)
      expected = vat_service.resolve_vat_treatment_ruta(treatment[supplier], int(t["debit_account"][0]))  # type: ignore[arg-type]
      assert expected is not None, template_id
      assert (basis or {}).get("box") == expected["box"], template_id

  # GitHub, Inc. bills from the US; Microsoft's Copilot is billed from Ireland (counterpart directory). The word
  # 'copilot' alone names both (crm#1431).
  @pytest.mark.parametrize("text", ["GitHub Copilot", "GITHUB, INC.", "GITHUB  INC", "PAYPAL *GITHUB INC"])
  @BOOKING_TEMPLATES_HEAD
  def test_proposes_the_non_eu_template_for_github_billed_from_the_us(self, text: str) -> None:
    assert _top_id(text) == "it_saas_non_eu"
    assert _top_id(text, 5734) == "it_saas_non_eu"

  @pytest.mark.parametrize(
    "text",
    [
      pytest.param("Microsoft Copilot", marks=BOOKING_TEMPLATES_HEAD),
      pytest.param("Microsoft 365 Copilot", marks=BOOKING_TEMPLATES_HEAD),
      "M365 Copilot",
      "COPILOT",
    ],
  )
  def test_proposes_the_eu_template_for_microsoft_copilot_billed_from_ireland(self, text: str) -> None:
    assert _top_id(text) == "it_saas_eu"
    assert _top_id(text, 5734) == "it_saas_eu"

  @BOOKING_TEMPLATES_HEAD
  def test_books_github_copilot_with_the_basis_on_4531_ruta_22_never_4535_ruta_21(self) -> None:
    assert _lines_for(_top_for("GitHub Copilot")) == _rc_set("4531", "ruta22")  # type: ignore[arg-type]

  @BOOKING_TEMPLATES_HEAD
  def test_books_microsoft_copilot_with_the_basis_on_4535_ruta_21(self) -> None:
    assert _lines_for(_top_for("Microsoft 365 Copilot")) == _rc_set("4535", "ruta21")  # type: ignore[arg-type]

  @BOOKING_TEMPLATES_HEAD
  def test_lists_on_the_non_eu_template_only_vendors_the_counterpart_directory_places_outside_the_eu(self) -> None:
    for keyword in _template("it_saas_non_eu")["keywords"]:
      # The directory entry the keyword resolves to: 'github copilot' is GitHub.
      entry = match_seed_text(keyword)
      country = entry.country if entry else None
      assert country is not None, keyword
      assert _is_eu_member_country(country) is False, keyword

  def test_lets_no_new_vendor_from_outside_the_eu_onto_an_eu_reverse_charge_template(self) -> None:
    # These keywords book ruta 21 today although the directory places the vendor outside the EU. Moving them to
    # it_saas_non_eu waits on an operator call (crm#1028); remove an entry when its keyword moves, never add one.
    awaiting_founder_call = ["anthropic", "chatgpt", "claude", "cloudflare", "digitalocean", "godaddy", "midjourney", "openai", "vercel"]
    outside_eu = {p for e in DIRECTORY_SEED if e.country and not _is_eu_member_country(e.country) for p in e.patterns}
    listed = [
      k
      for t in BOOKING_TEMPLATES
      if t["direction"] == "expense" and t["vat_treatment"] == "reverse_charge" and (t.get("reverse_charge_supplier_type") or "eu_business") == "eu_business"
      for k in t["keywords"]
      if k in outside_eu
    ]
    assert sorted(listed) == awaiting_founder_call

  # crm#1498: card rows from sellers abroad were proposed with Swedish moms because the 25 % software template listed
  # them by name, and Google Ads' card text matched only that template's 'google'.
  @pytest.mark.parametrize("text", ["GOOGLE*ADS5845275194,CC GOOGLE.COM,IE", "GOOGLE *ADS1234", "Google Ads", "FACEBK *ABC123"])
  @BOOKING_TEMPLATES_HEAD
  def test_proposes_reverse_charge_for_online_ads_billed_from_ireland(self, text: str) -> None:
    assert _top_id(text) == "marketing_online_ads_eu"

  @pytest.mark.parametrize("text", ["ADOBE *ADOBE,DUBLIN,IE", "MICROSOFT-G193484448", "SLACK T0123", "DROPBOX*ABC"])
  @BOOKING_TEMPLATES_HEAD
  def test_proposes_the_eu_template_for_software_billed_from_the_eu(self, text: str) -> None:
    assert _top_id(text) == "it_saas_eu"
    assert _top_id(text, 5734) == "it_saas_eu"

  @pytest.mark.parametrize("text", ["NOTION LABS", "FIGMA", "ATLASSIAN", "1PASSWORD"])
  @BOOKING_TEMPLATES_HEAD
  def test_proposes_the_non_eu_template_for_software_billed_from_outside_the_eu(self, text: str) -> None:
    assert _top_id(text) == "it_saas_non_eu"
    assert _top_id(text, 5734) == "it_saas_non_eu"

  @BOOKING_TEMPLATES_HEAD
  def test_lists_on_the_25_software_template_no_vendor_the_counterpart_directory_places_abroad(self) -> None:
    abroad = []
    for k in _template("it_saas_subscription")["keywords"]:
      entry = match_seed_text(k)
      if entry and entry.country and entry.country != "SE":
        abroad.append(k)
    assert abroad == []

  @pytest.mark.parametrize("text", ["LOOPIA AB", "LOOPIA AB,VASTERAAS,SE", "BINERO"])
  @BOOKING_TEMPLATES_HEAD
  def test_proposes_swedish_vat_for_a_swedish_web_host_or_domain_not_reverse_charge(self, text: str) -> None:
    t = _top_for(text)
    assert t is not None
    assert t["id"] == "it_saas_subscription"
    assert _lines_for(t) == [{"account": "2641", "debit": 200, "credit": 0, "box": "ruta48"}]

  @BOOKING_TEMPLATES_HEAD
  def test_lists_no_vendor_the_counterpart_directory_places_in_sweden_on_a_foreign_supplier_reverse_charge_template(self) -> None:
    swedish = {p for e in DIRECTORY_SEED if e.country == "SE" for p in e.patterns}
    listed = [
      f"{t['id']}:{k}"
      for t in BOOKING_TEMPLATES
      if t["direction"] == "expense" and t["vat_treatment"] == "reverse_charge" and t.get("reverse_charge_supplier_type") != "swedish_business"
      for k in t["keywords"]
      if k in swedish
    ]
    assert listed == []
