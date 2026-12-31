"""Ports of src/lib/arkiv/lint/__tests__/autonomy.test.ts and checks.test.ts."""

from decimal import Decimal
from typing import Any

import pytest
from api.arkiv.facts.derive_company import LedgerLine
from api.arkiv.lint.autonomy import AUDIT_ONE_IN_BY_LEVEL, AuditTally, audit_one_in, autonomy_level, tally_audits
from api.arkiv.lint.checks import (
  AgreementForLint,
  accounting_method_from_text,
  agreement_findings,
  duplicate_documents,
  expected_documents,
  fiscal_year_start_month,
  moms_period_from_text,
  settings_mismatches,
  stuck_documents,
)


class TestAutonomyLadder:
  def test_stays_at_level_0_until_ten_audits_then_climbs_as_audited_fields_stay_unchanged(self) -> None:
    tallies = [(9, 0), (10, 0), (100, 2), (100, 5), (100, 10), (100, 11)]
    assert [autonomy_level(AuditTally(*t)) for t in tallies] == [0, 3, 3, 2, 1, 0]

  def test_halves_the_audit_rate_per_level_and_falls_back_to_level_0_for_anything_unknown(self) -> None:
    assert AUDIT_ONE_IN_BY_LEVEL == {0: 20, 1: 40, 2: 80, 3: 160}
    assert [audit_one_in(level) for level in (2, None, 7)] == [80, 20, 20]

  def test_tallies_only_reviews_that_carried_an_audit_per_schema_type(self) -> None:
    tallies = tally_audits(
      [
        {"schema_type": "agreement.loan", "detail": {"fields": ["principal"], "audit": {"field": "principal", "changed": False}}},
        {"schema_type": "agreement.loan", "detail": {"fields": ["principal"], "audit": {"field": "principal", "changed": True}}},
        {"schema_type": "agreement.loan", "detail": {"fields": ["interest_rate"]}},
        {"schema_type": "receipt", "detail": {"audit": {"field": "total_amount", "changed": False}}},
        {"schema_type": None, "detail": {"audit": {"changed": False}}},
        {"schema_type": "receipt", "detail": None},
      ]
    )
    assert list(tallies.items()) == [("agreement.loan", AuditTally(2, 1)), ("receipt", AuditTally(1, 0))]


SETTINGS = {
  "company_name": "Arcim Technology AB",
  "org_number": "559538-6219",
  "f_skatt": True,
  "vat_registered": True,
  "employer_registered": False,
  "moms_period": "quarterly",
  "accounting_method": "accrual",
  "fiscal_year_start_month": 1,
}


def fact(predicate: str, value_text: str, page: int = 2) -> dict[str, Any]:
  return {"id": f"f-{predicate}", "predicate": predicate, "value_text": value_text, "source_document_id": "doc-1", "sources": [{"page": page}]}


class TestWordingToSettings:
  def test_reads_the_vat_period_the_accounting_method_and_the_fiscal_year_as_the_authorities_print_them(self) -> None:
    periods = ["helt beskattningsår", "Kvartal", "varje månad", "JANUARI 2026"]
    assert [moms_period_from_text(t) for t in periods] == ["yearly", "quarterly", "monthly", None]
    assert [accounting_method_from_text(t) for t in ("Bokslutsmetoden", "faktureringsmetoden", "okänd")] == ["cash", "accrual", None]
    assert [fiscal_year_start_month(t) for t in ("0101 - 1231", "0501-0430", "kalenderår")] == [1, 5, None]


class TestSettingsMismatches:
  def test_files_one_finding_per_setting_a_confirmed_fact_contradicts(self) -> None:
    facts = [
      fact("vat_period", "helt beskattningsår"),
      fact("employer_registered", "yes", 1),
      fact("vat_method", "faktureringsmetoden"),
      fact("f_skatt", "approved"),
      fact("legal_name", "ARCIM TECHNOLOGY AB"),
      fact("org_number", "5595386219"),
    ]
    employer, period = settings_mismatches(facts, SETTINGS)
    assert (employer.key, period.key) == ("settings_mismatch:employer_registered", "settings_mismatch:moms_period")
    assert (period.kind, period.severity, period.subject_kind, period.subject_id) == ("settings_mismatch", "warning", "company", None)
    assert period.detail == {
      "field": "moms_period",
      "current": "quarterly",
      "proposed": "yearly",
      "fact_id": "f-vat_period",
      "fact_value": "helt beskattningsår",
      "source_document_id": "doc-1",
      "page": 2,
    }
    assert {k: employer.detail[k] for k in ("field", "current", "proposed", "page")} == {
      "field": "employer_registered",
      "current": False,
      "proposed": True,
      "page": 1,
    }

  def test_says_nothing_about_an_unset_setting_unreadable_wording_or_a_fact_without_a_rule(self) -> None:
    assert settings_mismatches([fact("vat_period", "JANUARI 2026"), fact("board", "Exempel")], SETTINGS) == []
    assert settings_mismatches([fact("vat_period", "kvartal")], {**SETTINGS, "moms_period": None}) == []


