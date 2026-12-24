"""Parity of purchasing.api.07 with Accounted (recorded by docs/port/tools/parity/record_purchasing_api07.py):
lib/bankgiro/domestic-account.ts, which has no test of its own in Accounted, and the attest settings' two request bodies,
copied from lib/operations/supplier-invoice-attest.ts (agent.api.23's) into attest_inputs.py."""

from typing import Any

import pytest
from api.common.zod import safe_parse, zod_output
from api.payment_files import domestic_account
from api.salary.payment import bank_account
from api.supplier_invoices.attest_inputs import AttestPolicyInput, AttestSubstituteInput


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


def _parse_attest_body(schema: str, body: Any) -> Any:
  parsed = safe_parse({"policy": AttestPolicyInput, "substitute": AttestSubstituteInput}[schema], body)
  if parsed.error is None:
    return {"data": zod_output(parsed.data)}
  return {"issues": [[".".join(str(p) for p in issue.path), issue.message] for issue in parsed.error.issues]}


def test_the_attest_settings_bodies_match_ts(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(_parse_attest_body, parity_fixture("purchasing/parse_attest_body.expected.json.gz"))
