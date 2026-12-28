"""What an årsredovisning still lacks before it is locked and filed (Accounted's completeness.test.ts)."""

import re
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from api.annual_report import completeness
from api.annual_report.build_data import K3_CASH_FLOW_TAX_ALLOCATION_WARNING
from api.annual_report.completeness import validate_annual_report_completeness, validate_statement_integrity
from api.annual_report.compliance_types import AnnualReportComplianceIssue, AnnualReportValidationResult, empty_annual_report_profile
from api.annual_report.ixbrl.k2_mapper import ConceptAmount, K2MappingResult, map_trial_balances_to_k2
from api.annual_report.k3_presentation import to_k3_presentation
from api.annual_report.statement_rows import build_br_rows, build_rr_rows
from api.annual_report.trial_balance import TrialBalancePair
from api.common.dates import today_iso_stockholm
from api.tests.annual_report.conftest import SetFlags

type Row = dict[str, Any]

CONFIRMED_AT = "2026-02-01T10:00:00Z"


def report() -> Any:
  return {
    "accounting_framework": "k2",
    "company": {"name": "Test AB", "org_number": "556012-5790", "registered_office": "Stockholm", "entity_type": "aktiebolag"},
    "fiscal_period": {"id": "period-1", "name": "2025", "period_start": "2025-01-01", "period_end": "2025-12-31"},
    "previous_period": None,
    "forvaltningsberattelse": {
      "description": "Bolaget bedriver konsultverksamhet.",
      "important_events": "Inga väsentliga händelser.",
      "resultatdisposition": "Resultatet balanseras i ny räkning.",
      "proposed_dividend": 0,
      "resultatdisposition_amounts": {
        "retained_earnings": 80,
        "share_premium_reserve": 0,
        "current_year_result": 20,
        "total": 100,
        "proposed_dividend": 0,
        "carried_forward": 100,
      },
      "agm_date": "2026-03-15",
    },
    "balansrakning": {
      "total_assets": 100,
      "total_equity_liabilities": 100,
      "total_assets_previous": None,
      "total_equity_liabilities_previous": None,
      "assets": [row("Bank", 100)],
      "equity_liabilities": [row("Eget kapital", 100), row("Årets resultat", 20)],
    },
    "resultatrakning": [row("Nettoomsättning", 20), row("Årets resultat", 20, is_total=True)],
    "noter": [{"number": 1, "title": "Principer", "body": "K2"}],
    "signatures": [{"role": "Styrelseledamot", "name": "Anna Andersson", "signed_at": "2026-03-01"}],
    "warnings": [],
  }


def row(label: str, current: Any, **extra: Any) -> Row:
  return {"label": label, "current": current, "previous": None, **extra}


def given(stage: str) -> Any:
  """The input of a complete report, for a test to change."""
  return {
    "report": report(),
    "profile": {
      **empty_annual_report_profile("company-1", "period-1"),
      "k2_assessment_confirmed_at": CONFIRMED_AT,
      "narrative_confirmed_at": CONFIRMED_AT,
      "signer_roster_confirmed_at": CONFIRMED_AT,
      "is_in_liquidation": False,
      "auditor_report_required": False,
    },
    "eligibility": {
      "k2_eligible": True,
      "digital_filing_eligible": True,
      "size_classification": "smaller",
      "k2_relief_rule": "eligible",
      "issues": [],
      "digital_issues": [],
    },
    "stage": stage,
    "today_iso": "2026-03-20",
    "disclosures": {
      "long_term_debt_over_five_years_confirmed": True,
      "securities_pledged_confirmed": True,
      "contingent_liabilities_confirmed": True,
      "parent_company_confirmed": True,
      "agm_disposition_outcome": "proposal_approved",
      "agm_disposition_decision": None,
    },
  }


def validate(value: Any) -> AnnualReportValidationResult:
  return validate_annual_report_completeness(**value)


def codes(value: Any) -> list[str]:
  return [issue["code"] for issue in validate(value)["issues"]]


def the_issue(value: Any, code: str) -> AnnualReportComplianceIssue:
  return next(issue for issue in validate(value)["issues"] if issue["code"] == code)


def integrity_codes(*args: Any) -> list[str]:
  return [issue["code"] for issue in validate_statement_integrity(*args)]


