"""src/lib/invoices/__tests__/vat-rules.test.ts, vat-rules-country.test.ts and vat-rules-invoice-override.test.ts
(invoicing.api.13): the customer-side VAT rules of a sales invoice (api.invoices.vat_rules, ported early by
invoicing.api.01). The vat module's country helpers run as their TS fakes while they are stubs (conftest)."""

from typing import Any

import pytest
from api.bookkeeping.service import get_revenue_account
from api.invoices.vat_rules import (
  EU_GOODS_SUPPLY_NOTICE,
  EU_REVERSE_CHARGE_NOTICE,
  EXPORT_GOODS_NOTICE_SV,
  ResolvedInvoiceVatRules,
  VatRateOption,
  VatRule,
  calculate_total,
  calculate_vat,
  explain_vat_treatment,
  format_vat_rate,
  get_article_vat_rate_adoption_set,
  get_available_vat_rates,
  get_moms_ruta_description,
  get_permitted_vat_rates,
  get_vat_rules,
  get_vat_summary_from_items,
  get_vat_treatment_for_rate,
  get_vat_treatment_label,
  is_reverse_charge_customer,
  requires_swedish_vat_acknowledgement,
  resolve_invoice_vat_rules,
)
from api.reports.service import ACCOUNT_RUTA

REVERSE_CHARGE_OPTION = VatRateOption(0, "0% (omvänd skattskyldighet)", "reverse_charge")
EXPORT_OPTION = VatRateOption(0, "0% (export)", "export")


def rates(options: list[VatRateOption]) -> list[float]:
  return [o.rate for o in options]


def treatments(options: list[VatRateOption]) -> list[str]:
  return [o.treatment for o in options]


# ── vat-rules.test.ts ────────────────────────────────────────────────────────────────────────────────────────────


class TestGetAvailableVatRates:
  def test_returns_all_4_swedish_rates_for_individual_customer(self) -> None:
    offered = get_available_vat_rates("individual")
    assert len(offered) == 4
    assert rates(offered) == [25, 12, 6, 0]
    assert treatments(offered) == ["standard_25", "reduced_12", "reduced_6", "exempt"]

  def test_returns_all_4_swedish_rates_for_swedish_business(self) -> None:
    offered = get_available_vat_rates("swedish_business")
    assert len(offered) == 4
    assert rates(offered) == [25, 12, 6, 0]

  def test_returns_only_reverse_charge_0_for_eu_business_with_validated_vat(self) -> None:
    assert get_available_vat_rates("eu_business", True) == [REVERSE_CHARGE_OPTION]

  def test_returns_all_4_rates_for_eu_business_without_validated_vat(self) -> None:
    # ML compliance: must charge Swedish VAT when VAT number not validated
    offered = get_available_vat_rates("eu_business", False)
    assert len(offered) == 4
    assert rates(offered) == [25, 12, 6, 0]

  def test_returns_only_export_0_for_non_eu_business(self) -> None:
    assert get_available_vat_rates("non_eu_business") == [EXPORT_OPTION]

  def test_defaults_vat_number_validated_to_false(self) -> None:
    assert len(get_available_vat_rates("eu_business")) == 4

  def test_does_not_gate_on_seller_vat_registration_status(self) -> None:
    # ML 16 kap. 23 § (faktureringsmoms): the picker offers the full customer-type-based rate set.
    offered = get_available_vat_rates("swedish_business")
    assert len(offered) == 4
    assert rates(offered) == [25, 12, 6, 0]


class TestGetPermittedVatRates:
  def test_matches_the_offered_set_for_domestic_customer_types(self) -> None:
    for customer_type in ["individual", "swedish_business"]:
      assert get_permitted_vat_rates(customer_type) == get_available_vat_rates(customer_type)
    assert get_permitted_vat_rates("eu_business", False) == get_available_vat_rates("eu_business", False)

  def test_permits_swedish_rates_for_a_validated_eu_business_taxed_where_performed(self) -> None:
    assert rates(get_permitted_vat_rates("eu_business", True)) == [0, 25, 12, 6]

  def test_permits_swedish_rates_for_a_non_eu_business_taxed_where_performed(self) -> None:
    assert rates(get_permitted_vat_rates("non_eu_business")) == [0, 25, 12, 6]

  def test_keeps_the_0_reverse_charge_export_option_first_so_the_default_stays_0(self) -> None:
    assert get_permitted_vat_rates("eu_business", True)[0] == REVERSE_CHARGE_OPTION
    assert get_permitted_vat_rates("non_eu_business")[0] == EXPORT_OPTION

  def test_does_not_widen_the_picker_default(self) -> None:
    assert len(get_available_vat_rates("eu_business", True)) == 1
    assert len(get_available_vat_rates("non_eu_business")) == 1


