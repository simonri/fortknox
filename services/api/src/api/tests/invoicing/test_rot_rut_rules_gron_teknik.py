"""Port of src/lib/bookkeeping/__tests__/rot-rut-rules-gron-teknik.test.ts (33): skattereduktion för grön teknik next to
ROT/RUT in api.invoices.rot_rut_rules.

Rules from Skatteverket, "Så fungerar skattereduktionen för grön teknik" (företag, checked 2026-09-30): 15 % for
solceller, 50 % for lagring and laddningspunkt, of arbete och material including moms, at most 50 000 kr per person and
year on top of the ROT/RUT ceiling.
"""

import re
from typing import Any

from api.common.format import intl_decimal
from api.invoices.rot_rut_rules import (
  ARTICLE_HOUSEWORK_TYPE_VALUES,
  COMBINED_MAX,
  DEDUCTION_LINE_ERRORS,
  DEDUCTION_TYPE_LABELS,
  DEDUCTION_TYPES,
  GRON_TEKNIK_INVOICE_ERRORS,
  GRON_TEKNIK_MAX,
  GRON_TEKNIK_WORK_TYPES,
  HOUSEWORK_TYPE_VALUES,
  HUS_DEDUCTION_TYPES,
  ROT_MAX,
  ROT_PERCENT,
  RUT_MAX,
  RUT_PERCENT,
  article_deduction_prefill,
  compute_deduction,
  compute_deduction_totals_by_kind,
  compute_invoice_deduction_total,
  deduction_cap_warnings,
  deduction_kinds_of,
  deduction_line_issues,
  deduction_percent,
  deduction_type_for_work_type,
  gron_teknik_claim_ceiling,
  is_deduction_type,
  normalize_housework_type,
  parse_article_housework_type,
  validate_deduction_lines,
  validate_invoice,
  work_type_label,
)
from api.invoices.service import DeductionLineIssue


def sv(n: float) -> str:
  return intl_decimal(n, locale="sv-SE", minimum_fraction_digits=2, maximum_fraction_digits=2)


def solar(**overrides: Any) -> dict[str, Any]:
  return {"unit_price": 10000, "quantity": 1, "vat_rate": 25, "deduction_type": "gron_teknik", "work_type": "INSTALLATION_SOLCELLER", **overrides}


class TestConstants:
  def test_uses_the_verified_rates_codes_and_ceiling(self) -> None:
    assert GRON_TEKNIK_MAX == 50000
    assert [(w["code"], w["percent"]) for w in GRON_TEKNIK_WORK_TYPES] == [
      ("INSTALLATION_SOLCELLER", 0.15),
      ("INSTALLATION_LAGRING", 0.5),
      ("INSTALLATION_LADDPUNKT", 0.5),
    ]
    assert list(DEDUCTION_TYPES) == ["rot", "rut", "gron_teknik"]
    assert list(HUS_DEDUCTION_TYPES) == ["rot", "rut"]

  def test_labels_every_kind_and_rot_rut_exactly_as_before(self) -> None:
    assert sorted(DEDUCTION_TYPE_LABELS) == sorted(DEDUCTION_TYPES)
    assert DEDUCTION_TYPE_LABELS["rot"]["ledger"] == "ROT-avdrag"
    assert DEDUCTION_TYPE_LABELS["rut"]["ledger"] == "RUT-avdrag"
    assert DEDUCTION_TYPE_LABELS["gron_teknik"]["ledger"] == "Skattereduktion grön teknik"
    assert DEDUCTION_TYPE_LABELS["rot"]["capSubject"] == "ROT-avdraget"

  def test_is_deduction_type_and_deduction_kinds_of_know_exactly_the_three_kinds(self) -> None:
    assert is_deduction_type("gron_teknik") is True
    assert is_deduction_type("GRON_TEKNIK") is False
    assert is_deduction_type(None) is False
    items = [{"deduction_type": "gron_teknik"}, {"deduction_type": None}, {"deduction_type": "rot"}, {"deduction_type": "x"}]
    assert deduction_kinds_of(items) == ["rot", "gron_teknik"]