def balance(account: str, debit: float, credit: float) -> Row:
  return {"account_number": account, "account_name": f"Konto {account}", "closing_debit": debit, "closing_credit": credit}


def print_statements(value: Any, mapping: K2MappingResult) -> None:
  """The report with the statements of the mapping."""
  rows = build_br_rows(mapping)
  value["report"]["resultatrakning"] = build_rr_rows(mapping)
  value["report"]["balansrakning"] |= {
    "assets": rows.assets,
    "equity_liabilities": rows.equity_liabilities,
    "total_assets": mapping.totals.tillgangar.current,
    "total_equity_liabilities": mapping.totals.eget_kapital_skulder.current,
  }


@pytest.mark.usefixtures("set_flags")
class TestValidateAnnualReportCompleteness:
  @pytest.mark.parametrize(
    ("start", "end", "over"),
    [
      ("2024-01-31", "2025-07-31", True),
      ("2024-03-31", "2025-09-30", True),
      ("2024-03-01", "2025-08-31", False),
      ("2024-03-15", "2025-08-31", False),
    ],
  )
  def test_counts_the_18_months_the_way_every_other_door_does(self, start: str, end: str, over: bool) -> None:
    value = given("draft")
    value["report"]["fiscal_period"] |= {"period_start": start, "period_end": end}
    assert ("AR-FISCAL-PERIOD-TOO-LONG" in codes(value)) is over

  def test_accepts_a_complete_filing_model(self) -> None:
    result = validate(given("filing"))
    assert result["ok"] is True
    assert result["error_count"] == 0

  def test_keeps_an_unsupported_reporting_currency_blocking_at_signing_stage(self) -> None:
    value = given("signing")
    currency = {
      "code": "AR-SCOPE-CURRENCY",
      "severity": "error",
      "section": "scope",
      "message": "Fortknox årsredovisningsflöde stöder ännu endast SEK som redovisningsvaluta.",
    }
    value["eligibility"] |= {"k2_eligible": False, "digital_filing_eligible": False, "issues": [currency], "digital_issues": [currency]}
    result = validate(value)
    assert result["ok"] is False
    assert currency in result["issues"]

  def test_does_not_infer_an_unanswered_disclosure_confirmation(self) -> None:
    value = given("draft")
    value["disclosures"]["securities_pledged_confirmed"] = False
    assert validate(value)["ok"] is False
    assert "AR-NOTE-SECURITIES-UNCONFIRMED" in codes(value)

  def test_requires_signers_before_a_version_can_be_locked(self) -> None:
    value = given("signing")
    value["report"]["signatures"] = []
    assert "AR-SIGNERS-MISSING" in codes(value)

  def test_validates_the_organisation_number_check_digit(self) -> None:
    value = given("draft")
    value["report"]["company"]["org_number"] = "556012-5791"
    assert "AR-COMPANY-ORGNR" in codes(value)

  def test_blocks_the_report_when_the_sate_is_unknown(self) -> None:
    value = given("draft")
    value["report"]["company"]["registered_office"] = None
    issue = the_issue(value, "AR-COMPANY-REGISTERED-OFFICE")
    assert issue["severity"] == "error"
    # Says where to enter it and that it is not the postal town.
    assert "Inställningar → Företaget → Företagsuppgifter" in issue["remediation"]
    assert "orten i postadressen" in issue["remediation"]
    assert validate(value)["ok"] is False

  def test_blocks_a_whitespace_only_sate_the_same_way_at_every_stage(self) -> None:
    for stage in ("draft", "signing", "filing"):
      value = given(stage)
      value["report"]["company"]["registered_office"] = "  "
      assert the_issue(value, "AR-COMPANY-REGISTERED-OFFICE")["severity"] == "error"
      assert validate(value)["ok"] is False

  def test_requires_confirmation_that_the_signer_roster_matches_bolagsverket(self) -> None:
    value = given("signing")
    value["profile"]["signer_roster_confirmed_at"] = None
    assert "AR-SIGNER-ROSTER-UNCONFIRMED" in codes(value)

  def test_blocks_impossible_signature_and_agm_chronology(self) -> None:
    value = given("filing")
    value["report"]["signatures"][0]["signed_at"] = "2025-12-30"
    value["report"]["forvaltningsberattelse"]["agm_date"] = "2025-12-29"
    assert {"AR-SIGNATURE-BEFORE-PERIOD-END", "AR-AGM-BEFORE-PERIOD-END"} <= set(codes(value))

  def test_keeps_k3_output_draft_only_until_the_complete_k3_disclosure_matrix_exists(self) -> None:
    value = given("signing")
    value["report"]["accounting_framework"] = "k3"
    assert "AR-K3-DRAFT-ONLY" in codes(value)

  @pytest.mark.parametrize("stage", ["signing", "filing"])
  def test_blocks_a_locked_stage_after_a_tax_allocation_failure_for_a_larger_k3_company(self, stage: str) -> None:
    value = given(stage)
    value["eligibility"]["size_classification"] = "larger"
    value["report"] |= {
      "accounting_framework": "k3",
      "warnings": [K3_CASH_FLOW_TAX_ALLOCATION_WARNING],
      "kassaflodesanalys_omission": {"rule": "forbidden", "requested": False, "confirmed": False, "omitted": False},
    }
    assert validate(value)["ok"] is False
    assert the_issue(value, "AR-K3-DRAFT-ONLY")["severity"] == "error"
    assert the_issue(value, "AR-SOURCE-WARNING")["message"] == K3_CASH_FLOW_TAX_ALLOCATION_WARNING

  # R2: an anläggningar note that does not tie while the register holds write-downs may not be locked; a K2 company could file it
  # before.
  def test_blocks_a_k2_report_whose_build_found_an_error_and_lets_a_plain_warning_through(self) -> None:
    value = given("signing")
    message = "Anläggningsnotens utgående redovisade värde stämmer inte; noten måste stämma mot balansräkningen innan årsredovisningen kan låsas."
    value["report"]["errors"] = [message]
    assert validate(value)["ok"] is False
    blocked = the_issue(value, "AR-SOURCE-ERROR")
    assert (blocked["severity"], blocked["message"]) == ("error", message)

    warned = given("signing")
    warned["report"]["warnings"] = ["Anläggningsnotens utgående redovisade värde stämmer inte."]
    assert the_issue(warned, "AR-SOURCE-WARNING")["severity"] == "warning"

  def test_reports_a_cash_flow_omission_the_law_does_not_allow_and_nothing_when_honoured(self) -> None:
    value = given("draft")
    value["report"]["accounting_framework"] = "k3"
    value["report"]["kassaflodesanalys_omission"] = {"rule": "forbidden", "requested": True, "confirmed": False, "omitted": False}
    assert "AR-K3-CASHFLOW-REQUIRED" in codes(value)
    value["report"]["kassaflodesanalys_omission"] = {"rule": "allowed", "requested": True, "confirmed": False, "omitted": True}
    assert "AR-K3-CASHFLOW-REQUIRED" not in codes(value)

  def test_requires_the_agm_decision_and_evidence_dates_at_filing_stage(self) -> None:
    value = given("filing")
    value["report"]["signatures"][0]["signed_at"] = None
    value["disclosures"]["agm_disposition_outcome"] = None
    assert {"AR-SIGNATURES-INCOMPLETE", "AR-AGM-DISPOSITION-OUTCOME"} <= set(codes(value))

  def test_blocks_a_proposed_dividend_above_distributable_equity(self) -> None:
    value = given("draft")
    value["report"]["forvaltningsberattelse"]["resultatdisposition_amounts"]["proposed_dividend"] = 101
    assert "AR-DIVIDEND-EXCEEDS-EQUITY" in codes(value)

  def test_blocks_a_version_whose_income_statement_result_differs_from_equity(self) -> None:
    value = given("draft")
    value["report"]["resultatrakning"] = [row("Årets resultat", 790_296, is_total=True)]
    value["report"]["forvaltningsberattelse"]["resultatdisposition_amounts"]["current_year_result"] = 469_542
    assert the_issue(value, "AR-RESULT-MISMATCH")["severity"] == "error"

  def test_compares_annual_report_results_at_whole_ore_precision(self) -> None:
    value = report()
    value["resultatrakning"] = [row("Årets resultat", 0.1 + 0.2, is_total=True)]
    value["balansrakning"]["equity_liabilities"] = [row("Årets resultat", 0.3)]
    value["forvaltningsberattelse"]["resultatdisposition_amounts"]["current_year_result"] = 0.3
    assert "AR-RESULT-MISMATCH" not in integrity_codes(value)

  def test_blocks_a_version_when_the_income_statement_has_no_final_result_row(self) -> None:
    value = given("draft")
    value["report"]["resultatrakning"] = [row("Nettoomsättning", 100)]
    assert the_issue(value, "AR-RESULT-MISSING")["severity"] == "error"

  def test_identifies_the_statutory_result_by_semantic_key_instead_of_its_k2_label(self) -> None:
    value = report()
    value["resultatrakning"] = [row("Årets resultat/förlust", 20, semantic_key="income_statement_result", is_total=True)]
    value["balansrakning"]["equity_liabilities"] = [row("Periodens resultat", 20, semantic_key="balance_sheet_current_year_result")]
    assert "AR-RESULT-MISSING" not in integrity_codes(value)

  def test_detects_a_line_reclassification_between_pdf_and_ixbrl_with_unchanged_totals(self) -> None:
    value = given("draft")
    mapping = map_trial_balances_to_k2(
      TrialBalancePair(
        full=[balance("1930", 100, 0), balance("2081", 0, 80), balance("2099", 0, 20), balance("3010", 20, 20)],
        pre_closing=[balance("1930", 100, 0), balance("2081", 0, 80), balance("3010", 0, 20)],
      ),
      None,
    )
    print_statements(value, mapping)
    assert "AR-IXBRL-STATEMENT-MISMATCH" not in integrity_codes(value["report"], mapping)
    reclassified = {**mapping.rr, "Nettoomsattning": ConceptAmount(Decimal(0)), "OvrigaRorelseintakter": ConceptAmount(Decimal(20))}
    ixbrl = SimpleNamespace(rr=reclassified, br=mapping.br, totals=mapping.totals)
    assert "AR-IXBRL-STATEMENT-MISMATCH" in integrity_codes(value["report"], ixbrl)

  def test_rebuilds_a_k3_reports_ixbrl_rows_with_k3s_own_posts_before_comparing_them(self) -> None:
    value = given("draft")
    value["report"]["accounting_framework"] = "k3"
    books = [balance("1930", 160, 0), balance("2081", 0, 80), balance("2240", 0, 60)]
    full = [*books, balance("2099", 0, 20), balance("3010", 20, 20)]
    mapping = to_k3_presentation(map_trial_balances_to_k2(TrialBalancePair(full, [*books, balance("3010", 0, 20)]), None), full, None)
    print_statements(value, mapping)
    labels = [line["label"] for line in value["report"]["balansrakning"]["equity_liabilities"]]
    assert "Avsättningar för uppskjutna skatter" in labels
    ixbrl = SimpleNamespace(rr=mapping.rr, br=mapping.br, totals=mapping.totals)
    assert "AR-IXBRL-STATEMENT-MISMATCH" not in integrity_codes(value["report"], ixbrl)

  def test_requires_a_documented_prudence_assessment_for_a_positive_dividend(self) -> None:
    value = given("draft")
    value["report"]["forvaltningsberattelse"]["resultatdisposition_amounts"]["proposed_dividend"] = 50
    assert "AR-DIVIDEND-PRUDENCE-UNCONFIRMED" in codes(value)
    value["profile"]["dividend_prudence_confirmed"] = True
    assert "AR-DIVIDEND-PRUDENCE-UNCONFIRMED" not in codes(value)

  def test_does_not_report_a_dividend_error_for_zero_dividend_and_negative_equity(self) -> None:
    value = given("draft")
    value["report"]["forvaltningsberattelse"]["resultatdisposition_amounts"] |= {"total": -100, "carried_forward": -100}
    assert not [code for code in codes(value) if code.startswith("AR-DIVIDEND-")]


