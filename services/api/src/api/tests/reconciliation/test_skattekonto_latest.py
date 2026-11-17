"""src/lib/reconciliation/__tests__/skattekonto-latest.test.ts."""

from decimal import Decimal
from typing import Any

from api.reconciliation.skattekonto_latest import SkattekontoReconciliationLatest, skattekonto_unexplained_from


def latest(**overrides: Any) -> SkattekontoReconciliationLatest:
  base: dict[str, Any] = {
    "as_of": "2026-08-20T04:00:00Z",
    "computed_at": "2026-08-20T04:00:05Z",
    "external_balance": 1000,
    "ledger_balance": 900,
    "unexplained_difference": 100,
    "counts": {"proposed": 0, "unmatched_external": 1, "unmatched_ledger": 0},
  }
  return SkattekontoReconciliationLatest(**{**base, **overrides})


class TestSkattekontoUnexplainedFrom:
  def test_returns_none_without_a_summary_with_an_unknown_outside_balance_or_within_tolerance(self) -> None:
    assert skattekonto_unexplained_from(None) is None
    assert skattekonto_unexplained_from(latest(external_balance=None, unexplained_difference=None)) is None
    assert skattekonto_unexplained_from(latest(unexplained_difference=0)) is None
    assert skattekonto_unexplained_from(latest(unexplained_difference=-0.5)) is None

  def test_returns_the_signed_amount_above_tolerance_and_honours_a_custom_tolerance(self) -> None:
    assert skattekonto_unexplained_from(latest(unexplained_difference=100)) == 100
    assert skattekonto_unexplained_from(latest(unexplained_difference=-12.5)) == -12.5
    assert skattekonto_unexplained_from(latest(unexplained_difference=12.5), 50) is None
    # A nonsense tolerance falls back to the default (1 SEK).
    assert skattekonto_unexplained_from(latest(unexplained_difference=2), -5) == 2

  def test_an_amount_equal_to_the_tolerance_agrees(self) -> None:
    assert skattekonto_unexplained_from(latest(unexplained_difference=-1)) is None
    assert skattekonto_unexplained_from(latest(unexplained_difference=Decimal("50.00")), 50) is None

  def test_a_non_finite_tolerance_falls_back_to_the_default_as_number_is_finite_did(self) -> None:
    assert skattekonto_unexplained_from(latest(unexplained_difference=2), float("nan")) == 2
    assert skattekonto_unexplained_from(latest(unexplained_difference=2), float("inf")) == 2
    assert skattekonto_unexplained_from(latest(unexplained_difference=Decimal("1.5")), Decimal("NaN")) == Decimal("1.5")
    assert skattekonto_unexplained_from(latest(unexplained_difference=Decimal("0.5")), Decimal("Infinity")) is None