class TestDeductionPercent:
  def test_rot_and_rut_take_the_kind_rate_whatever_the_work_type(self) -> None:
    assert deduction_percent("rot", None) == ROT_PERCENT
    assert deduction_percent("rot", "BYGG") == ROT_PERCENT
    assert deduction_percent("rot", "INSTALLATION_LAGRING") == ROT_PERCENT
    assert deduction_percent("rut", "STAD") == RUT_PERCENT

  def test_gron_teknik_takes_the_installation_type_rate_and_has_none_without_one(self) -> None:
    assert deduction_percent("gron_teknik", "INSTALLATION_SOLCELLER") == 0.15
    assert deduction_percent("gron_teknik", "INSTALLATION_LAGRING") == 0.5
    assert deduction_percent("gron_teknik", "INSTALLATION_LADDPUNKT") == 0.5
    assert deduction_percent("gron_teknik", " INSTALLATION_LADDPUNKT ") == 0.5
    assert deduction_percent("gron_teknik", None) is None
    assert deduction_percent("gron_teknik", "BYGG") is None
    assert deduction_percent(None, "INSTALLATION_SOLCELLER") is None


class TestComputeDeduction:
  """Grön teknik on arbete och material incl. moms."""

  def test_10_000_kr_at_25_pct_moms_1_875_kr_for_solceller_6_250_kr_for_lagring_and_laddpunkt(self) -> None:
    assert compute_deduction(solar()) == 1875
    assert compute_deduction(solar(work_type="INSTALLATION_LAGRING")) == 6250
    assert compute_deduction(solar(work_type="INSTALLATION_LADDPUNKT")) == 6250

  def test_deducts_on_the_net_line_after_a_discount_and_on_the_net_when_there_is_no_moms(self) -> None:
    # 10 000 - 10 % = 9 000, + 25 % = 11 250, 15 % = 1 687,50
    assert compute_deduction(solar(discount_percent=10)) == 1687.5
    assert compute_deduction(solar(vat_rate=0)) == 1500

  def test_gives_0_without_a_valid_installation_type_never_another_kind_rate(self) -> None:
    assert compute_deduction(solar(work_type=None)) == 0
    no_work_type = solar()
    del no_work_type["work_type"]
    assert compute_deduction(no_work_type) == 0
    assert compute_deduction(solar(work_type="BYGG")) == 0
    assert compute_deduction(solar(work_type="SOLCELLER")) == 0

  def test_regression_rot_and_rut_compute_the_same_deduction_as_before_whatever_the_work_type(self) -> None:
    # The 2026 rates on the same 10 000 kr + 25 % moms line: ROT 30 %, RUT 50 %.
    line = {"unit_price": 10000, "quantity": 1, "vat_rate": 25}
    assert compute_deduction({**line, "deduction_type": "rot"}) == 3750
    assert compute_deduction({**line, "deduction_type": "rot", "work_type": "BYGG"}) == 3750
    assert compute_deduction({**line, "deduction_type": "rot", "work_type": "INSTALLATION_SOLCELLER"}) == 3750
    assert compute_deduction({**line, "deduction_type": "rut"}) == 6250
    assert compute_deduction({"unit_price": 18000, "quantity": 1, "vat_rate": 25, "deduction_type": "rot"}) == 6750
    # Pinned from the pre-grön-teknik implementation (origin/main fbfea61a9).
    assert compute_deduction({"unit_price": 333.33, "quantity": 3, "vat_rate": 25, "discount_percent": 5, "deduction_type": "rut"}) == 593.75
    total = compute_invoice_deduction_total(
      [
        {**line, "deduction_type": "rot", "work_type": "EL"},
        {"unit_price": 4000, "quantity": 1, "vat_rate": 25, "deduction_type": "rut", "work_type": "STAD"},
        {"unit_price": 2000, "quantity": 1, "vat_rate": 25},
      ],
      "SEK",
    )
    assert total == 6250


class TestSkatteverketWorkedExample:
  """Sol AB, solceller: arbetskostnad 20 000, materialkostnad 174 000 and övriga kostnader 6 000 kr, all incl. 25 %
  moms, total 200 000 kr of which moms 40 000. 15 % of arbete och material incl. moms: 29 100; the customer pays
  170 900."""

  def test_gives_a_29_100_kr_reduction_and_170_900_kr_to_pay(self) -> None:
    lines = [solar(unit_price=16000), solar(unit_price=139200), {"unit_price": 4800, "quantity": 1, "vat_rate": 25, "deduction_type": None}]
    total_incl_vat = 0.0
    for line in lines:
      total_incl_vat += line["unit_price"] * line["quantity"] * 1.25
    reduction = compute_invoice_deduction_total(lines, "SEK")
    assert total_incl_vat == 200000
    assert reduction == 29100
    assert total_incl_vat - reduction == 170900