class TestTheSwedishCalendar:
  """Today and each signature are read on it."""

  @staticmethod
  def codes_at(monkeypatch: pytest.MonkeyPatch, instant: datetime, value: Any) -> list[str]:
    monkeypatch.setattr(completeness, "today_iso_stockholm", lambda: today_iso_stockholm(instant))
    return codes({**value, "today_iso": None})

  # 00:30 on 2026-03-21 in Stockholm is still 2026-03-20 in UTC.
  AFTER_MIDNIGHT = datetime(2026, 3, 20, 23, 30, tzinfo=UTC)

  def test_takes_a_signature_and_a_stamma_dated_today_as_today_right_after_swedish_midnight(self, monkeypatch: pytest.MonkeyPatch) -> None:
    value = given("filing")
    value["report"]["signatures"][0]["signed_at"] = "2026-03-21"
    value["report"]["forvaltningsberattelse"]["agm_date"] = "2026-03-21"
    assert not {"AR-SIGNATURE-IN-FUTURE", "AR-AGM-IN-FUTURE"} & set(self.codes_at(monkeypatch, self.AFTER_MIDNIGHT, value))

  def test_still_finds_a_date_after_the_swedish_today_in_the_future(self, monkeypatch: pytest.MonkeyPatch) -> None:
    value = given("filing")
    value["report"]["signatures"][0]["signed_at"] = "2026-03-22"
    value["report"]["forvaltningsberattelse"]["agm_date"] = "2026-03-22"
    assert {"AR-SIGNATURE-IN-FUTURE", "AR-AGM-IN-FUTURE"} <= set(self.codes_at(monkeypatch, self.AFTER_MIDNIGHT, value))

  def test_dates_a_signature_given_after_swedish_midnight_by_its_swedish_day(self) -> None:
    # 00:30 on 2026-01-01 in Stockholm: after the year ended, though UTC says 2025-12-31.
    value = given("filing")
    value["report"]["signatures"][0]["signed_at"] = "2025-12-31T23:30:00+00:00"
    assert "AR-SIGNATURE-BEFORE-PERIOD-END" not in codes(value)

  def test_finds_a_stamma_held_the_day_before_a_signature_given_after_swedish_midnight(self) -> None:
    # 00:30 on 2026-03-16 in Stockholm, the day after the stämma.
    value = given("filing")
    value["report"]["forvaltningsberattelse"]["agm_date"] = "2026-03-15"
    value["report"]["signatures"][0]["signed_at"] = "2026-03-15T23:30:00+00:00"
    assert "AR-AGM-BEFORE-SIGNATURES" in codes(value)