def agreement(agreement_id: str, title: str, **over: Any) -> AgreementForLint:
  base = {
    "kind": "rental",
    "status": "active",
    "starts_on": "2026-01-01",
    "ends_on": "2026-10-20",
    "amount": Decimal(12000),
    "principal": None,
    "notice_months": None,
    "counterparty_party_id": "p-1",
    "counterparty_name": "Lokalen AB",
  }
  return AgreementForLint(**{"id": agreement_id, "title": title, **base, **over})


class TestAgreementFindings:
  def test_flags_an_end_within_60_days_with_an_unknown_notice_period_and_a_missing_counterparty(self) -> None:
    ending, nobody = agreement_findings(
      [
        agreement("a-1", "Hyresavtal"),
        agreement("a-2", "Abonnemang", kind="subscription", amount=Decimal(990), notice_months=3),
        agreement("a-3", "Lån", ends_on="2027-06-01", counterparty_party_id=None),
        agreement("a-4", "Gammalt", status="ended", counterparty_party_id=None),
      ],
      "2026-09-15",
    )
    assert (ending.key, nobody.key) == ("agreement_ending:a-1", "agreement_no_counterparty:a-3")
    assert ending.detail == {"title": "Hyresavtal", "ends_on": "2026-10-20", "days": 35}
    assert (nobody.severity, nobody.subject_kind, nobody.subject_id, nobody.detail["counterparty_name"]) == ("info", "agreement", "a-3", "Lokalen AB")

  def test_never_asks_for_a_counterparty_on_a_shareholders_agreement_or_an_employment_contract(self) -> None:
    unnamed: dict[str, Any] = {"ends_on": None, "counterparty_party_id": None}
    contracts = [
      agreement("a-5", "Aktieägaravtal", kind="shareholder", counterparty_name=None, **unnamed),
      agreement("a-6", "Anställningsavtal Alice", kind="employment", counterparty_name="Alice", **unnamed),
    ]
    assert agreement_findings(contracts, "2026-09-15") == []

  def test_files_the_same_agreement_read_from_two_files_as_one_duplicate_finding(self) -> None:
    almi: dict[str, Any] = {
      "kind": "loan",
      "ends_on": None,
      "amount": Decimal(10417),
      "principal": Decimal(500000),
      "starts_on": "2026-02-02",
      "counterparty_party_id": "p-almi",
    }
    other = {**almi, "amount": Decimal(400000), "principal": Decimal(400000), "starts_on": "2025-10-13", "counterparty_party_id": "p-lender"}
    (found,) = agreement_findings(
      [
        agreement("b-2", "Lån 500050956", **almi),
        agreement("b-1", "Lån 500050956", **almi),
        agreement("b-3", "Lån Exempel Kapital", **other),
        agreement("b-4", "Gammalt lån", status="ended", **almi),
      ],
      "2026-09-15",
    )
    assert (found.kind, found.key, found.severity, found.subject_kind, found.subject_id) == (
      "agreement_duplicate",
      "agreement_duplicate:b-1+b-2",
      "info",
      "agreement",
      "b-1",
    )
    assert found.detail == {"agreement_ids": ["b-1", "b-2"], "titles": ["Lån 500050956", "Lån 500050956"]}


