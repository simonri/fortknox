"""Parity of purchasing.api.04 with Accounted (recorded by docs/port/tools/parity/record_purchasing_api04.py):
lib/expenses/expense-payout-candidates.ts (groupExpenseClaimsByPerson, matchTransactionsToExpensePayouts),
lib/receipt-hunt/agent-worklist.ts (nextStepKind) and lib/receipt-hunt/document-claims.ts (sharedDocumentWarning)."""

from collections.abc import Callable
from typing import Any

from api.agent.service import ExpensePayoutDue
from api.expenses.payout_candidates import group_expense_claims_by_person, match_transactions_to_expense_payouts
from api.expenses.receipt_hunt.agent_worklist import next_step_kind
from api.expenses.receipt_hunt.document_claims import shared_document_warning
from api.money import from_double


def _decimals(value: Any) -> Any:
  """The port's doubles as the Decimal of their shortest digits (what JS printed); containers recursively."""
  if isinstance(value, float):
    return from_double(value)
  if isinstance(value, dict):
    return {k: _decimals(v) for k, v in value.items()}
  if isinstance(value, list):
    return [_decimals(v) for v in value]
  return value


def _js(fn: Callable[..., Any]) -> Callable[..., Any]:
  return lambda *args: _decimals(fn(*args))


def test_group_expense_claims_by_person_matches_ts(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(_js(group_expense_claims_by_person), parity_fixture("purchasing/group_expense_claims_by_person.expected.json.gz"))


def test_match_transactions_to_expense_payouts_matches_ts(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(_js(match_transactions_to_expense_payouts), parity_fixture("purchasing/match_transactions_to_expense_payouts.expected.json.gz"))


def test_expense_payout_due_stub_has_the_ts_keys(parity_fixture: Any) -> None:
  """The ExpensePayoutDue owner stub (RULINGS ruling 1) names exactly the keys groupExpenseClaimsByPerson returns."""
  fixture = parity_fixture("purchasing/group_expense_claims_by_person.expected.json.gz")
  people = [p for case in fixture.cases for p in case.result]
  assert people
  assert all(set(p) == set(ExpensePayoutDue.__annotations__) for p in people)


def test_next_step_kind_matches_ts(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(next_step_kind, parity_fixture("purchasing/next_step_kind.expected.json.gz"))


def test_shared_document_warning_matches_ts(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(shared_document_warning, parity_fixture("purchasing/shared_document_warning.expected.json.gz"))