def k3_given(entity_type: str = "aktiebolag") -> Any:
  value = given("signing")
  value["report"] |= {"accounting_framework": "k3", "k3_disclosures": []}
  value["report"]["company"]["entity_type"] = entity_type
  return value


class TestWithK3Released:
  """FORTKNOX_K3_ARSREDOVISNING_ENABLED."""

  def test_drops_the_draft_only_blocker_once_the_flag_is_on(self, set_flags: SetFlags) -> None:
    set_flags(k3="true")
    assert "AR-K3-DRAFT-ONLY" not in codes(k3_given())
    assert validate(k3_given())["ok"] is True

  @pytest.mark.parametrize("entity_type", ["bostadsrattsforening", "ekonomisk_forening", "handelsbolag"])
  def test_keeps_it_for_a_form_whose_k3_document_is_not_built_flag_or_not(self, set_flags: SetFlags, entity_type: str) -> None:
    set_flags(k3="true")
    issue = the_issue(k3_given(entity_type), "AR-K3-DRAFT-ONLY")
    assert issue["severity"] == "error"
    assert "byggt för aktiebolag" in issue["message"]
    assert validate(k3_given(entity_type))["ok"] is False

  def test_names_kapitel_38_for_a_bostadsrattsforening(self, set_flags: SetFlags) -> None:
    set_flags(k3="true")
    assert "kapitel 38" in the_issue(k3_given("bostadsrattsforening"), "AR-K3-DRAFT-ONLY")["message"]

  @pytest.mark.usefixtures("set_flags")
  def test_keeps_it_while_the_flag_is_off(self) -> None:
    assert "AR-K3-DRAFT-ONLY" in codes(k3_given())

  def test_blocks_an_open_disclosure_requirement_and_a_report_the_matrix_never_saw(self, set_flags: SetFlags) -> None:
    set_flags(k3="true")
    value = k3_given()
    value["report"]["k3_disclosures"] = [
      {
        "id": "not.handelser_efter_balansdagen",
        "code": "AR-K3-NOTE-EVENTS-AFTER",
        "title": "Väsentliga händelser efter balansdagen",
        "concept": "NotVasentligaHandelserRakenskapsaretsSlut",
        "sources": ["ÅRL 5 kap. 22 §"],
        "placement": "note",
        "producer": "typed",
        "applicability": "ask",
        "status": "missing",
        "content": None,
        "message": "Ange om väsentliga händelser har inträffat efter räkenskapsårets slut (ÅRL 5 kap. 22 §).",
        "question": None,
        "text_label": None,
        "confirmation": None,
        "choices": [],
        "hint": None,
        "existing": None,
      }
    ]
    issue = the_issue(value, "AR-K3-NOTE-EVENTS-AFTER")
    assert (issue["severity"], issue["section"]) == ("error", "notes")
    del value["report"]["k3_disclosures"]
    assert "AR-K3-DISCLOSURES-NOT-EVALUATED" in codes(value)


