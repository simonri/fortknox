"""Port of src/lib/bookkeeping/__tests__/rot-rut-rules.test.ts (72): the ROT/RUT rates, the per-line deduction on labor
incl. moms, the SEK conversion, claim completeness and the yearly-ceiling warnings (api.invoices.rot_rut_rules)."""

import re
from typing import Any

from api.common.format import intl_decimal
from api.invoices.rot_rut_rules import (
  COMBINED_MAX,
  DEDUCTION_LINE_ERRORS,
  HOUSEWORK_TYPE_VALUES,
  ROT_MAX,
  ROT_PERCENT,
  ROT_WORK_TYPES,
  RUT_MAX,
  RUT_PERCENT,
  RUT_WORK_TYPES,
  article_deduction_prefill,
  compute_deduction,
  compute_deduction_totals_by_kind,
  compute_invoice_deduction_total,
  compute_line_deductions,
  deduction_cap_warnings,
  deduction_sek_converter,
  deduction_to_sek,
  deduction_type_for_work_type,
  normalize_housework_type,
  parse_article_housework_type,
  validate_deduction_lines,
  validate_invoice,
  work_type_label,
)


def sv(n: float) -> str:
  """The warning-text formatter's sv-SE figure, whichever group separator the ICU build picks."""
  return intl_decimal(n, locale="sv-SE", minimum_fraction_digits=2, maximum_fraction_digits=2)


def nothing() -> dict[str, Any]:
  return {"deductionType": None, "workType": None}


class TestConstants:
  def test_uses_the_2026_statutory_rates(self) -> None:
    assert (ROT_PERCENT, RUT_PERCENT, ROT_MAX, RUT_MAX) == (0.30, 0.50, 50000, 75000)


class TestComputeDeduction:
  def test_standard_rot_10_000_kr_labor_gives_3_000_kr_deduction(self) -> None:
    assert compute_deduction({"unit_price": 10000, "quantity": 1, "deduction_type": "rot"}) == 3000

  def test_standard_rut_5_000_kr_labor_gives_2_500_kr_deduction(self) -> None:
    assert compute_deduction({"unit_price": 5000, "quantity": 1, "deduction_type": "rut"}) == 2500

  def test_no_deduction_type_gives_0(self) -> None:
    assert compute_deduction({"unit_price": 10000, "quantity": 1}) == 0

  def test_null_deduction_type_gives_0(self) -> None:
    assert compute_deduction({"unit_price": 10000, "quantity": 1, "deduction_type": None}) == 0

  def test_negative_or_zero_amount_gives_0(self) -> None:
    assert compute_deduction({"unit_price": 0, "quantity": 1, "deduction_type": "rot"}) == 0
    assert compute_deduction({"unit_price": -100, "quantity": 1, "deduction_type": "rut"}) == 0

  def test_quantity_above_1_with_rot(self) -> None:
    assert compute_deduction({"unit_price": 500, "quantity": 20, "deduction_type": "rot"}) == 3000

  def test_rounds_to_two_decimals(self) -> None:
    # 333.33 * 0.5 = 166.665 -> 166.67 (banker's rounding off)
    assert compute_deduction({"unit_price": 333.33, "quantity": 1, "deduction_type": "rut"}) == 166.67

  def test_caps_at_line_total_even_if_percent_goes_off_defensive(self) -> None:
    # 0.01 * 0.5 = 0.005 -> rounds to 0.01 = line_total. OK, capped.
    assert compute_deduction({"unit_price": 0.01, "quantity": 1, "deduction_type": "rut"}) == 0.01