class TestGetVatTreatmentForRate:
  def test_maps_25_to_standard_25(self) -> None:
    assert get_vat_treatment_for_rate(25) == "standard_25"

  def test_maps_12_to_reduced_12(self) -> None:
    assert get_vat_treatment_for_rate(12) == "reduced_12"

  def test_maps_6_to_reduced_6(self) -> None:
    assert get_vat_treatment_for_rate(6) == "reduced_6"

  def test_maps_0_to_exempt(self) -> None:
    assert get_vat_treatment_for_rate(0) == "exempt"

  def test_defaults_unknown_rates_to_standard_25(self) -> None:
    assert get_vat_treatment_for_rate(15) == "standard_25"
    assert get_vat_treatment_for_rate(99) == "standard_25"


class TestGetVatRules:
  def test_returns_standard_25_rate_25_ruta_05_for_individual(self) -> None:
    assert get_vat_rules("individual") == VatRule("standard_25", 25, "05")

  def test_returns_standard_25_rate_25_ruta_05_for_swedish_business(self) -> None:
    assert get_vat_rules("swedish_business") == VatRule("standard_25", 25, "05")

  def test_returns_reverse_charge_rate_0_ruta_39_for_eu_business_with_validated_vat(self) -> None:
    rules = get_vat_rules("eu_business", True)
    assert (rules.treatment, rules.rate, rules.moms_ruta) == ("reverse_charge", 0, "39")
    assert "Article 196" in (rules.reverse_charge_text or "")
    assert "2006/112/EC" in (rules.reverse_charge_text or "")

  def test_returns_standard_25_rate_25_ruta_05_for_eu_business_without_validated_vat(self) -> None:
    assert get_vat_rules("eu_business", False) == VatRule("standard_25", 25, "05")

  def test_returns_export_rate_0_ruta_40_for_non_eu_business(self) -> None:
    rules = get_vat_rules("non_eu_business")
    assert (rules.treatment, rules.rate, rules.moms_ruta) == ("export", 0, "40")
    assert "ML 6 kap. 33 §" in (rules.reverse_charge_text or "")

  def test_defaults_to_standard_25_for_unknown_customer_type(self) -> None:
    assert get_vat_rules("unknown_type") == VatRule("standard_25", 25, "05")

  def test_does_not_gate_on_seller_vat_registration_status(self) -> None:
    rules = get_vat_rules("swedish_business")
    assert (rules.rate, rules.treatment, rules.moms_ruta) == (25, "standard_25", "05")


class TestCalculateVat:
  def test_calculates_25_of_10000(self) -> None:
    assert calculate_vat(10000, 25) == 2500

  def test_calculates_12_of_5000(self) -> None:
    assert calculate_vat(5000, 12) == 600

  def test_calculates_6_of_3000(self) -> None:
    assert calculate_vat(3000, 6) == 180

  def test_calculates_0_of_10000(self) -> None:
    assert calculate_vat(10000, 0) == 0

  def test_rounds_correctly_99_99_at_25(self) -> None:
    # Math.round(99.99 * 25) / 100 = Math.round(2499.75) / 100 = 25
    assert calculate_vat(99.99, 25) == 25


class TestCalculateTotal:
  def test_returns_subtotal_plus_vat_rounded(self) -> None:
    assert calculate_total(10000, 25) == 12500

  def test_handles_0_vat_total_equals_subtotal(self) -> None:
    assert calculate_total(5000, 0) == 5000


class TestFormatVatRate:
  def test_formats_25(self) -> None:
    assert format_vat_rate(25) == "25%"

  def test_formats_0(self) -> None:
    assert format_vat_rate(0) == "0%"


