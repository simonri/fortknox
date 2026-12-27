"""Whether the framework may be used and the report filed (Accounted's eligibility.test.ts)."""

import json
from pathlib import Path
from typing import Any

import pytest
from api.annual_report.compliance_types import (
  AnnualReportComplianceIssue,
  AnnualReportEligibilityResult,
  AnnualReportMetricsYear,
  AnnualReportProfile,
  AnnualReportSizeMetrics,
  empty_annual_report_profile,
)
from api.annual_report.eligibility import K3ScopeInput, evaluate_annual_report_eligibility
from api.tests.annual_report.conftest import SetFlags

MESSAGES = Path(__file__).parents[6] / "apps/web/src/messages"
METRICS: AnnualReportSizeMetrics = {
  "current": {"employees": 2, "balance_sheet_total": 1_000_000, "net_revenue": 2_000_000},
  "previous": {"employees": 2, "balance_sheet_total": 900_000, "net_revenue": 1_800_000},
}
NOT_FIRST = K3ScopeInput(first_year="not_first", deferred_tax_booked=[], temporary_difference_hints=[])


def complete_profile(**answers: Any) -> AnnualReportProfile:
  profile: Any = {
    **empty_annual_report_profile("company-1", "period-1"),
    "is_public_limited_company": False,
    "is_in_liquidation": False,
    "securities_traded_on_regulated_market": False,
    "is_parent_company": False,
    "has_foreign_branch": False,
    "has_crypto_assets": False,
    "has_share_based_payments": False,
    "has_convertible_debt": False,
    "building_revenue_share_pct": 0,
    "has_material_deferred_tax": False,
    "auditor_report_required": False,
    **answers,
  }
  return profile


def evaluate(**given: Any) -> AnnualReportEligibilityResult:
  """A calendar 2026 of an aktiebolag under K2, but for what is given."""
  return evaluate_annual_report_eligibility(
    **{
      "entity_type": "aktiebolag",
      "framework": "k2",
      "period_start": "2026-01-01",
      "period_end": "2026-12-31",
      "profile": complete_profile(),
      "metrics": METRICS,
      **given,
    }
  )


def codes(result: AnnualReportEligibilityResult) -> list[str]:
  return [issue["code"] for issue in result["issues"]]


def digital_codes(result: AnnualReportEligibilityResult) -> list[str]:
  return [issue["code"] for issue in result["digital_issues"]]


def the_issue(issues: list[AnnualReportComplianceIssue], code: str) -> AnnualReportComplianceIssue:
  return next(issue for issue in issues if issue["code"] == code)