class TestComputeDeductionInclVat:
  """The base is labor cost INCLUDING VAT (HUSFL 6-9 §§)."""

  def test_skatteverket_worked_example_18_000_kr_at_25_pct_rot_30_pct_is_6_750(self) -> None:
    assert compute_deduction({"unit_price": 18000, "quantity": 1, "deduction_type": "rot", "vat_rate": 25}) == 6750

  def test_rut_50_pct_of_labor_incl_moms_1_000_kr_at_25_pct_is_625(self) -> None:
    assert compute_deduction({"unit_price": 1000, "quantity": 1, "deduction_type": "rut", "vat_rate": 25}) == 625

  def test_respects_the_line_rate_1_000_kr_at_12_pct_rot_336(self) -> None:
    assert compute_deduction({"unit_price": 1000, "quantity": 1, "deduction_type": "rot", "vat_rate": 12}) == 336

  def test_vat_rate_0_null_and_undefined_all_mean_momsfri_labor(self) -> None:
    base = {"unit_price": 10000, "quantity": 1, "deduction_type": "rot"}
    assert compute_deduction({**base, "vat_rate": 0}) == 3000
    assert compute_deduction({**base, "vat_rate": None}) == 3000
    assert compute_deduction(base) == 3000

  def test_reproduces_the_stored_per_line_vat_amount_rounding_before_applying_the_percent(self) -> None:
    # 333.33 @ 25%: stored vat_amount = round2(83.3325) = 83.33, base 416.66, RUT 50% = 208.33.
    assert compute_deduction({"unit_price": 333.33, "quantity": 1, "deduction_type": "rut", "vat_rate": 25}) == 208.33

  def test_quantity_above_1_with_vat_20_x_500_kr_at_25_pct_rot_3_750(self) -> None:
    assert compute_deduction({"unit_price": 500, "quantity": 20, "deduction_type": "rot", "vat_rate": 25}) == 3750


def _half_up(ore_times_percent: int) -> int:
  """Integer öre: a remainder of 50 hundredths of an öre is a tie that rounds up."""
  return (ore_times_percent + 50) // 100


class TestComputeDeductionExactHalfOreRoundsUp:
  def test_rot_30_pct_1_000_28_kr_plus_moms_deducts_375_11(self) -> None:
    # 1250.35 * 0.3 is 375.10499999999996 in doubles.
    assert compute_deduction({"unit_price": 1000.28, "quantity": 1, "deduction_type": "rot", "vat_rate": 25}) == 375.11

  def test_rut_50_pct_1_000_28_kr_plus_moms_deducts_625_18(self) -> None:
    assert compute_deduction({"unit_price": 1000.28, "quantity": 1, "deduction_type": "rut", "vat_rate": 25}) == 625.18

  def test_keeps_that_ore_on_a_foreign_currency_invoice(self) -> None:
    rot = {"unit_price": 1000.28, "quantity": 1, "deduction_type": "rot", "vat_rate": 25}
    assert compute_line_deductions([rot], "EUR") == [375.11]

  def test_a_sek_claim_follows_the_ore_rounded_line(self) -> None:
    # 1 025,59 + 256,40 moms = 1 281,99 kr; RUT 50 % is exactly 640,995.
    rut = {"unit_price": 1025.59, "quantity": 1, "deduction_type": "rut", "vat_rate": 25}
    assert compute_deduction(rut) == 641
    assert compute_line_deductions([rut], "SEK") == [641]

  def test_equals_the_exact_share_on_every_ore_amount_up_to_200_kr_with_and_without_moms(self) -> None:
    mismatches = []
    for net_ore in range(1, 20_001):
      for vat_rate in (0, 25):
        incl_vat_ore = net_ore + _half_up(net_ore * vat_rate)
        for kind, percent in (("rot", 30), ("rut", 50)):
          got = compute_deduction({"unit_price": net_ore / 100, "quantity": 1, "deduction_type": kind, "vat_rate": vat_rate})
          if got != _half_up(incl_vat_ore * percent) / 100:
            mismatches.append((kind, net_ore, vat_rate, got))
    assert mismatches == []