class TestGetVatTreatmentLabel:
  def test_returns_correct_swedish_label_for_each_treatment(self) -> None:
    assert get_vat_treatment_label("standard_25") == "25% moms"
    assert get_vat_treatment_label("reduced_12") == "12% moms"
    assert get_vat_treatment_label("reduced_6") == "6% moms"
    assert get_vat_treatment_label("reverse_charge") == "Omvänd skattskyldighet (0%)"
    assert get_vat_treatment_label("export") == "Export (0%)"
    assert get_vat_treatment_label("exempt") == "Momsfritt"


class TestGetVatSummaryFromItems:
  def test_returns_single_rate_info_when_all_items_have_same_rate(self) -> None:
    result = get_vat_summary_from_items([{"vat_rate": 25}, {"vat_rate": 25}])
    assert (result["isMixed"], result["rate"], result["treatment"], result["label"]) == (False, 25, "standard_25", "25% moms")

  def test_returns_is_mixed_true_when_items_have_different_rates(self) -> None:
    result = get_vat_summary_from_items([{"vat_rate": 25}, {"vat_rate": 12}])
    assert (result["isMixed"], result["rate"], result["treatment"], result["label"]) == (True, None, None, "Blandade momssatser")

  def test_treats_null_vat_rate_as_0(self) -> None:
    result = get_vat_summary_from_items([{"vat_rate": None}, {"vat_rate": None}])
    assert (result["isMixed"], result["rate"], result["treatment"]) == (False, 0, "exempt")


class TestGetMomsRutaDescription:
  def test_maps_ruta_05(self) -> None:
    assert get_moms_ruta_description("05") == "Utgående moms 25%"

  def test_maps_ruta_39(self) -> None:
    assert get_moms_ruta_description("39") == "Försäljning av tjänster till annat EU-land"

  def test_maps_ruta_40(self) -> None:
    assert get_moms_ruta_description("40") == "Export utanför EU"

  def test_returns_the_ruta_string_itself_for_unknown_rutor(self) -> None:
    assert get_moms_ruta_description("99") == "99"


class TestGetArticleVatRateAdoptionSet:
  def test_adopts_nothing_for_a_vat_validated_eu_business(self) -> None:
    assert len(get_article_vat_rate_adoption_set("eu_business", True)) == 0

  def test_adopts_nothing_for_a_non_eu_business(self) -> None:
    assert len(get_article_vat_rate_adoption_set("non_eu_business", False)) == 0

  def test_adopts_the_full_domestic_set_for_a_swedish_business(self) -> None:
    assert sorted(get_article_vat_rate_adoption_set("swedish_business", False)) == [0, 6, 12, 25]

  def test_adopts_the_full_domestic_set_for_an_eu_business_without_validated_vat(self) -> None:
    assert 25 in get_article_vat_rate_adoption_set("eu_business", False)

  def test_is_always_a_subset_of_the_permitted_set(self) -> None:
    combos = [("individual", False), ("swedish_business", False), ("eu_business", False), ("eu_business", True), ("non_eu_business", False)]
    for customer_type, validated in combos:
      permitted = set(rates(get_permitted_vat_rates(customer_type, validated)))
      for rate in get_article_vat_rate_adoption_set(customer_type, validated):
        assert rate in permitted


EU_UNVALIDATED: dict[str, Any] = {
  "id": "cust-de",
  "customer_type": "eu_business",
  "vat_number": "DE123456789",
  "vat_number_validated": False,
  "country": "DE",
}


def codes(warnings: list[dict[str, Any]]) -> list[str]:
  return [w["code"] for w in warnings]