@pytest.mark.usefixtures("set_flags")
class TestEvaluateAnnualReportEligibility:
  @pytest.mark.parametrize("entity_type", ["ideell_forening", "enskild_firma", "handelsbolag"])
  def test_blocks_a_form_whose_profile_prepares_no_arsredovisning(self, entity_type: str) -> None:
    result = evaluate(entity_type=entity_type)
    assert result["digital_filing_eligible"] is False
    assert "AR-SCOPE-ENTITY" in codes(result)

  # ÅRL 1 kap. 3 § 4: "företag vars överlåtbara värdepapper är upptagna till handel på en reglerad marknad". A company that only
  # holds listed shares is not listed, so every wording of the question names what the company issued.
  def test_asks_about_securities_the_company_itself_issued_not_listed_shares_it_holds(self) -> None:
    sv, en = (json.loads((MESSAGES / f"{locale}.json").read_text(encoding="utf-8")) for locale in ("sv", "en"))
    assert "bolaget självt har gett ut" in sv["annualReportStudio"]["listed_securities"]
    assert "the company itself has issued" in en["annualReportStudio"]["listed_securities"]
    result = evaluate(profile=complete_profile(securities_traded_on_regulated_market=None))
    assert "bolaget självt har gett ut" in the_issue(result["issues"], "AR-K2-LISTED-UNKNOWN")["message"]

  def test_accepts_a_confirmed_smaller_private_k2_company_without_auditor_report(self) -> None:
    result = evaluate()
    assert result["k2_eligible"] is True
    assert result["digital_filing_eligible"] is True
    assert result["issues"] == []

  def test_accepts_an_ekonomisk_forening_under_k2_but_keeps_it_off_the_digital_ab_taxonomy(self) -> None:
    result = evaluate(entity_type="ekonomisk_forening", profile=complete_profile(auditor_report_required=True))
    assert "AR-SCOPE-ENTITY" not in codes(result)
    assert result["k2_eligible"] is True
    assert result["digital_filing_eligible"] is False
    assert "AR-DIGITAL-ENTITY" in digital_codes(result)

  def test_requires_the_revisionsberattelse_for_an_ekonomisk_forening(self) -> None:
    result = evaluate(entity_type="ekonomisk_forening")
    assert "EFL 8 kap. 1 §" in the_issue(result["issues"], "AR-AUDITOR-REQUIRED-FORENING")["message"]
    assert result["k2_eligible"] is False

  def test_fails_closed_for_an_ekonomisk_forening_under_k3_until_its_equity_statement_ships(self) -> None:
    result = evaluate(entity_type="ekonomisk_forening", framework="k3", profile=complete_profile(auditor_report_required=True))
    assert "AR-SCOPE-ENTITY-FRAMEWORK" in codes(result)

  def test_keeps_the_generic_scope_message_for_forms_that_never_prepare_an_arsredovisning_here(self) -> None:
    assert "företagsformen" in the_issue(evaluate(entity_type="ideell_forening")["issues"], "AR-SCOPE-ENTITY")["message"]

  def test_blocks_eur_reports_before_they_can_be_finalized_or_filed_digitally(self) -> None:
    result = evaluate(profile=complete_profile(reporting_currency="EUR"))
    assert result["k2_eligible"] is False
    assert result["digital_filing_eligible"] is False
    assert the_issue(result["issues"], "AR-SCOPE-CURRENCY")["severity"] == "error"
    assert digital_codes(result).count("AR-SCOPE-CURRENCY") == 1
    assert "AR-DIGITAL-CURRENCY" not in digital_codes(result)

  def test_keeps_an_audited_k2_aktiebolag_eligible_for_digital_filing(self) -> None:
    result = evaluate(profile=complete_profile(auditor_report_required=True))
    assert result["digital_filing_eligible"] is True
    audit = the_issue(result["digital_issues"], "AR-DIGITAL-AUDIT")
    assert (audit["severity"], audit["section"]) == ("info", "filing")
    assert "separat" in audit["message"]

  def test_does_not_treat_unanswered_legal_facts_as_false(self) -> None:
    result = evaluate(profile=empty_annual_report_profile("company-1", "period-1"))
    assert result["k2_eligible"] is False
    assert "AR-K2-PUBLIC-UNKNOWN" in codes(result)
    assert "AR-DIGITAL-AUDIT-UNKNOWN" in digital_codes(result)

  def test_blocks_a_larger_company_after_two_consecutive_threshold_years(self) -> None:
    result = evaluate(
      period_start="2025-01-01",
      period_end="2025-12-31",
      metrics={
        "current": {"employees": 51, "balance_sheet_total": 41_000_000, "net_revenue": 10_000_000},
        "previous": {"employees": 52, "balance_sheet_total": 42_000_000, "net_revenue": 10_000_000},
      },
    )
    assert result["size_classification"] == "larger"
    assert "AR-K2-LARGE" in codes(result)

  def test_blocks_liquidation_reports_because_they_need_a_separate_measurement_model(self) -> None:
    assert "AR-SCOPE-LIQUIDATION" in codes(evaluate(profile=complete_profile(is_in_liquidation=True)))

  def test_applies_the_new_k2_exclusions_to_financial_years_starting_in_2026(self) -> None:
    assert "AR-K2-CRYPTO" in codes(evaluate(profile=complete_profile(has_crypto_assets=True)))

  def test_keeps_k3_available_for_paper_but_does_not_claim_digital_k3_support(self) -> None:
    result = evaluate(framework="k3")
    assert result["k2_eligible"] is False
    assert result["digital_filing_eligible"] is False
    framework = the_issue(result["digital_issues"], "AR-DIGITAL-FRAMEWORK")
    # The copy points at no paper flow: K3 paper is off until the reviewed K3 document.
    assert "pappersflödet" not in f"{framework['message']} {framework.get('remediation')}".lower()

  def test_lets_a_k3_year_file_digitally_once_the_k3_ixbrl_document_is_switched_on(self, set_flags: SetFlags) -> None:
    set_flags(k3="true", k3_ixbrl="true")
    # A K3 year inside the scope the K3 document covers (the K3 scope checks): a mindre aktiebolag, not its first K3 year, no
    # temporary differences beyond obeskattade reserver.
    result = evaluate(framework="k3", profile=complete_profile(has_other_temporary_differences=False), k3=NOT_FIRST)
    assert "AR-DIGITAL-FRAMEWORK" not in digital_codes(result)
    assert result["digital_filing_eligible"] is True

  def test_keeps_the_k3_framework_gate_while_only_the_ixbrl_flag_is_on(self, set_flags: SetFlags) -> None:
    set_flags(k3_ixbrl="true")
    # A K3 year inside the scope the K3 document covers: only the flags keep it from filing digitally.
    result = evaluate(framework="k3", profile=complete_profile(has_other_temporary_differences=False), k3=NOT_FIRST)
    assert result["digital_filing_eligible"] is False
    assert "AR-DIGITAL-FRAMEWORK" in digital_codes(result)