def forening_given(stage: str, member_count_change: str | None, **members: Any) -> Any:
  value = given(stage)
  value["report"]["company"] |= {"name": "Testkooperativet ek. för.", "entity_type": "ekonomisk_forening"}
  value["report"]["forvaltningsberattelse"]["member_disclosures"] = {
    "member_count_change": member_count_change,
    "insatser_repayable_next_year": None,
    "forlagsinsatser_dividend_right": None,
    "forlagsinsatser_redeemable_two_years": None,
    **members,
  }
  return value


def with_forlagsinsatser(value: Any, amount: int) -> Any:
  value["report"]["balansrakning"]["equity_liabilities"].append(row("Förlagsinsatser", amount, semantic_key="balance_sheet_forlagsinsatser"))
  return value


class TestEkonomiskForening:
  def test_requires_the_arl_6_kap_3_member_statement_before_filing(self) -> None:
    assert "AR-EF-MEMBER-INFO" in codes(forening_given("filing", None))
    assert "AR-EF-MEMBER-INFO" not in codes(forening_given("filing", "Medlemsantalet ökade från 40 till 52."))

  def test_requires_the_dividend_right_statement_when_forlagsinsatser_are_on_the_balance_sheet(self) -> None:
    change = "Medlemsantalet ökade från 40 till 52."
    assert "AR-EF-FORLAGSINSATSER-DIVIDEND" in codes(with_forlagsinsatser(forening_given("filing", change), 50_000))
    right = "Förlagsinsatserna ger rätt till 4 % årlig utdelning enligt stadgarna."
    stated = forening_given("filing", change, forlagsinsatser_dividend_right=right)
    assert "AR-EF-FORLAGSINSATSER-DIVIDEND" not in codes(with_forlagsinsatser(stated, 50_000))
    # No förlagsinsatser: the text is optional and the PDF prints "inga".
    assert "AR-EF-FORLAGSINSATSER-DIVIDEND" not in codes(forening_given("filing", "Oförändrat medlemsantal."))

  def test_demands_the_revisionsberattelse_even_when_the_profile_says_none_is_required(self) -> None:
    value = forening_given("filing", "Oförändrat medlemsantal.")
    value["profile"] |= {"auditor_report_required": False, "auditor_report_included": False}
    assert "AR-AUDITOR-REPORT-MISSING" in codes(value)

  def test_never_files_an_unanswered_amount_as_inga_and_an_entered_0_is_an_answer(self) -> None:
    def amounts(repayable: int | None, redeemable: int | None, forlagsinsatser: int) -> list[str]:
      value = forening_given(
        "filing",
        "Oförändrat medlemsantal.",
        forlagsinsatser_dividend_right="Rätt till 4 % utdelning enligt stadgarna." if forlagsinsatser else None,
        insatser_repayable_next_year=repayable,
        forlagsinsatser_redeemable_two_years=redeemable,
      )
      return codes(with_forlagsinsatser(value, forlagsinsatser))

    assert "AR-EF-MEMBER-AMOUNTS" in amounts(None, None, 0)
    # Without förlagsinsatser only the repayable insatser are asked.
    assert "AR-EF-MEMBER-AMOUNTS" not in amounts(0, None, 0)
    assert "AR-EF-MEMBER-AMOUNTS" in amounts(12_500, None, 50_000)
    assert "AR-EF-MEMBER-AMOUNTS" not in amounts(12_500, 0, 50_000)

  def test_cites_the_forenings_own_prudence_rule_not_the_aktiebolags(self) -> None:
    value = forening_given("draft", "Oförändrat medlemsantal.")
    value["report"]["forvaltningsberattelse"]["resultatdisposition_amounts"]["proposed_dividend"] = 50
    remediation = the_issue(value, "AR-DIVIDEND-PRUDENCE-UNCONFIRMED")["remediation"]
    assert "12 kap. 4 § lagen om ekonomiska föreningar" in remediation
    assert "ABL" not in remediation