class TestComputeInvoiceDeductionTotal:
  def test_sums_on_the_incl_moms_base_when_rates_are_present(self) -> None:
    items = [
      {"unit_price": 18000, "quantity": 1, "deduction_type": "rot", "vat_rate": 25},  # 6 750
      {"unit_price": 1000, "quantity": 1, "deduction_type": "rut", "vat_rate": 25},  # 625
      {"unit_price": 2000, "quantity": 1, "vat_rate": 25},  # not flagged
    ]
    assert compute_invoice_deduction_total(items, "SEK") == 7375

  def test_mixed_rot_line_plus_non_eligible_line_only_rot_generates_deduction(self) -> None:
    items = [{"unit_price": 10000, "quantity": 1, "deduction_type": "rot"}, {"unit_price": 2000, "quantity": 1}]
    assert compute_invoice_deduction_total(items, "SEK") == 3000

  def test_mixed_rot_plus_rut_lines_sum_independently(self) -> None:
    items = [{"unit_price": 10000, "quantity": 1, "deduction_type": "rot"}, {"unit_price": 4000, "quantity": 1, "deduction_type": "rut"}]
    assert compute_invoice_deduction_total(items, "SEK") == 5000

  def test_all_non_eligible_gives_0(self) -> None:
    assert compute_invoice_deduction_total([{"unit_price": 1000, "quantity": 1}, {"unit_price": 2000, "quantity": 1}], "SEK") == 0


# 670 kr + 25 % moms = 837,50; RUT 50 % = 418,75 per line.
RUT_670 = {"unit_price": 670, "quantity": 1, "deduction_type": "rut", "vat_rate": 25}


class TestComputeLineDeductions:
  """Whole kronor per claim, as Skatteverket pays."""

  def test_a_rut_invoice_of_837_50_claims_418_kr(self) -> None:
    assert compute_deduction(RUT_670) == 418.75
    assert compute_line_deductions([RUT_670], "SEK") == [418]
    assert compute_invoice_deduction_total([RUT_670], "SEK") == 418

  def test_takes_the_ore_off_the_largest_line_so_the_lines_add_up_to_the_claim(self) -> None:
    items = [RUT_670, {"unit_price": 100, "quantity": 1, "deduction_type": "rut", "vat_rate": 25}]  # 418,75 and 62,50
    assert compute_line_deductions(items, "SEK") == [418.5, 62.5]
    assert compute_invoice_deduction_total(items, "SEK") == 481

  def test_spreads_the_ore_over_several_lines_when_the_largest_is_too_small_to_take_them_all(self) -> None:
    items = [
      {"unit_price": 0.8, "quantity": 1, "deduction_type": "rut", "vat_rate": 25},  # 0,50
      {"unit_price": 0.4, "quantity": 1, "deduction_type": "rut", "vat_rate": 25},  # 0,25
    ]
    # 0,75 kr claims 0 kr: every line ends at 0, none below.
    assert compute_line_deductions(items, "SEK") == [0, 0]

  def test_rounds_rot_and_rut_as_separate_claims_and_leaves_other_lines_at_0(self) -> None:
    items = [
      {"unit_price": 1001, "quantity": 1, "deduction_type": "rot", "vat_rate": 25},  # 375,38
      RUT_670,
      {"unit_price": 2000, "quantity": 1, "vat_rate": 25},
    ]
    assert compute_line_deductions(items, "SEK") == [375, 418, 0]

  def test_keeps_a_whole_krona_deduction_as_it_is(self) -> None:
    assert compute_line_deductions([{"unit_price": 10000, "quantity": 1, "deduction_type": "rot", "vat_rate": 25}], "SEK") == [3750]

  def test_keeps_the_ore_on_a_foreign_currency_invoice(self) -> None:
    assert compute_line_deductions([RUT_670], "EUR") == [418.75]

  def test_gron_teknik_per_installation_type_capped_at_its_rate_of_the_whole_krona_cost(self) -> None:
    # 810,72 + 25 % moms = 1 013,40 kr; 15 % = 152,01. 15 % of 1 013 kr = 151,95, so the claim requests 151.
    solar = {"unit_price": 810.72, "quantity": 1, "vat_rate": 25, "deduction_type": "gron_teknik", "work_type": "INSTALLATION_SOLCELLER"}
    charger = {"unit_price": 670, "quantity": 1, "vat_rate": 25, "deduction_type": "gron_teknik", "work_type": "INSTALLATION_LADDPUNKT"}
    assert compute_deduction(solar) == 152.01
    assert compute_line_deductions([solar, charger], "SEK") == [151, 418]