def evaluate_k3(*, first_year: Any = "not_first", booked: Any = (), hints: Any = (), metrics: Any = METRICS, **answers: Any) -> AnnualReportEligibilityResult:
  return evaluate(
    framework="k3",
    profile=complete_profile(**{"has_other_temporary_differences": False, **answers}),
    metrics=metrics,
    k3=K3ScopeInput(first_year=first_year, deferred_tax_booked=booked, temporary_difference_hints=hints),
  )


class TestTheK3ScopeChecks:
  """They fail closed."""

  def test_accepts_a_mindre_aktiebolag_in_a_later_k3_year_without_other_temporary_differences(self) -> None:
    assert evaluate_k3()["issues"] == []

  def test_blocks_a_storre_foretag_by_size_or_by_listed_securities(self) -> None:
    large: AnnualReportMetricsYear = {"employees": 60, "balance_sheet_total": 50_000_000, "net_revenue": 90_000_000}
    assert "AR-K3-STORRE-UNSUPPORTED" in codes(evaluate_k3(metrics={"current": large, "previous": large}))
    assert "AR-K3-STORRE-UNSUPPORTED" in codes(evaluate_k3(securities_traded_on_regulated_market=True))

  def test_blocks_an_unknown_size_an_unanswered_listing_and_an_unanswered_publikt_question(self) -> None:
    unknown = {"current": {**METRICS["current"], "employees": None}, "previous": METRICS["previous"]}
    assert "AR-K3-SIZE-UNKNOWN" in codes(evaluate_k3(metrics=unknown))
    unanswered = evaluate_k3(securities_traded_on_regulated_market=None, is_public_limited_company=None)
    assert {"AR-K3-LISTED-UNKNOWN", "AR-K3-PUBLIC-UNKNOWN"} <= set(codes(unanswered))

  def test_blocks_the_first_k3_year_after_k2_and_an_unknown_history(self) -> None:
    assert "AR-K3-FIRST-YEAR-UNSUPPORTED" in codes(evaluate_k3(first_year="after_k2"))
    assert "AR-K3-FIRST-YEAR-UNKNOWN" in codes(evaluate_k3(first_year="unknown"))
    assert "AR-K3-FIRST-YEAR-UNKNOWN" in codes(evaluate(framework="k3", k3=None))
    assert "AR-K3-FIRST-YEAR-UNKNOWN" not in codes(evaluate_k3(first_year="new_company"))

  def test_blocks_booked_deferred_tax_whatever_the_answer_and_asks_the_question_otherwise(self) -> None:
    booked = evaluate_k3(booked=["uppskjuten skatteskuld är bokförd (konto 2240)"])
    assert "2240" in the_issue(booked["issues"], "AR-K3-TEMPORARY-DIFFERENCES-UNSUPPORTED")["message"]
    assert "AR-K3-TEMPORARY-DIFFERENCES-UNSUPPORTED" in codes(evaluate_k3(has_other_temporary_differences=True))
    unanswered = evaluate_k3(has_other_temporary_differences=None, hints=["företaget har byggnader eller markanläggningar"])
    assert "byggnader eller markanläggningar" in the_issue(unanswered["issues"], "AR-K3-TEMPORARY-DIFFERENCES-UNKNOWN")["message"]

  def test_runs_no_k3_check_on_a_k2_report(self) -> None:
    assert [code for code in codes(evaluate()) if code.startswith("AR-K3-")] == []
