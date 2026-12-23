"""`api.bookkeeping.accruals_accounts` against `src/lib/bookkeeping/accruals/account-suggestions.ts`: the BAS 17xx/29xx
interim account per P&L account, over every 4-digit account in both directions and the regex edge strings, recorded
from Node (docs/port/tools/parity/record_bookkeeping_accruals_accounts.py)."""

from typing import Any

from api.bookkeeping.accruals_accounts import (
  is_accrued_balance_account,
  is_valid_balance_account,
  past_period_deferral_suggestion,
  resolve_booking_account,
  suggest_balance_account,
  suggest_expense_balance_account,
  suggest_revenue_balance_account,
)


def _nulls(args: list[Any]) -> list[Any]:
  """The recorded `undefined` as None (by its repr: pytest may load the parity conftest twice)."""
  return [None if repr(a) == "UNDEFINED" else a for a in args]


def test_suggest_balance_account_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(suggest_balance_account, parity_fixture("bookkeeping/accruals_suggest_balance_account.expected.json.gz"))


def test_is_valid_balance_account_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(is_valid_balance_account, parity_fixture("bookkeeping/accruals_is_valid_balance_account.expected.json.gz"))


def test_resolve_booking_account_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(resolve_booking_account, parity_fixture("bookkeeping/accruals_resolve_booking_account.expected.json.gz"))


def test_is_accrued_balance_account_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(is_accrued_balance_account, parity_fixture("bookkeeping/accruals_is_accrued_balance_account.expected.json.gz"), args=_nulls)


def test_suggest_expense_balance_account_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(suggest_expense_balance_account, parity_fixture("bookkeeping/accruals_suggest_expense_balance_account.expected.json.gz"), args=_nulls)


def test_suggest_revenue_balance_account_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(suggest_revenue_balance_account, parity_fixture("bookkeeping/accruals_suggest_revenue_balance_account.expected.json.gz"), args=_nulls)


def test_past_period_deferral_suggestion_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(
    past_period_deferral_suggestion,
    parity_fixture("bookkeeping/accruals_past_period_deferral_suggestion.expected.json.gz"),
    args=lambda a: _nulls([a[0]["direction"], a[0].get("targetAccount"), *a[1:]]),
  )
