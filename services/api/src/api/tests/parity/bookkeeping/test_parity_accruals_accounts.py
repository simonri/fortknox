"""`api.bookkeeping.accruals_accounts` against `src/lib/bookkeeping/accruals/account-suggestions.ts`: the BAS 17xx/29xx
interim account per P&L account, over every 4-digit account in both directions and the regex edge strings, recorded
from Node (docs/port/tools/parity/record_bookkeeping_accruals_accounts.py)."""

from api.bookkeeping.accruals_accounts import is_valid_balance_account, resolve_booking_account, suggest_balance_account


def test_suggest_balance_account_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(suggest_balance_account, parity_fixture("bookkeeping/accruals_suggest_balance_account.expected.json.gz"))


def test_is_valid_balance_account_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(is_valid_balance_account, parity_fixture("bookkeeping/accruals_is_valid_balance_account.expected.json.gz"))


def test_resolve_booking_account_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(resolve_booking_account, parity_fixture("bookkeeping/accruals_resolve_booking_account.expected.json.gz"))
