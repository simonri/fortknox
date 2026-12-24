"""TS-behavior fakes for the owner stubs the supplier payment ports reach (banking.api.06): purchasing's
src/lib/bankgiro/luhn.ts validators and attest policy reads, and salary's src/lib/salary/payment/bank-account.ts account
rules. Each replaces its stub only while the stub's body still raises PortStub (fake_if_stubbed), so the cases run the real port once the
owner lands. Each fake is the TS function translated line for line."""

import re
from decimal import Decimal
from typing import Any

import pytest
from api.payment_files import service as payment_files_service
from api.salary import service as salary_service
from api.supplier_invoices import attest_policy_read
from api.tests.ledger.owner_fakes import fake_if_stubbed
from api.tests.tenancy.owner_fakes import luhn_check_digit, luhn_validate, validate_bankgiro_number
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

__all__ = ["install", "luhn_check_digit"]


# src/lib/bankgiro/luhn.ts
def validate_plusgiro_number(value: str) -> bool:
  digits = re.sub(r"[-\s]", "", value)
  if not re.fullmatch(r"[0-9]+", digits):
    return False
  if len(digits) < 2 or len(digits) > 8:
    return False
  return luhn_validate(digits)


def validate_ocr_reference(ocr: str) -> bool:
  if not re.fullmatch(r"[0-9]+", ocr):
    return False
  if len(ocr) < 2 or len(ocr) > 25:
    return False
  return luhn_validate(ocr)


# src/lib/salary/payment/bank-account.ts
def normalize_bank_number(value: str | None) -> str:
  return re.sub(r"[\s-]", "", value or "")


def _is_valid_clearing(clearing: str) -> bool:
  return re.fullmatch(r"[0-9]{4}|8[0-9]{4}", clearing) is not None


def _is_payable_account_for(clearing: str, account: str) -> bool:
  if re.fullmatch(r"[0-9]{5,10}", account):
    return True
  return re.fullmatch(r"[0-9]{11}", account) is not None and len(clearing) == 4 and account.startswith(clearing)


def resolve_domestic_bank_account(clearing_input: str | None, account_input: str | None) -> dict[str, Any]:
  clearing = normalize_bank_number(clearing_input)
  account = normalize_bank_number(account_input)
  if not _is_valid_clearing(clearing):
    return {"ok": False, "problem": "clearing_format"}
  if not _is_payable_account_for(clearing, account):
    return {"ok": False, "problem": "account_format"}
  clearing4 = clearing[:4]
  account_digits = account
  if len(clearing) == 5:
    account_digits = clearing[4:] + account
  elif len(account) == 11:
    account_digits = account[4:]
  return {"ok": True, "clearing4": clearing4, "account_digits": account_digits}


_PROBLEM_SV = {
  "clearing_format": "clearingnumret är ogiltigt (4 siffror, eller 5 siffror som börjar med 8 för Swedbank). Rätta bankuppgifterna.",
  "account_format": "kontonumret är ogiltigt (5-10 siffror, utan clearingnummer). Rätta bankuppgifterna.",
}


class PayeeAccountError(Exception):
  def __init__(self, payee_name: str, problem: str) -> None:
    super().__init__(f"{payee_name}: {_PROBLEM_SV[problem]}")
    self.payee_name = payee_name
    self.problem = problem


def payee_account_parts(payee_name: str, clearing_input: str | None, account_input: str | None) -> dict[str, str]:
  resolved = resolve_domestic_bank_account(clearing_input, account_input)
  if not resolved["ok"]:
    raise PayeeAccountError(payee_name, resolved["problem"])
  return {"clearing4": resolved["clearing4"], "account_digits": resolved["account_digits"]}


_BANK_CLEARING_RANGES = [
  (1100, 1199, "NDEASESS"),
  (1200, 1399, "DABASESX"),
  (1400, 2099, "NDEASESS"),
  (2400, 2499, "DABASESX"),
  (3000, 3399, "NDEASESS"),
  (5000, 5999, "ESSESESS"),
  (6000, 6999, "HANDSESS"),
  (7000, 7999, "SWEDSESS"),
  (8000, 8999, "SWEDSESS"),
  (9500, 9549, "NDEASESS"),
  (9960, 9969, "NDEASESS"),
]