KONTROLLBALANS = "AR-EQUITY-BELOW-HALF-SHARE-CAPITAL"


def with_equity(equity: float, share_capital: float | None, framework: str = "k2") -> Any:
  value = given("draft")
  value["report"]["accounting_framework"] = framework
  value["report"]["forvaltningsberattelse"]["kontrollbalans_required"] = False
  value["report"]["balansrakning"]["equity_liabilities"] = [
    *([] if share_capital is None else [row("Aktiekapital", share_capital, indent=2, semantic_key="balance_sheet_share_capital")]),
    row("Årets resultat", 20),
    row("Summa eget kapital", equity, is_total=True, semantic_key="balance_sheet_equity_total"),
  ]
  return value


class TestKontrollbalansrakningWarning:
  """ABL 25 kap. 13 §. A K2 aktiebolag closed its year with eget kapital 68 021,75 against a registered aktiekapital of 150 000, and
  its board drew up the kontrollbalansräkning after balansdagen. The validation warns and leaves kontrollbalans_required alone: that
  flag prints "upprättats under räkenskapsåret", which would be false here."""

  def test_warns_below_half_the_registered_aktiekapital_naming_the_rule_and_where_to_disclose(self) -> None:
    value = with_equity(68022, 150000)
    result = validate(value)
    warning = the_issue(value, KONTROLLBALANS)
    assert (warning["severity"], warning["section"]) == ("warning", "management_report")
    assert re.search(r"\(68\s022 kr\)", warning["message"])
    assert re.search(r"\(150\s000 kr\)", warning["message"])
    assert "kontrollbalansräkning (ABL 25 kap. 13 §)" in warning["message"]
    for words in ("förvaltningsberättelsen", "efter balansdagen", "K2 punkt 18.22"):
      assert words in warning["remediation"]
    # A warning: the draft still validates, and the flag is not touched.
    assert result["ok"] is True
    assert result["warning_count"] >= 1
    assert value["report"]["forvaltningsberattelse"]["kontrollbalans_required"] is False

  def test_warns_on_negative_equity_too(self) -> None:
    assert KONTROLLBALANS in codes(with_equity(-12000, 25000))

  def test_does_not_warn_at_exactly_half_or_above(self) -> None:
    for equity in (75000, 75000.004, 150000, 1_000_000):
      assert KONTROLLBALANS not in codes(with_equity(equity, 150000)), equity
    assert KONTROLLBALANS in codes(with_equity(74999.99, 150000))

  def test_does_not_warn_without_an_aktiekapital_to_test_against(self) -> None:
    for share_capital in (None, 0):
      assert KONTROLLBALANS not in codes(with_equity(-5000, share_capital))

  def test_points_a_k3_report_to_punkt_3_11(self) -> None:
    warning = the_issue(with_equity(68022, 150000, "k3"), KONTROLLBALANS)
    assert "K3 punkt 3.11" in warning["remediation"]
    assert "18.22" not in warning["remediation"]

  def test_reads_the_rows_the_statement_builder_produces(self) -> None:
    value = given("draft")
    full = [
      balance("1930", 68021.75, 0),
      balance("2081", 0, 150000),
      balance("2091", 36787.5, 0),
      balance("2093", 0, 1460000),
      balance("2099", 1505190.75, 0),
    ]
    mapping = map_trial_balances_to_k2(TrialBalancePair(full, full), None)
    value["report"]["balansrakning"]["equity_liabilities"] = build_br_rows(mapping).equity_liabilities
    message = the_issue(value, KONTROLLBALANS)["message"]
    assert re.search(r"\(68\s022 kr\)", message)
    assert re.search(r"\(150\s000 kr\)", message)