class TestComputeDeductionTotalsByKind:
  def test_separates_rot_and_rut(self) -> None:
    items = [
      {"unit_price": 10000, "quantity": 1, "deduction_type": "rot"},  # 3 000
      {"unit_price": 4000, "quantity": 1, "deduction_type": "rut"},  # 2 000
      {"unit_price": 2000, "quantity": 1, "deduction_type": "rot"},  # 600
    ]
    assert compute_deduction_totals_by_kind(items) == {"rot": 3600, "rut": 2000}


class TestDeductionSekConverter:
  def test_sek_or_no_context_is_an_identity_conversion(self) -> None:
    assert deduction_to_sek(3000) == 3000
    assert deduction_to_sek(3000, {"currency": "SEK"}) == 3000
    assert deduction_to_sek(3000, {"currency": None}) == 3000
    assert deduction_to_sek(3000, {"currency": "sek", "exchangeRate": 99}) == 3000

  def test_converts_with_the_booking_rate_ore_rounded_like_the_1513_debit(self) -> None:
    assert deduction_to_sek(625, {"currency": "EUR", "exchangeRate": 11.4}) == 7125
    assert deduction_to_sek(2083.33, {"currency": "EUR", "exchangeRate": 11.4}) == 23749.96
    assert deduction_to_sek(100, {"currency": "eur", "exchangeRate": 11.4}) == 1140

  def test_returns_null_for_a_foreign_currency_with_no_usable_rate(self) -> None:
    assert deduction_to_sek(625, {"currency": "EUR"}) is None
    assert deduction_to_sek(625, {"currency": "EUR", "exchangeRate": None}) is None
    assert deduction_to_sek(625, {"currency": "EUR", "exchangeRate": 0}) is None
    assert deduction_to_sek(625, {"currency": "EUR", "exchangeRate": -1}) is None
    assert deduction_to_sek(625, {"currency": "EUR", "exchangeRate": float("nan")}) is None
    assert deduction_sek_converter({"currency": "EUR"}) is None


class TestValidateInvoice:
  def test_errors_when_rot_rut_but_personnummer_missing(self) -> None:
    result = validate_invoice([{"unit_price": 5000, "quantity": 1, "deduction_type": "rut"}], False, True)
    assert "Personnummer krävs för ROT/RUT-avdrag." in result.errors

  def test_errors_when_rot_but_housing_designation_missing(self) -> None:
    result = validate_invoice([{"unit_price": 5000, "quantity": 1, "deduction_type": "rot"}], True, False)
    assert "Fastighetsbeteckning krävs för ROT-avdrag." in result.errors

  def test_rut_without_housing_designation_gives_no_error(self) -> None:
    items = [{"unit_price": 5000, "quantity": 1, "deduction_type": "rut", "work_type": "STAD", "labor_hours": 4}]
    assert validate_invoice(items, True, False).errors == []

  def test_no_deduction_lines_gives_no_errors_regardless_of_metadata(self) -> None:
    assert validate_invoice([{"unit_price": 5000, "quantity": 1}], False, False).errors == []

  def test_warns_about_rot_cap_when_invoice_alone_exceeds_50_000(self) -> None:
    items = [{"unit_price": 200000, "quantity": 1, "deduction_type": "rot", "work_type": "BYGG", "labor_hours": 100}]  # 60 000
    result = validate_invoice(items, True, True)
    assert result.errors == []
    assert len(result.warnings) > 0
    assert re.search("ROT", result.warnings[0])
    assert re.search("50", result.warnings[0])

  def test_warns_about_rut_cap_when_invoice_alone_exceeds_75_000(self) -> None:
    result = validate_invoice([{"unit_price": 200000, "quantity": 1, "deduction_type": "rut"}], True, True)  # 100 000
    assert len(result.warnings) > 0
    assert re.search("RUT", result.warnings[0])
    assert re.search("75", result.warnings[0])

  def test_no_warning_when_total_under_cap(self) -> None:
    assert validate_invoice([{"unit_price": 10000, "quantity": 1, "deduction_type": "rot"}], True, True).warnings == []

  def test_sek_cap_warning_wording_is_unchanged(self) -> None:
    items = [{"unit_price": 200000, "quantity": 1, "deduction_type": "rot"}]  # 60 000
    expected = (
      f"ROT-avdraget på denna faktura ({sv(60000)} kr) överstiger årsmaximum {intl_decimal(ROT_MAX, locale='sv-SE')} kr. "
      + "Kunden behöver kontrollera sitt återstående utrymme själv."
    )
    assert validate_invoice(items, True, True).warnings == [expected]
    # Passing the currency explicitly must not change a character.
    assert validate_invoice(items, True, True, {"currency": "SEK"}).warnings == [expected]


