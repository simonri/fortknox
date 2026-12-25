"""Port of src/lib/tax/__tests__/ku-signal.test.ts (8 cases)."""

from decimal import Decimal

import pytest
from api.tax.ku_signal import KuSignalLine, is_owner_loan_interest_account, ku_signal_triggers


def line(entry: str, account: str, debit: str | int, credit: str | int, date: str = "2026-06-30") -> KuSignalLine:
  return {
    "journal_entry_id": entry,
    "account_number": account,
    "debit_amount": Decimal(debit),
    "credit_amount": Decimal(credit),
    "entry_date": date,
  }


class TestKuSignalTriggers:
  def test_an_interest_free_agarlan_is_no_trigger_the_loan_alone_reports_nothing(self) -> None:
    assert ku_signal_triggers([line("in", "2393", 0, 4000), line("out", "2893", 1500, 0)]) == []

  def test_interest_added_to_the_loan_is(self) -> None:
    assert ku_signal_triggers([line("a", "8410", 2400, 0), line("a", "2393", 0, 2400)]) == [
      {"kind": "owner_loan_interest", "year": 2026, "amount": 2400, "interest_accounts": ["8410"], "loan_accounts": ["2393"]}
    ]

  def test_interest_paid_with_an_amortisation_is(self) -> None:
    assert ku_signal_triggers([line("a", "2893", 10000, 0), line("a", "8429", 350, 0)]) == [
      {"kind": "owner_loan_interest", "year": 2026, "amount": 350, "interest_accounts": ["8429"], "loan_accounts": ["2893"]}
    ]

  def test_interest_on_a_verifikat_without_a_loan_line_is_not_counted(self) -> None:
    """It cannot be told from bank interest."""
    assert ku_signal_triggers([line("a", "8410", 5000, 0)]) == []

  def test_sums_per_calendar_year_and_needs_100_kr_in_a_year(self) -> None:
    """SFL 17 kap. 4 § 2."""
    assert ku_signal_triggers(
      [
        *(line("a", "8410", 60, 0, "2025-06-30"), line("a", "2393", 0, 60, "2025-06-30")),
        *(line("b", "8410", "39.99", 0, "2025-12-31"), line("b", "2393", 0, "39.99", "2025-12-31")),
        *(line("c", "8410", 50, 0, "2026-06-30"), line("c", "2393", 0, 50, "2026-06-30")),
        *(line("d", "8410", 50, 0, "2026-12-31"), line("d", "2393", 0, 50, "2026-12-31")),
      ]
    ) == [{"kind": "owner_loan_interest", "year": 2026, "amount": 100, "interest_accounts": ["8410"], "loan_accounts": ["2393"]}]

  def test_leaves_tax_interest_and_supplier_late_interest_out_even_beside_a_loan_line(self) -> None:
    assert [a for a in ("8400", "8422", "8423", "8429", "8430") if is_owner_loan_interest_account(a)] == ["8400", "8429"]
    assert ku_signal_triggers([line("a", "8423", 500, 0), line("a", "2893", 0, 500)]) == []

  def test_skips_excluded_verifikat(self) -> None:
    """The bokslutsverifikat. The TS case closes 8410 on its credit side, which the 100 kr floor drops anyway; the debit
    side shows the exclusion itself."""
    closing = [line("closing", "8410", 0, 900), line("closing", "2393", 900, 0)]
    assert ku_signal_triggers(closing, {"closing"}) == []
    booked = [line("closing", "8410", 900, 0), line("closing", "2393", 0, 900)]
    assert len(ku_signal_triggers(booked)) == 1
    assert ku_signal_triggers(booked, {"closing"}) == []

  @pytest.mark.parametrize("paid", [True, False])
  def test_reports_utdelning_paid_out_or_decided_when_nothing_is_paid_yet(self, paid: bool) -> None:
    lines = [line("d", "2898", 0, 80000), *([line("p", "2898", 80000, 0)] if paid else [])]
    assert ku_signal_triggers(lines) == [{"kind": "dividend", "account_number": "2898", "amount": 80000}]