class TestExplainVatTreatment:
  def test_names_the_unvalidated_vat_number_as_the_reason_an_eu_business_gets_swedish_vat(self) -> None:
    warnings = explain_vat_treatment(EU_UNVALIDATED, [25])
    assert len(warnings) == 1
    assert warnings[0]["code"] == "EU_BUSINESS_VAT_NUMBER_NOT_VALIDATED"
    assert warnings[0]["message_sv"] == (
      "Omvänd skattskyldighet tillämpas inte: momsnumret är inte validerat. Fakturan får svensk moms tills momsnumret har kontrollerats mot VIES "
      + "(ML 6 kap. 34 §)."
    )
    assert "Reverse charge is not applied: the VAT number is not validated" in warnings[0]["message_en"]
    remediation = warnings[0]["remediation"]
    assert remediation["tool"] == "gnubok_update_customer"
    assert remediation["args"] == {"customer_id": "cust-de", "vat_number": "DE123456789"}

  def test_says_so_even_when_every_line_is_0(self) -> None:
    assert codes(explain_vat_treatment(EU_UNVALIDATED, [0])) == ["EU_BUSINESS_VAT_NUMBER_NOT_VALIDATED"]

  def test_distinguishes_a_missing_vat_number_from_an_unvalidated_one(self) -> None:
    assert codes(explain_vat_treatment({**EU_UNVALIDATED, "vat_number": None}, [25])) == ["EU_BUSINESS_VAT_NUMBER_MISSING"]
    assert explain_vat_treatment({**EU_UNVALIDATED, "vat_number": "   "}, [25])[0]["code"] == "EU_BUSINESS_VAT_NUMBER_MISSING"

  def test_names_country_se_as_the_reason_when_a_validated_eu_business_is_established_in_sweden(self) -> None:
    warnings = explain_vat_treatment({**EU_UNVALIDATED, "vat_number_validated": True, "country": "SE"}, [25])
    assert codes(warnings) == ["EU_BUSINESS_COUNTRY_IS_SE"]
    # The country check comes first: a Swedish address wins over the number.
    assert explain_vat_treatment({**EU_UNVALIDATED, "country": "Sverige"}, [25])[0]["code"] == "EU_BUSINESS_COUNTRY_IS_SE"

  def test_stays_silent_for_a_validated_eu_business_on_0_lines(self) -> None:
    assert explain_vat_treatment({**EU_UNVALIDATED, "vat_number_validated": True}, [0, 0]) == []
    assert explain_vat_treatment({**EU_UNVALIDATED, "vat_number_validated": True}, []) == []

  def test_warns_without_blocking_about_a_swedish_rate_to_a_validated_eu_business(self) -> None:
    warnings = explain_vat_treatment({**EU_UNVALIDATED, "vat_number_validated": True}, [0, 12, 25])
    assert len(warnings) == 1
    assert warnings[0]["code"] == "SWEDISH_VAT_TO_REVERSE_CHARGE_CUSTOMER"
    assert "Svensk moms (12 % och 25 %)" in warnings[0]["message_sv"]
    assert "ML 6 kap." in warnings[0]["message_sv"]
    assert "Swedish VAT (12 % and 25 %)" in warnings[0]["message_en"]

  def test_warns_about_a_swedish_rate_to_a_non_eu_business_silent_on_export_0(self) -> None:
    non_eu = {"customer_type": "non_eu_business", "country": "US"}
    assert explain_vat_treatment(non_eu, [0]) == []
    warnings = explain_vat_treatment(non_eu, [12])
    assert codes(warnings) == ["SWEDISH_VAT_TO_EXPORT_CUSTOMER"]
    assert "Svensk moms (12 %)" in warnings[0]["message_sv"]

  def test_has_nothing_to_say_about_domestic_customers(self) -> None:
    assert explain_vat_treatment({"customer_type": "swedish_business", "country": "SE"}, [25, 12]) == []
    assert explain_vat_treatment({"customer_type": "individual", "country": "SE"}, [25]) == []

  def test_never_contradicts_the_rule(self) -> None:
    blocked = {"EU_BUSINESS_VAT_NUMBER_MISSING", "EU_BUSINESS_VAT_NUMBER_NOT_VALIDATED", "EU_BUSINESS_COUNTRY_IS_SE"}
    for customer_type in ["individual", "swedish_business", "eu_business", "non_eu_business"]:
      for validated in [True, False]:
        for country in ["DE", "SE", None, "Deutschland"]:
          for vat_number in ["DE123456789", None]:
            found = codes(
              explain_vat_treatment({"customer_type": customer_type, "vat_number_validated": validated, "country": country, "vat_number": vat_number}, [25])
            )
            treatment = get_vat_rules(customer_type, validated, country).treatment
            says_blocked = any(code in blocked for code in found)
            is_blocked = customer_type == "eu_business" and treatment != "reverse_charge"
            assert says_blocked == is_blocked, f"{customer_type}/{validated}/{country}/{vat_number}"

  def test_treats_a_validated_row_without_a_vat_number_as_reverse_charged(self) -> None:
    validated_no_number = {"customer_type": "eu_business", "vat_number_validated": True, "country": "DE"}
    assert explain_vat_treatment(validated_no_number, [0]) == []
    assert codes(explain_vat_treatment(validated_no_number, [12])) == ["SWEDISH_VAT_TO_REVERSE_CHARGE_CUSTOMER"]

  def test_never_returns_more_than_one_warning(self) -> None:
    for line_rates in [[25], [0], [25, 12, 6, 0]]:
      assert len(explain_vat_treatment(EU_UNVALIDATED, line_rates)) <= 1
      assert len(explain_vat_treatment({**EU_UNVALIDATED, "vat_number_validated": True}, line_rates)) <= 1


