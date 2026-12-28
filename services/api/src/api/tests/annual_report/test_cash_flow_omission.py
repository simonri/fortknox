"""K3 kassaflödesanalys omission (Accounted's cash-flow-omission.test.ts; ÅRL 2 kap. 1 § andra stycket: a större företag always
includes one; BFNAR 2012:1 kap. 7: voluntary for mindre företag; större företag defined in ÅRL 1 kap. 3 §)."""

from typing import Any

import pytest
from api.annual_report.build_data import K3_CASH_FLOW_FAILED_WARNING, K3_CASH_FLOW_TAX_ALLOCATION_WARNING, k3_contents_notice
from api.annual_report.cash_flow_omission import cash_flow_omission_issues, cash_flow_omission_rule, resolve_cash_flow_omission
from api.annual_report.compliance_types import (
  AnnualReportEligibilityResult,
  AnnualReportMetricsYear,
  AnnualReportProfile,
  AnnualReportSizeMetrics,
  SizeClassification,
  empty_annual_report_profile,
)
from api.annual_report.model import apply_cash_flow_omission

YEAR: AnnualReportMetricsYear = {"employees": 2, "balance_sheet_total": 1_000_000, "net_revenue": 2_000_000}
TWO_YEARS: AnnualReportSizeMetrics = {"current": YEAR, "previous": YEAR}
ONE_YEAR: AnnualReportSizeMetrics = {"current": YEAR, "previous": None}


def rule(size: SizeClassification = "smaller", *, metrics: AnnualReportSizeMetrics = TWO_YEARS, listed: bool | None = False, form: Any = None) -> str:
  return cash_flow_omission_rule(framework="k3", size_classification=size, metrics=metrics, securities_traded_on_regulated_market=listed, form_requirement=form)


class TestCashFlowOmissionRule:
  def test_allows_omission_for_a_determined_smaller_unlisted_company(self) -> None:
    assert rule() == "allowed"

  def test_forbids_omission_for_a_larger_company(self) -> None:
    assert rule("larger") == "forbidden"

  def test_forbids_omission_for_a_form_that_must_always_have_one_whatever_the_size(self) -> None:
    assert rule(form="always") == "forbidden"
    assert rule(form="larger") == "allowed"

  def test_forbids_omission_when_securities_are_traded_on_a_regulated_market_whatever_the_size(self) -> None:
    assert rule(listed=True) == "forbidden"

  @pytest.mark.parametrize(
    ("size", "metrics", "listed"),
    [("unknown", TWO_YEARS, False), ("smaller", ONE_YEAR, False), ("smaller", TWO_YEARS, None)],
    ids=["unknown size", "missing jämförelseår", "unanswered listing question"],
  )
  def test_requires_confirmation(self, size: SizeClassification, metrics: AnnualReportSizeMetrics, listed: bool | None) -> None:
    assert rule(size, metrics=metrics, listed=listed) == "requires_confirmation"


class TestResolveCashFlowOmission:
  def test_omits_only_on_request(self) -> None:
    assert resolve_cash_flow_omission(rule="allowed", requested=False, confirmed=False)["omitted"] is False
    assert resolve_cash_flow_omission(rule="allowed", requested=True, confirmed=False)["omitted"] is True

  def test_needs_the_confirmation_when_the_size_cannot_be_determined(self) -> None:
    assert resolve_cash_flow_omission(rule="requires_confirmation", requested=True, confirmed=False)["omitted"] is False
    assert resolve_cash_flow_omission(rule="requires_confirmation", requested=True, confirmed=True)["omitted"] is True

  def test_never_omits_for_a_larger_company_even_with_a_confirmation(self) -> None:
    assert resolve_cash_flow_omission(rule="forbidden", requested=True, confirmed=True)["omitted"] is False