class TestDuplicateAndStuckDocuments:
  def test_groups_documents_by_content_hash_and_keys_the_group_by_the_hash(self) -> None:
    (found,) = duplicate_documents(
      [
        {"document_id": "b", "file_name": "faktura (1).pdf", "content_sha256": "abc"},
        {"document_id": "a", "file_name": "faktura.pdf", "content_sha256": "abc"},
        {"document_id": "c", "file_name": "kvitto.jpg", "content_sha256": "def"},
        {"document_id": "d", "file_name": "tom.pdf", "content_sha256": None},
      ]
    )
    assert (found.kind, found.key, found.severity, found.subject_kind, found.subject_id) == (
      "duplicate_document",
      "duplicate_document:abc",
      "info",
      "document",
      "a",
    )
    assert found.detail == {"document_ids": ["a", "b"], "file_names": ["faktura.pdf", "faktura (1).pdf"]}

  def test_files_one_finding_per_stuck_document_with_the_failed_step_and_a_trimmed_error(self) -> None:
    (found,) = stuck_documents(
      [
        {"document_id": "x", "file_name": "scan.pdf", "kind": "read", "last_error": "x" * 300},
        {"document_id": "x", "file_name": "scan.pdf", "kind": "classify", "last_error": None},
      ]
    )
    assert (found.key, found.severity) == ("document_stuck:x", "warning")
    assert found.detail == {"file_name": "scan.pdf", "step": "read", "last_error": "x" * 200}


def line(account: str, day: str, debit: int = 4625, credit: int = 0) -> LedgerLine:
  return LedgerLine(account, day, Decimal(debit), Decimal(credit))


def keys(lines: list[LedgerLine], today: str = "2026-10-01") -> list[str]:
  return [f.key for f in expected_documents(lines, [], today)]


class TestExpectedDocuments:
  def test_asks_for_a_loan_agreement_after_three_months_of_interest_and_stays_quiet_once_one_is_on_file(self) -> None:
    lines = [line("8410", "2026-07-31"), line("8410", "2026-08-31"), line("8410", "2026-09-30")]
    (found,) = expected_documents(lines, [], "2026-10-01")
    assert (found.kind, found.key, found.subject_kind, found.severity) == ("document_expected", "document_expected:loan", "company", "info")
    assert found.detail == {
      "rule": "loan",
      "expected_type": "agreement.loan",
      "evidence": {"cost_months": 3, "cost_total": 13875, "balance_months": 0, "accounts": ["8410"], "since": "2026-04-01"},
    }
    almi = agreement("a-1", "Låneavtal Almi", kind="loan", ends_on=None, counterparty_party_id=None, counterparty_name="Almi")
    assert expected_documents(lines, [almi], "2026-10-01") == []

  def test_needs_months_of_evidence_not_one_transaction_and_ignores_what_is_older_than_six_months(self) -> None:
    assert keys([line("8410", "2026-09-30")]) == []
    assert keys([line("8410", "2025-09-30"), line("8410", "2025-10-31"), line("8410", "2025-11-30")]) == []

  def test_reads_a_standing_loan_balance_as_evidence_and_not_one_that_went_back_to_zero(self) -> None:
    # Paid out a year ago, no amortisation yet.
    paid_out = line("2359", "2025-10-01", 0, 500000)
    # On the 31st a date minus a month overflows: the six months must still be the six calendar months.
    for today in ("2026-10-01", "2026-03-31"):
      (found,) = expected_documents([paid_out], [], today)
      evidence = found.detail["evidence"]
      assert (found.key, evidence["balance_months"], evidence["cost_months"], evidence["accounts"]) == ("document_expected:loan", 6, 0, ["2359"])
    # Two months of balance is not yet evidence.
    assert keys([line("2359", "2026-02-15", 0, 500000)], "2026-03-31") == []
    # Repaid in full before the window: no loan to document.
    assert keys([paid_out, line("2359", "2026-03-15", 500000, 0)]) == []

  @pytest.mark.parametrize(
    ("account", "days", "amount", "key"),
    [
      ("2350", ("2026-07-31", "2026-08-31", "2026-09-30"), 10417, "document_expected:loan"),
      ("5010", ("2026-07-25", "2026-08-25", "2026-09-25"), 12500, "document_expected:rent"),
    ],
  )
  def test_reads_a_moving_loan_balance_as_evidence_too_and_asks_for_a_rental_agreement_from_recurring_rent(
    self, account: str, days: tuple[str, ...], amount: int, key: str
  ) -> None:
    assert keys([line(account, day, amount) for day in days]) == [key]