class TestGronTeknikCreditInWholeKronor:
  def test_credits_no_more_than_the_rate_of_the_price_with_its_ore_dropped(self) -> None:
    # SFS 2020:1066 5 §: 1 002.80 + 250.70 moms = 1 253.50 states kostnad 1 253, and 15 % of that is 187.95: 187.
    assert compute_invoice_deduction_total([solar(unit_price=1002.8)], "SEK") == 187
    assert gron_teknik_claim_ceiling(0.15, 1253.5) == 187
    assert gron_teknik_claim_ceiling(0.5, 1251.99) == 625


class TestComputeDeductionTotalsByKind:
  def test_keeps_the_rot_rut_shape_when_no_gron_teknik_line_exists(self) -> None:
    totals = compute_deduction_totals_by_kind([{"unit_price": 10000, "quantity": 1, "deduction_type": "rot"}])
    assert totals == {"rot": 3000, "rut": 0}
    assert "gron_teknik" not in totals

  def test_adds_a_gron_teknik_bucket_of_its_own(self) -> None:
    totals = compute_deduction_totals_by_kind(
      [solar(), solar(work_type="INSTALLATION_LAGRING", unit_price=2000), {"unit_price": 1000, "quantity": 1, "vat_rate": 25}]
    )
    assert totals == {"rot": 0, "rut": 0, "gron_teknik": 3125}


SUBJECT = "Skattereduktionen för grön teknik"


class TestDeductionCapWarnings:
  """The grön teknik ceiling is its own."""

  def test_warns_above_50_000_kr_and_not_at_exactly_50_000_kr(self) -> None:
    assert deduction_cap_warnings({"rot": 0, "rut": 0, "gron_teknik": 50000}) == []
    # Above the ceiling on its own: no headroom can absorb it, so the advice names the consequence.
    assert deduction_cap_warnings({"rot": 0, "rut": 0, "gron_teknik": 50000.01}) == [
      f"{SUBJECT} på denna faktura ({sv(50000.01)} kr) överstiger årsmaximum {intl_decimal(GRON_TEKNIK_MAX, locale='sv-SE')} kr. "
      + "Skatteverket betalar inte ut mer än så per person och år, så den del som överstiger det får kunden betala."
    ]

  def test_adds_prior_gron_teknik_of_the_year_and_only_gron_teknik(self) -> None:
    assert deduction_cap_warnings({"rot": 0, "rut": 0, "gron_teknik": 20000}, None, {"rot": 0, "rut": 0, "gron_teknik": 35000}) == [
      f"{SUBJECT} på denna faktura ({sv(20000)} kr) plus tidigare skattereduktion för grön teknik i år ({sv(35000)} kr) "
      + f"överstiger årsmaximum {intl_decimal(GRON_TEKNIK_MAX, locale='sv-SE')} kr. Kunden behöver kontrollera sitt återstående utrymme själv."
    ]
    # Prior ROT/RUT does not eat into the grön teknik headroom.
    assert deduction_cap_warnings({"rot": 0, "rut": 0, "gron_teknik": 45000}, None, {"rot": 50000, "rut": 25000}) == []

  def test_does_not_consume_rot_rut_headroom_full_rot_rut_plus_full_gron_teknik_warns_about_nothing(self) -> None:
    assert deduction_cap_warnings({"rot": 40000, "rut": 30000, "gron_teknik": 50000}) == []
    assert (COMBINED_MAX, ROT_MAX, RUT_MAX) == (75000, 50000, 75000)

  def test_says_the_ceiling_cannot_be_checked_on_a_foreign_invoice_without_a_rate(self) -> None:
    warnings = deduction_cap_warnings({"rot": 0, "rut": 0, "gron_teknik": 1000}, {"currency": "EUR"})
    assert len(warnings) == 1
    assert re.match("^Skattereduktionen för grön teknik på denna faktura", warnings[0])
    assert "kan inte stämmas av" in warnings[0]

  def test_converts_a_foreign_gron_teknik_amount_before_comparing(self) -> None:
    warnings = deduction_cap_warnings({"rot": 0, "rut": 0, "gron_teknik": 5000}, {"currency": "EUR", "exchangeRate": 11})
    assert f"{sv(5000)} EUR = {sv(55000)} kr" in warnings[0]

  def test_leaves_rot_rut_output_byte_identical_whether_gron_teknik_is_absent_or_zero(self) -> None:
    for totals in ({"rot": 60000, "rut": 0}, {"rot": 40000, "rut": 40000}, {"rot": 1000, "rut": 80000}):
      assert deduction_cap_warnings({**totals, "gron_teknik": 0}) == deduction_cap_warnings(totals)
      assert deduction_cap_warnings({**totals, "gron_teknik": 0}, None, {"rot": 1, "rut": 1, "gron_teknik": 0}) == deduction_cap_warnings(
        totals, None, {"rot": 1, "rut": 1}
      )


