"""Swedish domestic bank account numbers (clearing + kontonummer): how a clearing/account pair resolves into the 4-digit
clearing and the account digits every payout format carries (port of src/lib/bankgiro/domestic-account.ts,
purchasing.api.07). Pure, no database.

Lives in the kernel (next to the clearing table in account_number.py) so the ledger's cash accounts and the payments
block read the same rule. api.salary.payment.bank_account re-exports it and documents the contract the payment-file
generators rely on.
"""

import re
from typing import Any, Literal

from api.payment_files.luhn import _SEPARATORS

type DomesticAccountProblem = Literal["clearing_format", "account_format"]
"""Why a clearing/account pair names no payable account."""

_CLEARING = re.compile(r"[0-9]{4}|8[0-9]{4}")
_ACCOUNT_5_10 = re.compile(r"[0-9]{5,10}")
_ACCOUNT_11 = re.compile(r"[0-9]{11}")


def normalize_bank_number(value: str | None) -> str:
  """Spaces and hyphens stripped, so "8327-9" / "1234 5678" become plain digits."""
  return _SEPARATORS.sub("", value or "")


def is_valid_clearing(clearing: str) -> bool:
  """4-digit clearing, or a 5-digit Swedbank/Sparbanken clearing starting with 8."""
  return _CLEARING.fullmatch(clearing) is not None


def is_payable_account_for(clearing: str, account: str) -> bool:
  """Account-field verdict for a given (already normalized) clearing: 5-10 digits, or the 11-digit form that repeats a
  4-digit clearing as its prefix."""
  if _ACCOUNT_5_10.fullmatch(account):
    return True
  return _ACCOUNT_11.fullmatch(account) is not None and len(clearing) == 4 and account.startswith(clearing)


def resolve_domestic_bank_account(clearing_input: str | None, account_input: str | None) -> dict[str, Any]:
  """`{"ok": True, "clearing4", "account_digits"}` for a payable pair, else `{"ok": False, "problem"}`: the single source
  of truth for the Bankgirot LB file and the pain.001 files, which must present identical routing for the same payee.

  A stray character that is not a space or hyphen makes the pair invalid: a generator must never drop it and pay the
  digits that remain. A 5-digit Swedbank clearing (8xxx-y) carries its 5th digit as the account's leading digit; an
  11-digit account repeating the 4-digit clearing has the redundant prefix stripped."""
  clearing = normalize_bank_number(clearing_input)
  account = normalize_bank_number(account_input)
  if not is_valid_clearing(clearing):
    return {"ok": False, "problem": "clearing_format"}
  if not is_payable_account_for(clearing, account):
    return {"ok": False, "problem": "account_format"}
  account_digits = account
  if len(clearing) == 5:
    account_digits = clearing[4:] + account
  elif len(account) == 11:
    account_digits = account[4:]
  return {"ok": True, "clearing4": clearing[:4], "account_digits": account_digits}
