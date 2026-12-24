"""Parity of purchasing.api.07 with Accounted (recorded by docs/port/tools/parity/record_purchasing_api07.py):
lib/bankgiro/domestic-account.ts, which has no test of its own in Accounted."""

from typing import Any

import pytest
from api.payment_files import domestic_account
from api.salary.payment import bank_account


def _resolve(clearing: str | None, account: str | None) -> dict[str, Any]:
  resolved = domestic_account.resolve_domestic_bank_account(clearing, account)
  return {"accountDigits" if key == "account_digits" else key: value for key, value in resolved.items()}


EXPORTS = [
  ("normalize_bank_number", domestic_account.normalize_bank_number),
  ("is_valid_clearing", domestic_account.is_valid_clearing),
  ("is_payable_account_for", domestic_account.is_payable_account_for),
  ("resolve_domestic_bank_account", _resolve),
]


@pytest.mark.parametrize(("name", "fn"), EXPORTS, ids=[n for n, _ in EXPORTS])
def test_domestic_account_matches_ts(name: str, fn: Any, parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(fn, parity_fixture(f"purchasing/{name}.expected.json.gz"))


def test_salary_reads_the_kernels_rule() -> None:
  assert bank_account.resolve_domestic_bank_account is domestic_account.resolve_domestic_bank_account