def labour(**overrides: Any) -> dict[str, Any]:
  return {**solar(), "labor_hours": 8, **overrides}


def material(**overrides: Any) -> dict[str, Any]:
  return {**solar(unit_price=40000), "labor_hours": None, **overrides}


class TestDeductionLineIssues:
  def test_a_material_row_without_hours_passes_when_a_row_of_the_same_installation_has_hours(self) -> None:
    assert validate_deduction_lines([labour(), material()]) == []

  def test_an_installation_type_without_hours_on_any_row_fails_anchored_on_its_first_row(self) -> None:
    assert validate_deduction_lines([material(), material()]) == [DEDUCTION_LINE_ERRORS["gronTeknikHoursMissing"]]
    issues = deduction_line_issues(
      [
        {"line_type": "product", "deduction_type": "gron_teknik", "work_type": "INSTALLATION_SOLCELLER", "labor_hours": 4},
        {"line_type": "product", "deduction_type": "gron_teknik", "work_type": "INSTALLATION_LAGRING", "labor_hours": None},
        {"line_type": "product", "deduction_type": "gron_teknik", "work_type": "INSTALLATION_LAGRING", "labor_hours": 0},
      ]
    )
    assert issues == [DeductionLineIssue(1, "labor_hours", "gronTeknikHoursMissing")]

  def test_each_installation_type_needs_its_own_hours(self) -> None:
    assert validate_deduction_lines([labour(), material(work_type="INSTALLATION_LAGRING")]) == [DEDUCTION_LINE_ERRORS["gronTeknikHoursMissing"]]
    assert validate_deduction_lines([labour(), labour(work_type="INSTALLATION_LAGRING"), material(work_type="INSTALLATION_LAGRING")]) == []

  def test_requires_a_gron_teknik_installation_type_on_every_flagged_row(self) -> None:
    assert validate_deduction_lines([labour(work_type=None)]) == [DEDUCTION_LINE_ERRORS["gronTeknikWorkTypeMissing"]]
    assert validate_deduction_lines([labour(work_type="BYGG")]) == [DEDUCTION_LINE_ERRORS["gronTeknikWorkTypeMismatch"]]

  def test_refuses_gron_teknik_next_to_rot_or_rut_on_the_same_invoice(self) -> None:
    rot = {"unit_price": 1000, "quantity": 1, "deduction_type": "rot", "work_type": "EL", "labor_hours": 2}
    assert validate_deduction_lines([labour(), rot]) == [DEDUCTION_LINE_ERRORS["gronTeknikMixed"]]
    assert deduction_line_issues([rot, labour()]) == [DeductionLineIssue(1, "deduction_type", "gronTeknikMixed")]

  def test_skips_free_text_rows(self) -> None:
    assert deduction_line_issues([{"line_type": "text", "deduction_type": "gron_teknik", "work_type": None, "labor_hours": None}]) == []

  def test_keeps_the_rot_rut_per_line_rules_fields_and_order(self) -> None:
    issues = deduction_line_issues(
      [{"deduction_type": "rut", "work_type": None, "labor_hours": None}, {"deduction_type": "rot", "work_type": "STAD", "labor_hours": 3}]
    )
    assert issues == [
      DeductionLineIssue(0, "work_type", "workTypeMissing"),
      DeductionLineIssue(0, "labor_hours", "hoursMissing"),
      DeductionLineIssue(1, "work_type", "workTypeMismatch"),
    ]