class TestRequiresSwedishVatAcknowledgement:
  EU = {k: v for k, v in EU_UNVALIDATED.items() if k != "id"}

  def test_asks_for_the_tick_only_when_reverse_charge_is_blocked_and_swedish_vat_is_charged(self) -> None:
    assert requires_swedish_vat_acknowledgement(explain_vat_treatment(self.EU, [25]), [25]) is True
    assert requires_swedish_vat_acknowledgement(explain_vat_treatment({**self.EU, "vat_number": None}, [12]), [12]) is True
    assert requires_swedish_vat_acknowledgement(explain_vat_treatment({**self.EU, "vat_number_validated": True, "country": "SE"}, [25]), [25]) is True

  def test_does_not_ask_on_an_all_0_invoice(self) -> None:
    assert requires_swedish_vat_acknowledgement(explain_vat_treatment(self.EU, [0]), [0]) is False

  def test_does_not_ask_for_the_taxed_where_performed_warnings(self) -> None:
    validated = {**self.EU, "vat_number_validated": True}
    assert requires_swedish_vat_acknowledgement(explain_vat_treatment(validated, [12]), [12]) is False
    non_eu = {"customer_type": "non_eu_business", "country": "US"}
    assert requires_swedish_vat_acknowledgement(explain_vat_treatment(non_eu, [25]), [25]) is False
    assert requires_swedish_vat_acknowledgement([], [25]) is False


# ── vat-rules-country.test.ts: reverse charge requires an EU country other than Sweden (#2025) ─────────────────────


class TestReverseChargeRequiresAnEuCountryOtherThanSweden:
  def test_grants_reverse_charge_to_a_validated_eu_business_in_another_eu_country(self) -> None:
    assert is_reverse_charge_customer("eu_business", True, "DE") is True
    rules = get_vat_rules("eu_business", True, "DE")
    assert (rules.treatment, rules.rate, rules.moms_ruta) == ("reverse_charge", 0, "39")
    assert treatments(get_available_vat_rates("eu_business", True, "DE")) == ["reverse_charge"]
    assert get_permitted_vat_rates("eu_business", True, "DE")[0].treatment == "reverse_charge"
    assert len(get_article_vat_rate_adoption_set("eu_business", True, "DE")) == 0

  def test_refuses_reverse_charge_when_the_country_is_sweden(self) -> None:
    assert is_reverse_charge_customer("eu_business", True, "SE") is False
    rules = get_vat_rules("eu_business", True, "SE")
    assert (rules.treatment, rules.rate, rules.moms_ruta) == ("standard_25", 25, "05")
    assert rates(get_available_vat_rates("eu_business", True, "SE")) == [25, 12, 6, 0]
    # The permitted set is the domestic set, not "0% first plus the Swedish rates".
    assert treatments(get_permitted_vat_rates("eu_business", True, "SE")) == ["standard_25", "reduced_12", "reduced_6", "exempt"]
    assert get_article_vat_rate_adoption_set("eu_business", True, "SE") == {25, 12, 6, 0}

  def test_keeps_reverse_charge_for_a_validated_number_with_a_non_eu_address(self) -> None:
    assert get_vat_rules("eu_business", True, "CH").treatment == "reverse_charge"
    assert get_vat_rules("eu_business", True, "MC").treatment == "reverse_charge"
    assert get_vat_rules("eu_business", True, "GB").treatment == "reverse_charge"

  def test_reads_a_legacy_country_name_the_same_way_as_its_code(self) -> None:
    assert get_vat_rules("eu_business", True, "Sweden").treatment == "standard_25"
    assert get_vat_rules("eu_business", True, "Germany").treatment == "reverse_charge"

  def test_keeps_the_pre_2026_09_behaviour_when_the_country_is_unknown(self) -> None:
    assert get_vat_rules("eu_business", True).treatment == "reverse_charge"
    assert get_vat_rules("eu_business", True, None).treatment == "reverse_charge"
    assert get_vat_rules("eu_business", True, "Deutschland (Bayern)").treatment == "reverse_charge"

  def test_does_not_touch_export_or_domestic_customers(self) -> None:
    assert get_vat_rules("non_eu_business", False, "SE").treatment == "export"
    assert get_vat_rules("swedish_business", True, "DE").treatment == "standard_25"
    assert get_vat_rules("eu_business", False, "DE").treatment == "standard_25"