class TestValidateInvoiceForeignCurrency:
  def test_warns_when_the_sek_value_breaches_the_cap_even_though_the_foreign_figure_does_not(self) -> None:
    # 6 000 EUR avdrag looks tiny next to 50 000, but is 68 400 kr.
    items = [{"unit_price": 20000, "quantity": 1, "deduction_type": "rot", "work_type": "BYGG", "labor_hours": 10}]
    result = validate_invoice(items, True, True, {"currency": "EUR", "exchangeRate": 11.4})
    assert len(result.warnings) == 1
    assert f"{sv(6000)} EUR = {sv(68400)} kr" in result.warnings[0]
    assert "överstiger årsmaximum" in result.warnings[0]

  def test_stays_quiet_when_the_sek_value_is_under_the_cap_although_the_foreign_figure_is_not(self) -> None:
    # 55 000 NOK avdrag is 49 500 kr: under the 50 000 kr ceiling.
    result = validate_invoice([{"unit_price": 183333.33, "quantity": 1, "deduction_type": "rot"}], True, True, {"currency": "NOK", "exchangeRate": 0.9})
    assert result.warnings == []

  def test_never_labels_a_foreign_amount_kr(self) -> None:
    result = validate_invoice([{"unit_price": 250000, "quantity": 1, "deduction_type": "rut"}], True, True, {"currency": "EUR", "exchangeRate": 11.4})
    assert f"{sv(125000)} EUR" in result.warnings[0]
    assert f"({sv(125000)} kr)" not in result.warnings[0]

  def test_says_the_cap_could_not_be_checked_when_the_invoice_has_no_rate(self) -> None:
    items = [{"unit_price": 20000, "quantity": 1, "deduction_type": "rot", "work_type": "BYGG", "labor_hours": 10}]
    result = validate_invoice(items, True, True, {"currency": "EUR"})
    assert result.errors == []
    assert len(result.warnings) == 1
    assert f"{sv(6000)} EUR" in result.warnings[0]
    assert "kan inte stämmas av" in result.warnings[0]
    assert "saknar växelkurs" in result.warnings[0]
    assert "överstiger" not in result.warnings[0]

  def test_reports_rot_and_rut_separately_on_the_same_foreign_invoice(self) -> None:
    items = [
      {"unit_price": 20000, "quantity": 1, "deduction_type": "rot"},  # 6 000 EUR = 68 400 kr
      {"unit_price": 20000, "quantity": 1, "deduction_type": "rut"},  # 10 000 EUR = 114 000 kr
    ]
    result = validate_invoice(items, True, True, {"currency": "EUR", "exchangeRate": 11.4})
    assert len(result.warnings) == 2
    assert "ROT-avdraget" in result.warnings[0]
    assert "RUT-avdraget" in result.warnings[1]


class TestDeductionTypeForWorkType:
  def test_maps_rot_codes_to_rot_and_rut_codes_to_rut(self) -> None:
    assert deduction_type_for_work_type("BYGG") == "rot"
    assert deduction_type_for_work_type("VVS") == "rot"
    assert deduction_type_for_work_type("STAD") == "rut"
    # IT-tjänster moved from the rot list to rut 2026-07: the mapping must follow the lists.
    assert deduction_type_for_work_type("IT") == "rut"
    assert deduction_type_for_work_type("TVATT") == "rut"

  def test_maps_unknown_or_absent_codes_to_null(self) -> None:
    for code in (None, ""):
      assert deduction_type_for_work_type(code) is None
    assert deduction_type_for_work_type("SNICKERI") is None


