"""src/lib/bokslut/arsredovisning/__tests__/model-k3.test.ts and model-metrics.test.ts: the K3 steps of the canonical model that need
the size class (the first K3 year, the disclosure matrix, the kassaflödesanalys a mindre företag leaves out), and the size
metrics, whose employee figure is the one the note and the iXBRL fact disclose."""

from dataclasses import replace
from typing import Any

import pytest
from api.annual_report.build_data import K3BuildContext
from api.annual_report.compliance_types import AnnualReportEligibilityResult, SizeClassification, empty_annual_report_profile
from api.annual_report.disclosures.facts import DisclosureFacts
from api.annual_report.model import apply_cash_flow_omission, apply_k3_disclosures, k3_first_year_status, report_metrics
from api.companies.accounting_framework import PreviousYearFramework

PREVIOUS_YEAR = PreviousYearFramework("fp-2025", "k3", "election", True)
UNRELIABLE = replace(PREVIOUS_YEAR, source="company_default", reliable=False)
NO_PREVIOUS_YEAR = PreviousYearFramework(None, None, None, False)
PROFILE = empty_annual_report_profile("company-1", "period-1")
PROFILE["is_public_limited_company"] = False
PROFILE["securities_traded_on_regulated_market"] = False


def eligibility(size: SizeClassification) -> AnnualReportEligibilityResult:
  return {
    "k2_eligible": False,
    "digital_filing_eligible": False,
    "size_classification": size,
    "k2_relief_rule": "eligible",
    "issues": [],
    "digital_issues": [],
  }


def k3_report(entity_type: str = "aktiebolag") -> Any:
  return {
    "accounting_framework": "k3",
    "company": {"entity_type": entity_type},
    "forvaltningsberattelse": {"description": "Konsultverksamhet."},
    "noter": [
      {
        "number": 1,
        "title": "Redovisnings- och värderingsprinciper",
        "body": "Årsredovisningen är upprättad enligt K3.",
        "key": "redovisningsprinciper",
      },
      {"number": 2, "title": "Medelantal anställda", "body": "2"},
    ],
    "disclosures": {"omit_kassaflodesanalys": False, "kassaflodesanalys_omission_confirmed": False},
    "kassaflodesanalys": {"rows": []},
    "warnings": [],
  }


class TestK3FirstYearStatus:
  def test_trusts_a_reliable_record_of_the_previous_year_over_the_profile(self) -> None:
    assert k3_first_year_status(PREVIOUS_YEAR, has_previous_period=True, profile_answer="k2") == "not_first"
    assert k3_first_year_status(replace(PREVIOUS_YEAR, framework="k2"), has_previous_period=True, profile_answer="k3") == "after_k2"

  @pytest.mark.parametrize(("answer", "expected"), [(None, "unknown"), ("k3", "not_first"), ("k2", "after_k2")])
  def test_asks_the_profile_when_the_record_is_only_the_company_default(self, answer: str | None, expected: str) -> None:
    assert k3_first_year_status(UNRELIABLE, has_previous_period=True, profile_answer=answer) == expected

  def test_takes_no_previous_report_only_when_fortknox_holds_no_previous_year(self) -> None:
    assert k3_first_year_status(NO_PREVIOUS_YEAR, has_previous_period=False, profile_answer="none") == "new_company"
    assert k3_first_year_status(UNRELIABLE, has_previous_period=True, profile_answer="none") == "unknown"


class TestApplyK3Disclosures:
  def _apply(self, report: Any, answers: Any, size: SizeClassification) -> Any:
    return apply_k3_disclosures(report, K3BuildContext(DisclosureFacts(inventory=25_000), answers, PREVIOUS_YEAR), eligibility(size), PROFILE, "not_first")

  def test_prints_the_answers_where_they_belong_and_renumbers_the_notes(self) -> None:
    report = k3_report()
    evaluations = self._apply(
      report,
      {
        "pr.varulager": {"choice": "fifo"},
        "fb.externa_faktorer": {"applies": True, "text": "Höjda räntor har ökat räntekostnaderna."},
        "not.avvikelser": {"applies": True, "text": "Skälen för avvikelsen."},
        "not.handelser_efter_balansdagen": {"applies": False},
      },
      "smaller",
    )
    assert report["k3_disclosures"] is evaluations
    assert report["k3_first_year"] == "not_first"
    assert report["k3_forvaltningsberattelse"] == [
      {
        "concept": "ViktigaExternaFaktorerPaverkatForetagetStallningResultat",
        "heading": "Viktiga externa faktorer",
        "text": "Höjda räntor har ökat räntekostnaderna.",
      }
    ]
    assert report["noter"][0]["body"].startswith("Årsredovisningen är upprättad enligt K3.\n\nVarulager: ")
    assert [(note["number"], note["title"]) for note in report["noter"]] == [
      (1, "Redovisnings- och värderingsprinciper"),
      (2, "Avvikelser från redovisningsprinciper"),
      (3, "Medelantal anställda"),
      (4, "Väsentliga händelser efter balansdagen"),
    ]
    assert report["noter"][3]["body"] == "Inga väsentliga händelser har inträffat efter räkenskapsårets slut."

  def test_evaluates_the_storre_list_for_a_storre_foretag_and_leaves_open_questions_open(self) -> None:
    report = k3_report()
    evaluations = {each["id"]: each for each in self._apply(report, {}, "larger")}
    assert "not.narstaende_publikt" not in evaluations
    assert evaluations["not.handelser_efter_balansdagen"]["status"] == "missing"
    assert len(report["noter"]) == 2