# ── vat-rules-invoice-override.test.ts: per-invoice VAT treatment (#2906) ─────────────────────────────────────────

SWEDISH_BUSINESS: dict[str, Any] = {
  "id": "c-se",
  "customer_type": "swedish_business",
  "vat_number": "SE556677889901",
  "vat_number_validated": True,
  "country": "SE",
}
GERMAN_BUSINESS: dict[str, Any] = {
  "id": "c-de",
  "customer_type": "eu_business",
  "vat_number": "DE811234567",
  "vat_number_validated": True,
  "country": "DE",
}
NORWEGIAN_BUSINESS: dict[str, Any] = {
  "id": "c-no",
  "customer_type": "non_eu_business",
  "vat_number": None,
  "vat_number_validated": False,
  "country": "NO",
}
CONSUMER: dict[str, Any] = {
  "id": "c-ind",
  "customer_type": "individual",
  "vat_number": None,
  "vat_number_validated": False,
  "country": "SE",
}


def refused(code: str, details: dict[str, Any]) -> ResolvedInvoiceVatRules:
  return ResolvedInvoiceVatRules(ok=False, code=code, details=details)


def resolve(customer: dict[str, Any], treatment: str | None, country: str | None) -> ResolvedInvoiceVatRules:
  return resolve_invoice_vat_rules(customer, {"vat_treatment": treatment, "delivery_country": country})


@pytest.mark.parametrize(
  "customer", [SWEDISH_BUSINESS, GERMAN_BUSINESS, NORWEGIAN_BUSINESS, CONSUMER], ids=["swedish_business", "eu_business", "non_eu", "individual"]
)
def test_without_a_statement_the_customer_decides_exactly_as_before(customer: dict[str, Any]) -> None:
  for override in [None, {"vat_treatment": None, "delivery_country": None}]:
    expected = ResolvedInvoiceVatRules(
      ok=True,
      rules=get_vat_rules(customer["customer_type"], customer["vat_number_validated"], customer["country"]),
      permitted_rates=get_permitted_vat_rates(customer["customer_type"], customer["vat_number_validated"], customer["country"]),
      explain_from_customer=True,
    )
    assert resolve_invoice_vat_rules(customer, override) == expected


class TestExportOfGoods:
  def test_a_swedish_buyer_with_goods_shipped_to_norway_is_an_export(self) -> None:
    resolved = resolve(SWEDISH_BUSINESS, "export", "NO")
    assert resolved.ok and not resolved.explain_from_customer
    assert resolved.rules == VatRule("export", 0, "36", EXPORT_GOODS_NOTICE_SV)
    # Only 0 % on the priced lines: a Swedish-VAT supply is a separate invoice.
    assert rates(resolved.permitted_rates) == [0]

  def test_does_not_depend_on_who_the_buyer_is(self) -> None:
    assert resolve(CONSUMER, "export", "US").ok is True
    resolved = resolve(NORWEGIAN_BUSINESS, "export", "NO")
    assert resolved.ok and resolved.rules is not None and resolved.rules.moms_ruta == "36"

  @pytest.mark.parametrize("country", ["DE", "SE", "FI", "MC", "XI"])
  def test_is_refused_for_goods_that_stay_in_the_eu_goods_area(self, country: str) -> None:
    assert resolve(SWEDISH_BUSINESS, "export", country) == refused(
      "INVOICE_VAT_TREATMENT_DELIVERY_COUNTRY_MISMATCH", {"vat_treatment": "export", "delivery_country": country, "required": "outside_eu"}
    )

  @pytest.mark.parametrize(("treatment", "country"), [("export", "ZZ"), ("export", "QQ"), (None, "XX"), ("reverse_charge", "AA")])
  def test_refuses_an_unassigned_delivery_country(self, treatment: str | None, country: str) -> None:
    assert resolve(SWEDISH_BUSINESS, treatment, country) == refused(
      "INVOICE_VAT_TREATMENT_DELIVERY_COUNTRY_MISMATCH", {"vat_treatment": treatment, "delivery_country": country, "required": "assigned_iso_country"}
    )

  def test_still_accepts_xk_kosovo_as_an_export_destination(self) -> None:
    resolved = resolve(SWEDISH_BUSINESS, "export", "XK")
    assert resolved.ok and resolved.rules is not None and resolved.rules.moms_ruta == "36"

  def test_without_a_destination_is_only_the_services_export_the_customer_already_has(self) -> None:
    resolved = resolve(NORWEGIAN_BUSINESS, "export", None)
    assert resolved.ok and resolved.explain_from_customer
    assert resolved.rules is not None and (resolved.rules.treatment, resolved.rules.moms_ruta) == ("export", "40")
    assert resolve(SWEDISH_BUSINESS, "export", None) == refused(
      "INVOICE_VAT_TREATMENT_DELIVERY_COUNTRY_REQUIRED", {"vat_treatment": "export", "delivery_country": None, "customer_vat_treatment": "standard_25"}
    )

  def test_reads_a_lower_case_code_and_the_vies_spellings(self) -> None:
    resolved = resolve(SWEDISH_BUSINESS, "export", "no")
    assert resolved.ok and resolved.rules is not None and resolved.rules.moms_ruta == "36"
    # UK is the customary spelling of GB (outside the EU), EL of Greece (inside).
    assert resolve(SWEDISH_BUSINESS, "export", "UK").ok is True
    assert resolve(SWEDISH_BUSINESS, "export", "EL").ok is False


