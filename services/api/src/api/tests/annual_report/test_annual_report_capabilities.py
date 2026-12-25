"""What the product offers for an årsredovisning (Accounted's capabilities.test.ts)."""

import re

import pytest
from api.annual_report.capabilities import get_annual_report_capabilities
from api.annual_report.compliance_types import AnnualReportEligibilityResult
from api.tests.annual_report.conftest import SetFlags

ELIGIBLE: AnnualReportEligibilityResult = {
  "k2_eligible": True,
  "digital_filing_eligible": True,
  "digital_issues": [],
  "size_classification": "smaller",
  "k2_relief_rule": "eligible",
  "issues": [],
}


@pytest.mark.usefixtures("set_flags")
class TestGetAnnualReportCapabilities:
  def test_keeps_direct_filing_closed_unless_the_release_gate_is_explicit(self) -> None:
    result = get_annual_report_capabilities("aktiebolag", "k2", ELIGIBLE)
    assert result["paper"]["enabled"] is True
    assert result["ixbrl_preview"]["enabled"] is True
    assert result["connected_filing"]["enabled"] is False

  def test_opens_connected_filing_only_when_release_and_eligibility_gates_pass(self, set_flags: SetFlags) -> None:
    set_flags(filing="true")
    assert get_annual_report_capabilities("aktiebolag", "k2", ELIGIBLE)["connected_filing"]["enabled"] is True

  def test_offers_no_k3_ixbrl_document_or_filing_while_the_k3_flag_is_off(self, set_flags: SetFlags) -> None:
    set_flags(filing="true")
    result = get_annual_report_capabilities("aktiebolag", "k3", ELIGIBLE)
    assert result["ixbrl_preview"]["enabled"] is False
    assert "K3" in (result["ixbrl_preview"]["reason"] or "")
    assert result["connected_filing"]["enabled"] is False
    assert "K3" in (result["connected_filing"]["reason"] or "")

  def test_keeps_the_k3_ixbrl_preview_closed_when_only_the_ixbrl_flag_is_on(self, set_flags: SetFlags) -> None:
    set_flags(k3_ixbrl="true", filing="true")
    result = get_annual_report_capabilities("aktiebolag", "k3", ELIGIBLE)
    assert result["ixbrl_preview"]["enabled"] is False
    assert result["connected_filing"]["enabled"] is False

  def test_opens_the_k3_ixbrl_preview_behind_the_k3_flag_filing_still_behind_the_release_gate(self, set_flags: SetFlags) -> None:
    set_flags(k3="true", k3_ixbrl="true")
    closed = get_annual_report_capabilities("aktiebolag", "k3", ELIGIBLE)
    assert closed["ixbrl_preview"]["enabled"] is True
    assert closed["connected_filing"]["enabled"] is False
    set_flags(k3="true", k3_ixbrl="true", filing="true")
    assert get_annual_report_capabilities("aktiebolag", "k3", ELIGIBLE)["connected_filing"]["enabled"] is True

  def test_does_not_present_the_current_k3_draft_as_paper_filing_ready(self) -> None:
    result = get_annual_report_capabilities("aktiebolag", "k3")
    assert result["paper"]["enabled"] is False
    assert re.search("granskningsutkast", result["paper"]["reason"] or "", re.IGNORECASE)

  def test_offers_k3_on_paper_once_k3_is_released_but_not_ixbrl(self, set_flags: SetFlags) -> None:
    set_flags(k3="true")
    result = get_annual_report_capabilities("aktiebolag", "k3", ELIGIBLE)
    assert result["paper"]["enabled"] is True
    assert result["paper"]["reason"] is None
    assert result["ixbrl_preview"]["enabled"] is False

  @pytest.mark.parametrize("entity_type", ["ekonomisk_forening", "bostadsrattsforening"])
  def test_keeps_k3_off_paper_for_a_form_whose_k3_document_is_not_finished_flag_or_not(self, set_flags: SetFlags, entity_type: str) -> None:
    set_flags(k3="true")
    result = get_annual_report_capabilities(entity_type, "k3", ELIGIBLE)
    assert result["paper"]["enabled"] is False
    assert "företagsformen" in (result["paper"]["reason"] or "")

  # The form gate: the document model is AB-shaped, so a form whose profile does not prepare an årsredovisning gets no PDF and no
  # iXBRL, whatever the framework or eligibility says.
  @pytest.mark.parametrize("entity_type", ["ideell_forening", "enskild_firma"])
  def test_offers_neither_paper_nor_ixbrl_for_a_form_without_an_arsredovisning(self, set_flags: SetFlags, entity_type: str) -> None:
    set_flags(filing="true")
    result = get_annual_report_capabilities(entity_type, "k2", ELIGIBLE)
    for capability in (result["paper"], result["ixbrl_preview"], result["connected_filing"]):
      assert capability["enabled"] is False
      assert "företagsformen" in (capability["reason"] or "")

  def test_treats_an_unknown_form_as_not_prepared_never_as_an_aktiebolag(self) -> None:
    result = get_annual_report_capabilities("handelsbolag", "k2", ELIGIBLE)
    assert result["paper"]["enabled"] is False
    assert result["ixbrl_preview"]["enabled"] is False