class TestValidateInvoicePrerequisites:
  LINES = [labour()]

  def test_names_gron_teknik_when_the_personnummer_or_the_property_is_missing(self) -> None:
    result = validate_invoice(self.LINES, False, False)
    assert result.errors == [GRON_TEKNIK_INVOICE_ERRORS["personnummerMissing"], GRON_TEKNIK_INVOICE_ERRORS["propertyMissing"]]

  def test_passes_with_personnummer_and_property_and_warns_on_the_gron_teknik_ceiling_only(self) -> None:
    ok = validate_invoice(self.LINES, True, True)
    assert (ok.errors, ok.warnings) == ([], [])
    big = [{"unit_price": 100000, "quantity": 1, "vat_rate": 25, "deduction_type": "gron_teknik", "work_type": "INSTALLATION_LAGRING", "labor_hours": 10}]
    result = validate_invoice(big, True, True)
    assert result.errors == []
    assert len(result.warnings) == 1
    assert result.warnings[0].startswith("Skattereduktionen för grön teknik")

  def test_keeps_the_rot_rut_messages_unchanged(self) -> None:
    rut = [{"unit_price": 5000, "quantity": 1, "deduction_type": "rut", "work_type": "STAD", "labor_hours": 4}]
    assert validate_invoice(rut, False, True).errors == ["Personnummer krävs för ROT/RUT-avdrag."]
    rot = [{"unit_price": 5000, "quantity": 1, "deduction_type": "rot", "work_type": "BYGG", "labor_hours": 4}]
    assert validate_invoice(rot, True, False).errors == ["Fastighetsbeteckning krävs för ROT-avdrag."]


class TestWorkTypesAndArticles:
  def test_maps_the_installation_codes_to_gron_teknik_with_skatteverket_labels(self) -> None:
    assert deduction_type_for_work_type("INSTALLATION_SOLCELLER") == "gron_teknik"
    assert deduction_type_for_work_type("INSTALLATION_LADDPUNKT") == "gron_teknik"
    assert work_type_label("INSTALLATION_LAGRING") == "Installation av system för lagring av egenproducerad elenergi"
    assert work_type_label("INSTALLATION_SOLCELLER") == "Installation av solceller"

  def test_parses_an_installation_code_on_an_article_and_has_no_bare_gron_teknik_kind(self) -> None:
    assert parse_article_housework_type("installation_solceller") == {"deductionType": "gron_teknik", "workType": "INSTALLATION_SOLCELLER"}
    assert parse_article_housework_type("GRON_TEKNIK") == {"deductionType": None, "workType": None}
    assert normalize_housework_type(" installation_laddpunkt ") == "INSTALLATION_LADDPUNKT"
    assert normalize_housework_type("GRON_TEKNIK") is None

  def test_a_goods_article_pre_fills_gron_teknik_but_still_never_rot_rut(self) -> None:
    assert article_deduction_prefill({"type": "vara", "housework_type": "INSTALLATION_LAGRING"}) == {
      "deductionType": "gron_teknik",
      "workType": "INSTALLATION_LAGRING",
    }
    assert article_deduction_prefill({"type": "tjanst", "housework_type": "INSTALLATION_SOLCELLER"}) == {
      "deductionType": "gron_teknik",
      "workType": "INSTALLATION_SOLCELLER",
    }
    assert article_deduction_prefill({"type": "vara", "housework_type": "BYGG"}) == {"deductionType": None, "workType": None}

  def test_the_article_vocabulary_adds_the_three_installation_codes_to_the_husarbete_one(self) -> None:
    assert list(ARTICLE_HOUSEWORK_TYPE_VALUES) == [*HOUSEWORK_TYPE_VALUES, "INSTALLATION_SOLCELLER", "INSTALLATION_LAGRING", "INSTALLATION_LADDPUNKT"]
    assert "INSTALLATION_SOLCELLER" not in HOUSEWORK_TYPE_VALUES
    for value in ARTICLE_HOUSEWORK_TYPE_VALUES:
      assert normalize_housework_type(value) == value