def lookup_bic_by_clearing(clearing_raw: str | None) -> str | None:
  clearing = normalize_bank_number(clearing_raw)
  if len(clearing) < 4:
    return None
  m = re.match(r"[+-]?[0-9]+", clearing[:4].lstrip())
  if m is None:
    return None
  first4 = int(m[0])
  for low, high, bic in _BANK_CLEARING_RANGES:
    if low <= first4 <= high:
      return bic
  return None


_BANK_NAME_BIC = [
  ("handelsbanken", "HANDSESS"),
  ("länsförsäkringar", "ELLFSESS"),
  ("lansforsakringar", "ELLFSESS"),
  ("skandia", "SKIASESS"),
  ("swedbank", "SWEDSESS"),
  ("sparbank", "SWEDSESS"),
  ("danske", "DABASESX"),
  ("nordea", "NDEASESS"),
  ("seb", "ESSESESS"),
]


def lookup_bic_by_bank_name(name_raw: str | None) -> str | None:
  name = (name_raw or "").strip().lower()
  if not name:
    return None
  for match, bic in _BANK_NAME_BIC:
    if match in name:
      return bic
  return None


# src/lib/supplier-invoices/attest-policy-read.ts loadAttestPolicyOn / loadAttestPolicy, attest-policy.ts invoiceNeedsAttest
async def _policy(session: AsyncSession, company_id: Any) -> tuple[bool, Decimal | None]:
  row = (await session.execute(text("SELECT enabled, threshold_amount FROM company_attest_policies WHERE company_id = :c"), {"c": company_id})).one_or_none()
  return (row.enabled, row.threshold_amount) if row else (False, None)


async def _method(session: AsyncSession, company_id: Any) -> str | None:
  return (await session.execute(text("SELECT accounting_method FROM company_settings WHERE company_id = :c"), {"c": company_id})).scalar_one_or_none()


async def load_attest_blocked_invoice_ids(session: AsyncSession, company_id: Any, invoice_ids: Any) -> set[str]:
  enabled, threshold = await _policy(session, company_id)
  if not enabled or await _method(session, company_id) == "cash":
    return set()
  rows = await session.execute(
    text("SELECT id::text AS id, total FROM supplier_invoices WHERE company_id = :c AND id = ANY(CAST(:ids AS uuid[])) AND approved_at IS NULL"),
    {"c": company_id, "ids": [str(i) for i in invoice_ids]},
  )
  return {r.id for r in rows if threshold is None or r.total >= threshold}


async def load_company_attests_supplier_invoices(session: AsyncSession, company_id: Any) -> bool:
  try:
    async with session.begin_nested():
      return await _method(session, company_id) != "cash" and (await _policy(session, company_id))[0]
  except DBAPIError:
    return True


def install(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_if_stubbed(monkeypatch, payment_files_service, "validate_bankgiro_number", validate_bankgiro_number)
  fake_if_stubbed(monkeypatch, payment_files_service, "validate_plusgiro_number", validate_plusgiro_number)
  fake_if_stubbed(monkeypatch, payment_files_service, "validate_ocr_reference", validate_ocr_reference)
  fake_if_stubbed(monkeypatch, salary_service, "normalize_bank_number", normalize_bank_number)
  fake_if_stubbed(monkeypatch, salary_service, "resolve_domestic_bank_account", resolve_domestic_bank_account)
  fake_if_stubbed(monkeypatch, salary_service, "payee_account_parts", payee_account_parts)
  fake_if_stubbed(monkeypatch, salary_service, "lookup_bic_by_clearing", lookup_bic_by_clearing)
  fake_if_stubbed(monkeypatch, salary_service, "lookup_bic_by_bank_name", lookup_bic_by_bank_name)
  fake_if_stubbed(monkeypatch, attest_policy_read, "load_attest_blocked_invoice_ids", load_attest_blocked_invoice_ids)
  fake_if_stubbed(monkeypatch, attest_policy_read, "load_company_attests_supplier_invoices", load_company_attests_supplier_invoices)