class TestParseArticleHouseworkType:
  def test_a_skatteverket_code_decides_both_kind_and_work_type(self) -> None:
    assert parse_article_housework_type("STAD") == {"deductionType": "rut", "workType": "STAD"}
    assert parse_article_housework_type("BYGG") == {"deductionType": "rot", "workType": "BYGG"}
    # Case-insensitive: the API stores upper-case, but older writers did not.
    assert parse_article_housework_type(" malning ") == {"deductionType": "rot", "workType": "MALNING"}

  def test_the_bare_kind_decides_the_kind_only(self) -> None:
    # The exact prod value behind the 2026-08-17 report: a "RUT" article pre-filled nothing.
    assert parse_article_housework_type("RUT") == {"deductionType": "rut", "workType": None}
    assert parse_article_housework_type("rot") == {"deductionType": "rot", "workType": None}

  def test_anything_else_is_not_a_housework_flag(self) -> None:
    # '0'/'1' are what a boolean "Rot" CSV column produced on prod.
    for value in ("0", "1", "Ja", "SNICKERI", "", None):
      assert parse_article_housework_type(value) == nothing()


class TestArticleDeductionPrefill:
  def test_a_service_article_pre_fills_its_housework_flag(self) -> None:
    assert article_deduction_prefill({"type": "tjanst", "housework_type": "BYGG"}) == {"deductionType": "rot", "workType": "BYGG"}
    assert article_deduction_prefill({"type": "tjanst", "housework_type": "RUT"}) == {"deductionType": "rut", "workType": None}

  def test_a_goods_article_never_pre_fills_rot_rut_the_deduction_is_on_labor_only(self) -> None:
    for flag in ("ROT", "RUT", "EL", "BYGG", "STAD"):
      assert article_deduction_prefill({"type": "vara", "housework_type": flag}) == nothing()

  def test_no_flag_means_no_deduction_whatever_the_type(self) -> None:
    assert article_deduction_prefill({"type": "tjanst", "housework_type": None}) == nothing()
    assert article_deduction_prefill({"type": "vara", "housework_type": None}) == nothing()

  def test_an_article_without_a_known_type_falls_back_to_its_flag(self) -> None:
    assert article_deduction_prefill({"housework_type": "STAD"}) == {"deductionType": "rut", "workType": "STAD"}


class TestNormalizeHouseworkType:
  def test_canonicalises_to_the_code_the_bare_kind_or_null(self) -> None:
    assert normalize_housework_type("stad") == "STAD"
    assert normalize_housework_type("Rut") == "RUT"
    assert normalize_housework_type("1") is None
    assert normalize_housework_type("") is None
    assert normalize_housework_type(None) is None

  def test_accepts_exactly_the_two_kinds_plus_every_code_in_both_lists(self) -> None:
    assert len(HOUSEWORK_TYPE_VALUES) == 2 + len(ROT_WORK_TYPES) + len(RUT_WORK_TYPES)
    for value in HOUSEWORK_TYPE_VALUES:
      assert normalize_housework_type(value) == value


class TestWorkTypeLabel:
  def test_returns_the_skatteverket_label_for_known_codes_and_null_otherwise(self) -> None:
    assert work_type_label("STAD") == "Städning"
    assert work_type_label("VVS") == "VVS-arbete"
    assert work_type_label("RUT") is None
    assert work_type_label(None) is None


