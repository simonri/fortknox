"""Swedish bank account check-digit validation ("kontrollsiffra"), per the Bankgirot manual "Bankernas
kontonummeruppbyggnad" (port of src/lib/bankgiro/account-number.ts, purchasing.api.03).

Used ONLY as a non-blocking hint: a passing check digit does not prove the account exists at the bank, and a clearing
we don't recognise returns 'unknown' (no opinion) rather than a guess. It covers the major, high-volume banks;
everything else falls through to 'unknown' so we never warn on a valid-but-unmapped account.

Account structure recap:
  Type 1: 4-digit clearing + up to 7-digit account, mod11 check digit last.
    comment 1: mod11 over the last 10 digits of clearing+account.
    comment 2: mod11 over the full clearing+account (11 digits).
  Type 2: check digit lives in the account alone.
    comment 1: mod10 over a 10-digit account.
    comment 2: mod11 over a 9-digit account (Handelsbanken).
    comment 3: mod10 over a 6-10 digit account; the 5-digit 8xxxx clearing carries its own mod10 check digit too
               (Swedbank/Sparbanken).
"""

import re
from dataclasses import dataclass
from typing import Literal

from api.payment_files.luhn import luhn_validate

type AccountChecksumResult = Literal["valid", "invalid", "unknown"]

# Swedish "11-modulen" weights. For an N-digit input the last N weights are used, applied left-to-right, so the
# rightmost (check) digit gets weight 1. Valid when the weighted sum is non-zero and divisible by 11.
_MOD11_WEIGHTS = (1, 10, 9, 8, 7, 6, 5, 4, 3, 2, 1)
_NON_DIGITS = re.compile(r"[^0-9]")


def _mod11_valid(digits: str) -> bool:
  if len(digits) == 0 or len(digits) > len(_MOD11_WEIGHTS):
    return False
  weights = _MOD11_WEIGHTS[len(_MOD11_WEIGHTS) - len(digits) :]
  total = sum(int(d) * w for d, w in zip(digits, weights, strict=True))
  return total != 0 and total % 11 == 0


@dataclass(frozen=True, slots=True)
class _ClearingRule:
  type: Literal[1, 2]
  comment: Literal[1, 2, 3]


def _resolve_clearing_rule(clearing4: int) -> _ClearingRule | None:
  """Exact-clearing exceptions win over ranges. Only the major banks are mapped; anything else is None ('unknown')."""
  # Nordea personkonto (10-digit mod10 account): exceptions inside the 3xxx range.
  if clearing4 in (3300, 3782):
    return _ClearingRule(2, 1)

  def in_range(lo: int, hi: int) -> bool:
    return lo <= clearing4 <= hi

  # Type 1, comment 1 (mod11 over the last 10 digits of clearing+account).
  if in_range(1100, 1199):  # Nordea
    return _ClearingRule(1, 1)
  if in_range(1200, 1399):  # Danske Bank
    return _ClearingRule(1, 1)
  if in_range(1400, 2099):  # Nordea
    return _ClearingRule(1, 1)
  if in_range(2400, 2499):  # Danske Bank
    return _ClearingRule(1, 1)
  if in_range(3000, 3299):  # Nordea
    return _ClearingRule(1, 1)
  if in_range(3410, 3999):  # Nordea
    return _ClearingRule(1, 1)
  if in_range(5000, 5999):  # SEB
    return _ClearingRule(1, 1)
  if in_range(7000, 7999):  # Swedbank
    return _ClearingRule(1, 1)
  if in_range(9400, 9449):  # Forex Bank
    return _ClearingRule(1, 1)

  # Type 1, comment 2 (mod11 over the full clearing+account).
  if in_range(4000, 4999):  # Nordea
    return _ClearingRule(1, 2)

  # Type 2, comment 2 (mod11 over a 9-digit account).
  if in_range(6000, 6999):  # Handelsbanken
    return _ClearingRule(2, 2)

  # Type 2, comment 3 (mod10 over the account; 5-digit clearing also mod10).
  if in_range(8000, 8999):  # Swedbank/Sparbanken
    return _ClearingRule(2, 3)

  return None


def _digits_only(value: str | None) -> str:
  return _NON_DIGITS.sub("", value or "")


def validate_swedish_account_checksum(clearing_raw: str | None, account_raw: str | None) -> AccountChecksumResult:
  """The check digit(s) of a Swedish clearing/account pair: 'valid' when consistent with the bank's rule, 'invalid'
  when the clearing is recognised but the check digit does not match, 'unknown' when the clearing is not in the table
  or the length is implausible for the bank (silent instead of guessing)."""
  clearing = _digits_only(clearing_raw)
  account = _digits_only(account_raw)
  if len(clearing) < 4 or len(account) == 0:
    return "unknown"

  rule = _resolve_clearing_rule(int(clearing[:4]))
  if rule is None:
    return "unknown"

  if rule.type == 1:
    if len(account) > 7:
      return "unknown"
    full = clearing[:4] + account.rjust(7, "0")  # 11 digits
    checked = full[-10:] if rule.comment == 1 else full
    return "valid" if _mod11_valid(checked) else "invalid"

  # Type 2: the check digit lives in the account.
  if rule.comment == 1:
    if len(account) > 10:
      return "unknown"
    return "valid" if luhn_validate(account.rjust(10, "0")) else "invalid"
  if rule.comment == 2:
    if len(account) > 9:
      return "unknown"
    return "valid" if _mod11_valid(account.rjust(9, "0")) else "invalid"
  # comment 3: Swedbank/Sparbanken. Account is 6-10 digits (mod10); a 5-digit 8xxxx clearing carries its own mod10
  # check digit.
  if len(account) < 6 or len(account) > 10:
    return "unknown"
  account_ok = luhn_validate(account)
  clearing_ok = luhn_validate(clearing) if len(clearing) == 5 else True
  return "valid" if account_ok and clearing_ok else "invalid"