class TestCashFlowOmissionIssues:
  def test_warns_when_a_larger_company_asked_to_omit(self) -> None:
    issues = cash_flow_omission_issues(resolve_cash_flow_omission(rule="forbidden", requested=True, confirmed=False))
    assert [issue["code"] for issue in issues] == ["AR-K3-CASHFLOW-REQUIRED"]

  def test_names_the_form_not_the_size_when_the_form_requires_the_statement(self) -> None:
    issues = cash_flow_omission_issues(resolve_cash_flow_omission(rule="forbidden", requested=True, confirmed=True, required_by_form=True))
    assert [issue["code"] for issue in issues] == ["AR-K3-CASHFLOW-REQUIRED"]
    assert "bostadsrättsförening" in issues[0]["message"]
    assert "större företag" not in issues[0]["message"]

  def test_warns_when_the_confirmation_is_missing(self) -> None:
    issues = cash_flow_omission_issues(resolve_cash_flow_omission(rule="requires_confirmation", requested=True, confirmed=False))
    assert [issue["code"] for issue in issues] == ["AR-K3-CASHFLOW-CONFIRMATION-MISSING"]

  def test_is_silent_when_honoured_or_not_requested(self) -> None:
    assert cash_flow_omission_issues(resolve_cash_flow_omission(rule="allowed", requested=True, confirmed=False)) == []
    assert cash_flow_omission_issues(resolve_cash_flow_omission(rule="forbidden", requested=False, confirmed=False)) == []
    assert cash_flow_omission_issues(None) == []


def make_report(framework: str, omit: bool, confirmed: bool = False) -> Any:
  return {
    "accounting_framework": framework,
    "company": {"entity_type": "aktiebolag"},
    "kassaflodesanalys": {"total_cash_flow": 1},
    "warnings": [K3_CASH_FLOW_FAILED_WARNING, k3_contents_notice(True), "annan varning"],
    "disclosures": {"omit_kassaflodesanalys": omit, "kassaflodesanalys_omission_confirmed": confirmed},
  }


def eligibility(size: SizeClassification) -> AnnualReportEligibilityResult:
  return {
    "k2_eligible": False,
    "digital_filing_eligible": False,
    "size_classification": size,
    "k2_relief_rule": "eligible",
    "issues": [],
    "digital_issues": [],
  }


UNLISTED: AnnualReportProfile = {**empty_annual_report_profile("co1", "fp1"), "securities_traded_on_regulated_market": False}


class TestApplyCashFlowOmission:
  def test_drops_the_statement_and_its_warnings_when_the_omission_is_honoured(self) -> None:
    report = make_report("k3", True)
    report["warnings"].append(K3_CASH_FLOW_TAX_ALLOCATION_WARNING)
    apply_cash_flow_omission(report, eligibility("smaller"), TWO_YEARS, UNLISTED)
    assert "kassaflodesanalys" not in report
    assert report["kassaflodesanalys_omission"]["rule"] == "allowed"
    assert report["kassaflodesanalys_omission"]["omitted"] is True
    assert report["warnings"] == [k3_contents_notice(False), "annan varning"]

  def test_keeps_the_statement_for_a_larger_company_that_asked_to_omit_it(self) -> None:
    report = make_report("k3", True, True)
    apply_cash_flow_omission(report, eligibility("larger"), TWO_YEARS, UNLISTED)
    assert "kassaflodesanalys" in report
    assert report["kassaflodesanalys_omission"]["rule"] == "forbidden"
    assert report["kassaflodesanalys_omission"]["omitted"] is False
    assert k3_contents_notice(True) in report["warnings"]

  def test_withholds_the_statement_from_a_mindre_foretag_chosen_or_not_until_it_meets_k3_kapitel_7(self) -> None:
    report = make_report("k3", False, False)
    apply_cash_flow_omission(report, eligibility("smaller"), ONE_YEAR, UNLISTED)
    assert "kassaflodesanalys" not in report
    assert report["kassaflodesanalys_omission"] == {
      "rule": "requires_confirmation",
      "requested": False,
      "confirmed": False,
      "omitted": True,
      "withheld": True,
    }
    assert k3_contents_notice(False) in report["warnings"]

  def test_leaves_k2_untouched(self) -> None:
    report = make_report("k2", True)
    apply_cash_flow_omission(report, eligibility("smaller"), TWO_YEARS, UNLISTED)
    assert "kassaflodesanalys_omission" not in report
