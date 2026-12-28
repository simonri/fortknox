"""src/lib/bokslut/__tests__/accrual-detector.test.ts: the calculators behind the manual accrual cards."""

from typing import Any

import pytest
from api.closing.service import (
  propose_accrued_interest,
  propose_accrued_utility,
  propose_audit_fee,
  propose_manual_accrued,
  propose_manual_prepaid,
  propose_revenue_deferral,
)

CLOSING = "2025-12-31"


def legs(proposal: Any) -> list[tuple[Any, ...]]:
  return [(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in proposal["lines"]]


class TestProposeAuditFee:
  def test_defaults_to_2992_revision(self) -> None:
    proposal = propose_audit_fee({"amount": 18_000, "closing_date": CLOSING})
    assert proposal is not None
    assert legs(proposal) == [("6420", 18_000, 0), ("2992", 0, 18_000)]
    assert proposal["reverses_on"] == "2026-01-01"

  def test_uses_2991_for_bokslut(self) -> None:
    proposal = propose_audit_fee({"amount": 12_000, "closing_date": "2026-12-31", "liability_account": "2991"})
    assert proposal is not None
    assert legs(proposal) == [("6590", 12_000, 0), ("2991", 0, 12_000)]
    assert proposal["reverses_on"] == "2027-01-01"

  def test_returns_none_on_a_zero_or_negative_amount(self) -> None:
    assert propose_audit_fee({"amount": 0, "closing_date": CLOSING}) is None
    assert propose_audit_fee({"amount": -100, "closing_date": CLOSING}) is None


class TestProposeManualPrepaid:
  def test_enforces_the_17xx_range(self) -> None:
    with pytest.raises(ValueError, match="17xx"):
      propose_manual_prepaid({"amount": 1000, "expense_account": "6310", "prepaid_account": "1810", "description": "x", "closing_date": CLOSING})

  def test_emits_a_balanced_entry_that_reverses_jan_1(self) -> None:
    proposal = propose_manual_prepaid(
      {"amount": 12_000, "expense_account": "6310", "prepaid_account": "1730", "description": "Försäkring 2026", "closing_date": CLOSING}
    )
    assert proposal is not None
    assert legs(proposal) == [("1730", 12_000, 0), ("6310", 0, 12_000)]
    assert proposal["reverses_on"] == "2026-01-01"


class TestProposeManualAccrued:
  def test_enforces_the_29xx_range(self) -> None:
    with pytest.raises(ValueError, match="29xx"):
      propose_manual_accrued({"amount": 1000, "expense_account": "5010", "accrued_account": "1990", "description": "x", "closing_date": CLOSING})

  def test_emits_a_balanced_entry_that_reverses_jan_1(self) -> None:
    proposal = propose_manual_accrued(
      {"amount": 5_000, "expense_account": "5010", "accrued_account": "2990", "description": "Hyra dec", "closing_date": CLOSING}
    )
    assert proposal is not None
    assert legs(proposal) == [("5010", 5_000, 0), ("2990", 0, 5_000)]
    assert proposal["reverses_on"] == "2026-01-01"


class TestProposeRevenueDeferral:
  def test_debits_the_revenue_account_and_credits_the_deferred_account(self) -> None:
    proposal = propose_revenue_deferral(
      {"amount": 24_000, "revenue_account": "3001", "deferred_account": "2970", "description": "Årsabonnemang 2026", "closing_date": CLOSING}
    )
    assert proposal is not None
    assert legs(proposal) == [("3001", 24_000, 0), ("2970", 0, 24_000)]
    assert proposal["reverses_on"] == "2026-01-01"
    assert "Förutbetald intäkt" in proposal["label"]

  def test_enforces_the_29xx_range(self) -> None:
    with pytest.raises(ValueError, match="29xx"):
      propose_revenue_deferral({"amount": 1000, "revenue_account": "3001", "deferred_account": "1710", "description": "x", "closing_date": CLOSING})


def test_accrued_interest_carries_its_own_label() -> None:
  proposal = propose_accrued_interest(
    {"amount": 4_500, "expense_account": "8410", "accrued_account": "2960", "description": "Banklån Q4", "closing_date": CLOSING}
  )
  assert proposal is not None
  assert legs(proposal) == [("8410", 4_500, 0), ("2960", 0, 4_500)]
  assert (proposal["kind"], proposal["label"]) == ("accrued_interest", "Upplupen ränta: Banklån Q4")
  assert proposal["reverses_on"] == "2026-01-01"


def test_accrued_utility_carries_its_own_label() -> None:
  proposal = propose_accrued_utility(
    {"amount": 2_300, "expense_account": "5020", "accrued_account": "2990", "description": "El december", "closing_date": CLOSING}
  )
  assert proposal is not None
  assert legs(proposal) == [("5020", 2_300, 0), ("2990", 0, 2_300)]
  assert (proposal["kind"], proposal["label"]) == ("accrued_utility", "Upplupen förbrukning: El december")
  assert proposal["reverses_on"] == "2026-01-01"