class TestIntraEuSupplyOfGoods:
  def test_goods_to_another_member_state_for_a_buyer_with_a_validated_vat_number_there(self) -> None:
    resolved = resolve(GERMAN_BUSINESS, "reverse_charge", "DE")
    assert resolved.ok and not resolved.explain_from_customer
    assert resolved.rules == VatRule("reverse_charge", 0, "35", EU_GOODS_SUPPLY_NOTICE)
    assert rates(resolved.permitted_rates) == [0]
    # Not the services notice: that one cites Article 196, the reverse charge on services.
    assert EU_GOODS_SUPPLY_NOTICE != EU_REVERSE_CHARGE_NOTICE
    assert "Unionsintern leverans" in EU_GOODS_SUPPLY_NOTICE
    assert "Article 138" in EU_GOODS_SUPPLY_NOTICE

  def test_accepts_a_swedish_buyer_whose_card_carries_its_validated_vat_number_from_the_destination_state(self) -> None:
    resolved = resolve({**SWEDISH_BUSINESS, "vat_number": "DE811234567"}, "reverse_charge", "DE")
    assert resolved.ok and resolved.rules is not None and resolved.rules.moms_ruta == "35"

  @pytest.mark.parametrize(
    ("customer", "reason"),
    [
      (SWEDISH_BUSINESS, "not_another_member_state"),
      ({**GERMAN_BUSINESS, "vat_number": None, "vat_number_validated": False}, "missing"),
      ({**GERMAN_BUSINESS, "vat_number_validated": False}, "not_validated"),
      ({**CONSUMER, "vat_number": "DE811234567", "vat_number_validated": True}, "private_person"),
      ({**GERMAN_BUSINESS, "vat_number": "811234567"}, "not_another_member_state"),
    ],
    ids=["swedish-vat-number", "no-vat-number", "not-validated", "private-person", "no-country-prefix"],
  )
  def test_is_refused_for_a_buyer_without_the_vat_number(self, customer: dict[str, Any], reason: str) -> None:
    resolved = resolve(customer, "reverse_charge", "DE")
    assert (resolved.ok, resolved.code) == (False, "INVOICE_VAT_TREATMENT_BUYER_VAT_NUMBER_REQUIRED")
    assert resolved.details is not None
    assert (resolved.details["vat_treatment"], resolved.details["delivery_country"], resolved.details["reason"]) == ("reverse_charge", "DE", reason)

  @pytest.mark.parametrize("country", ["SE", "NO", "US"])
  def test_is_refused_when_the_goods_do_not_go_to_another_member_state(self, country: str) -> None:
    assert resolve(GERMAN_BUSINESS, "reverse_charge", country) == refused(
      "INVOICE_VAT_TREATMENT_DELIVERY_COUNTRY_MISMATCH",
      {"vat_treatment": "reverse_charge", "delivery_country": country, "required": "other_eu_member_state"},
    )

  def test_counts_northern_ireland_and_monaco_as_inside_the_eu_for_goods(self) -> None:
    assert resolve(GERMAN_BUSINESS, "reverse_charge", "XI").ok is True
    assert resolve(GERMAN_BUSINESS, "reverse_charge", "MC").ok is True

  def test_without_a_destination_is_only_the_services_reverse_charge_the_customer_already_has(self) -> None:
    resolved = resolve(GERMAN_BUSINESS, "reverse_charge", None)
    assert resolved.ok and resolved.rules is not None
    assert (resolved.rules.treatment, resolved.rules.moms_ruta, resolved.rules.reverse_charge_text) == ("reverse_charge", "39", EU_REVERSE_CHARGE_NOTICE)
    resolved = resolve(SWEDISH_BUSINESS, "reverse_charge", None)
    assert (resolved.ok, resolved.code) == (False, "INVOICE_VAT_TREATMENT_DELIVERY_COUNTRY_REQUIRED")


