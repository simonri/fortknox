"""ledger.api.01 against Node (fixtures from docs/port/tools/parity/record_ledger.py): the generated BAS 2026 catalogue
(src/lib/bookkeeping/bas-reference.ts over bas-data/), the BAS_ACCOUNT_NUMBERS list, the account classifiers and the
chart service's class/type rule. Every 4-digit number is a case, so the whole catalogue is compared field by field."""

from typing import Any

from api.accounts.account_classifier import classify_account, classify_account_heuristic
from api.accounts.bas_data.class_2_equity_liabilities import is_bas_equity_group_account
from api.accounts.bas_reference import BAS_ACCOUNT_NUMBERS, get_bas_reference, is_standard_bas_account
from api.accounts.chart_of_accounts_service import account_class_type_conflict


def _reference(account_number: str) -> Any:
  return get_bas_reference(account_number)


def test_get_bas_reference(parity_fixture, assert_parity) -> None:
  assert_parity(_reference, parity_fixture("ledger/bas_reference.expected.json.gz"))


def test_is_standard_bas_account(parity_fixture, assert_parity) -> None:
  assert_parity(is_standard_bas_account, parity_fixture("ledger/is_standard_bas_account.expected.json.gz"))


def test_bas_account_numbers(parity_fixture, assert_parity) -> None:
  assert_parity(lambda: list(BAS_ACCOUNT_NUMBERS), parity_fixture("ledger/bas_account_numbers.expected.json.gz"))


def test_classify_account(parity_fixture, assert_parity) -> None:
  assert_parity(classify_account, parity_fixture("ledger/classify_account.expected.json.gz"))


def test_classify_account_heuristic(parity_fixture, assert_parity) -> None:
  assert_parity(classify_account_heuristic, parity_fixture("ledger/classify_account_heuristic.expected.json.gz"))


def test_account_class_type_conflict(parity_fixture, assert_parity) -> None:
  assert_parity(account_class_type_conflict, parity_fixture("ledger/account_class_type_conflict.expected.json.gz"))


def test_is_bas_equity_group_account() -> None:
  assert is_bas_equity_group_account("2010")
  assert is_bas_equity_group_account("2099")
  assert is_bas_equity_group_account("20991")
  assert not is_bas_equity_group_account("2110")
  assert not is_bas_equity_group_account("1920")
  assert not is_bas_equity_group_account("")