class TestApplyCashFlowOmissionForK3:
  YEAR: Any = {"employees": 2, "balance_sheet_total": 1_000_000, "net_revenue": 2_000_000}

  def _apply(self, report: Any, size: SizeClassification) -> dict[str, Any]:
    apply_cash_flow_omission(report, eligibility(size), {"current": self.YEAR, "previous": self.YEAR}, PROFILE)
    return dict(report["kassaflodesanalys_omission"])

  def test_leaves_the_kassaflodesanalys_out_of_a_mindre_foretag_document_whatever_the_choice(self) -> None:
    report = k3_report()
    assert {"omitted": True, "withheld": True, "requested": False}.items() <= self._apply(report, "smaller").items()
    assert "kassaflodesanalys" not in report

  def test_never_withholds_it_from_a_form_that_must_always_have_one(self) -> None:
    # A bostadsrättsförening, ÅRL 2 kap. 1 §.
    report = k3_report("bostadsrattsforening")
    omission = self._apply(report, "smaller")
    assert {"rule": "forbidden", "omitted": False, "required_by_form": True}.items() <= omission.items()
    assert "withheld" not in omission
    assert "kassaflodesanalys" in report

  def test_does_not_honour_a_request_to_leave_it_out_of_a_bostadsrattsforening_document(self) -> None:
    report = k3_report("bostadsrattsforening")
    report["disclosures"] = {"omit_kassaflodesanalys": True, "kassaflodesanalys_omission_confirmed": True}
    assert {"rule": "forbidden", "requested": True, "omitted": False}.items() <= self._apply(report, "smaller").items()
    assert "kassaflodesanalys" in report

  def test_keeps_it_for_a_storre_foretag(self) -> None:
    report = k3_report()
    omission = self._apply(report, "larger")
    assert {"rule": "forbidden", "omitted": False}.items() <= omission.items()
    assert "withheld" not in omission
    assert "kassaflodesanalys" in report


class TestReportMetrics:
  EMPLOYEE = {"employment_start": "2020-01-01", "employment_end": None, "employment_degree": 100}

  def _report(self, override: int | None, *, with_previous: bool = False) -> Any:
    return {
      "fiscal_period": {"id": "fp-2025", "name": "2025", "period_start": "2025-01-01", "period_end": "2025-12-31"},
      "previous_period": {"id": "fp-2024", "name": "2024", "period_start": "2024-01-01", "period_end": "2024-12-31"} if with_previous else None,
      "forvaltningsberattelse": {"flerarsoversikt": [{"year": "2025", "net_revenue": 50_000_000}, {"year": "2024", "net_revenue": 50_000_000}]},
      "balansrakning": {"total_assets": 45_000_000, "total_assets_previous": 45_000_000 if with_previous else None},
      "disclosures": {"medelantal_anstallda_override": override},
    }

  def test_uses_the_fte_average_from_employees_when_no_override_is_set(self) -> None:
    assert report_metrics(self._report(None), [self.EMPLOYEE])["current"]["employees"] == 1

  def test_uses_the_current_period_override_for_the_current_year(self) -> None:
    assert report_metrics(self._report(60), [])["current"]["employees"] == 60

  def test_uses_the_previous_period_override_for_the_jamforelsear(self) -> None:
    previous = report_metrics(self._report(60, with_previous=True), [], 60)["previous"]
    assert previous
    assert previous["employees"] == 60

  def test_falls_back_to_the_fte_average_for_the_previous_year_when_it_has_no_override(self) -> None:
    metrics = report_metrics(self._report(2, with_previous=True), [self.EMPLOYEE], None)
    assert metrics["previous"]
    assert (metrics["current"]["employees"], metrics["previous"]["employees"]) == (2, 1)