class TestStandard:
  def test_is_always_allowed_and_lets_the_lines_carry_25_12_6_or_0(self) -> None:
    for customer in [SWEDISH_BUSINESS, GERMAN_BUSINESS, NORWEGIAN_BUSINESS, CONSUMER]:
      for country in [None, "SE", "DE", "NO"]:
        resolved = resolve(customer, "standard", country)
        assert resolved.ok and not resolved.explain_from_customer
        assert resolved.rules is not None and (resolved.rules.treatment, resolved.rules.rate, resolved.rules.moms_ruta) == ("standard_25", 25, "05")
        assert rates(resolved.permitted_rates) == [25, 12, 6, 0]


class TestADeliveryCountryAloneImpliesTheGoodsTreatment:
  def test_se_swedish_vat_even_for_a_foreign_business(self) -> None:
    resolved = resolve(GERMAN_BUSINESS, None, "SE")
    assert resolved.ok and resolved.rules is not None and (resolved.rules.treatment, resolved.rules.moms_ruta) == ("standard_25", "05")

  def test_outside_the_eu_export_of_goods(self) -> None:
    resolved = resolve(SWEDISH_BUSINESS, None, "NO")
    assert resolved.ok and resolved.rules is not None and (resolved.rules.treatment, resolved.rules.moms_ruta) == ("export", "36")

  def test_another_member_state_an_intra_eu_supply_refused_without_the_buyer_vat_number(self) -> None:
    resolved = resolve(GERMAN_BUSINESS, None, "DE")
    assert resolved.ok and resolved.rules is not None and (resolved.rules.treatment, resolved.rules.moms_ruta) == ("reverse_charge", "35")
    resolved = resolve(CONSUMER, None, "DE")
    assert (resolved.ok, resolved.code) == (False, "INVOICE_VAT_TREATMENT_BUYER_VAT_NUMBER_REQUIRED")
    assert resolved.details is not None and (resolved.details["vat_treatment"], resolved.details["reason"]) == ("reverse_charge", "private_person")


@pytest.mark.parametrize(
  ("customer", "override"),
  [
    (SWEDISH_BUSINESS, {"vat_treatment": "export", "delivery_country": "NO"}),
    (GERMAN_BUSINESS, {"vat_treatment": "reverse_charge", "delivery_country": "DE"}),
    (GERMAN_BUSINESS, None),
    (NORWEGIAN_BUSINESS, None),
    (SWEDISH_BUSINESS, {"vat_treatment": "standard", "delivery_country": None}),
  ],
  ids=["export-of-goods", "intra-eu-goods", "eu-services", "export-services", "domestic"],
)
def test_the_header_ruta_and_the_booked_revenue_account_always_agree(customer: dict[str, Any], override: dict[str, Any] | None) -> None:
  # moms_ruta is written from the rule; the momsdeklaration reads the account the booking picks (ACCOUNT_RUTA).
  resolved = resolve_invoice_vat_rules(customer, override)
  assert resolved.ok and resolved.rules is not None
  account = get_revenue_account(resolved.rules.treatment, "aktiebolag", {"goods": bool((override or {}).get("delivery_country"))})
  assert ACCOUNT_RUTA[account]["box"] == f"ruta{resolved.rules.moms_ruta}"