class TestValidateDeductionLines:
  def test_requires_an_arbetstyp_and_hours_on_every_deduction_line_once_per_message(self) -> None:
    errors = validate_deduction_lines(
      [{"unit_price": 500, "quantity": 2, "deduction_type": "rut"}, {"unit_price": 500, "quantity": 2, "deduction_type": "rot"}]
    )
    assert errors == [DEDUCTION_LINE_ERRORS["workTypeMissing"], DEDUCTION_LINE_ERRORS["hoursMissing"]]

  def test_a_work_type_from_the_other_list_is_a_mismatch_not_a_pass(self) -> None:
    errors = validate_deduction_lines([{"unit_price": 500, "quantity": 2, "deduction_type": "rut", "work_type": "BYGG", "labor_hours": 2}])
    assert errors == [DEDUCTION_LINE_ERRORS["workTypeMismatch"]]

  def test_schablontjanster_need_no_hours_everything_else_needs_hours_above_0(self) -> None:
    assert validate_deduction_lines([{"unit_price": 500, "quantity": 1, "deduction_type": "rut", "work_type": "TVATT"}]) == []
    assert validate_deduction_lines([{"unit_price": 500, "quantity": 1, "deduction_type": "rut", "work_type": "STAD", "labor_hours": 0}]) == [
      DEDUCTION_LINE_ERRORS["hoursMissing"]
    ]
    assert validate_deduction_lines([{"unit_price": 500, "quantity": 1, "deduction_type": "rut", "work_type": "STAD", "labor_hours": 2.5}]) == []

  def test_non_deduction_lines_are_ignored(self) -> None:
    assert validate_deduction_lines([{"unit_price": 500, "quantity": 1}]) == []

  def test_validate_invoice_folds_the_line_errors_in(self) -> None:
    result = validate_invoice([{"unit_price": 5000, "quantity": 1, "deduction_type": "rut"}], True, False)
    assert DEDUCTION_LINE_ERRORS["workTypeMissing"] in result.errors
    assert DEDUCTION_LINE_ERRORS["hoursMissing"] in result.errors


class TestDeductionCapWarnings:
  """The combined ceiling and prior-year accumulation."""

  def test_combined_max_is_the_shared_75_000_kr_ceiling(self) -> None:
    assert COMBINED_MAX == 75000

  def test_rot_40_000_plus_rut_40_000_on_one_invoice_trips_only_the_combined_ceiling(self) -> None:
    warnings = deduction_cap_warnings({"rot": 40000, "rut": 40000})
    assert len(warnings) == 1
    assert f"gemensamma årsmaximum {intl_decimal(COMBINED_MAX, locale='sv-SE')} kr" in warnings[0]
    assert f"{sv(80000)} kr" in warnings[0]

  def test_a_rut_breach_alone_does_not_add_a_redundant_combined_warning(self) -> None:
    warnings = deduction_cap_warnings({"rot": 1000, "rut": 80000})
    assert len(warnings) == 1
    assert warnings[0].startswith("RUT-avdraget")

  def test_rot_alone_above_50_000_trips_rot_only(self) -> None:
    warnings = deduction_cap_warnings({"rot": 60000, "rut": 0})
    assert len(warnings) == 1
    assert warnings[0].startswith("ROT-avdraget")

  def test_prior_deductions_this_year_push_a_modest_invoice_over_the_ceiling(self) -> None:
    # 3 x 20 000 kr ROT to the same person: the third invoice is the one that breaks 50 000.
    [warning] = deduction_cap_warnings({"rot": 20000, "rut": 0}, None, {"rot": 40000, "rut": 0})
    assert f"plus tidigare avdrag i år ({sv(40000)} kr)" in warning
    assert deduction_cap_warnings({"rot": 20000, "rut": 0}, None, {"rot": 20000, "rut": 0}) == []
    # Prior RUT + this ROT: the combined ceiling binds across kinds.
    [combined] = deduction_cap_warnings({"rot": 20000, "rut": 0}, None, {"rot": 0, "rut": 60000})
    assert "gemensamma årsmaximum" in combined

  def test_foreign_currency_without_a_rate_says_so_and_never_fabricates_a_combined_check(self) -> None:
    warnings = deduction_cap_warnings({"rot": 4000, "rut": 4000}, {"currency": "EUR"})
    assert len(warnings) == 2
    assert all("saknar växelkurs" in w for w in warnings)

  def test_validate_invoice_forwards_prior_year_totals(self) -> None:
    items = [{"unit_price": 20000, "quantity": 1, "deduction_type": "rot", "work_type": "BYGG", "labor_hours": 10}]
    result = validate_invoice(items, True, True, None, {"rot": 48000, "rut": 0})
    assert len(result.warnings) == 1
    assert "plus tidigare avdrag" in result.warnings[0]
